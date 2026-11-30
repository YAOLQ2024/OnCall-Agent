"""Pi Agent Harness Python 沙盒与 RPC 客户端单元测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.agent.pi_harness import (
    PiHarnessConfig,
    PiRpcRunner,
    PiRunResult,
    PiStreamEvent,
    SandboxManager,
    ToolCallTrace,
)
from app.agent.pi_harness.sandbox import sanitize_pi_session_id
from app.models.memory_runtime import MemoryRunContext, RecalledIncident
from app.agent.pi_harness.diagnosis import DiagnosisVerdict
from app.services.aiops_service import AIOpsService, SRE_SYSTEM_PROMPT, _conversation_answer, build_pi_prompt_with_memory


def test_conversational_diagnosis_respects_validated_evidence():
    submitted = DiagnosisVerdict(
        level="confirmed", root_service="payment-core-service", summary="Redis 地址配置错误。",
        explanation="错误率和异常日志相互印证（EV-1、EV-2）。",
        evidence_ids=["EV-1", "EV-2"],
    )
    accepted = _conversation_answer("", submitted, submitted, "answer")
    assert accepted == "Redis 地址配置错误。\n\n错误率和异常日志相互印证（EV-1、EV-2）。"

    downgraded = submitted.model_copy(update={
        "level": "suspected", "evidence_ids": ["EV-1"], "next_check": "核对同一时间窗的错误日志。",
    })
    answer = _conversation_answer("", downgraded, submitted, "answer")
    assert "不足以确认根因" in answer and "EV-1" in answer
    assert submitted.summary not in answer and "EV-2" not in answer

    unavailable = DiagnosisVerdict(level="insufficient_evidence")
    assert "暂时无法确认" in _conversation_answer("已经恢复。", unavailable, None, "status")


def test_sandbox_staging_traversal_and_sanitized_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAVILY_API_KEY", "secret-tavily")
    monkeypatch.setenv("LANGSMITH_API_KEY", "secret-langsmith")
    monkeypatch.setenv("ONCALL_JWT_SECRET", "secret-jwt")

    mgr = SandboxManager(tmp_path / "sandboxes")
    ws = mgr.create(user_id="alice@corp", session_id="sess/1")
    assert ws.logs_dir.exists()
    assert ws.snapshots_dir.exists()
    assert ws.artifacts_dir.exists()

    staged = ws.stage_json("snapshots/api.json", {"cpu": 95})
    assert json.loads(staged.read_text(encoding="utf-8"))["cpu"] == 95

    with pytest.raises(ValueError):
        ws.resolve_path("../../outside.txt")
    with pytest.raises(ValueError):
        ws.resolve_path("/etc/passwd")

    staged_agent = ws.stage_agent_dir(
        Path(__file__).resolve().parents[1] / ".pi" / "agent",
        provider="openai-compat",
        model_id="any-custom-openai-model",
        api_base="https://custom.example.com/v1",
    )
    rendered_models = json.loads((staged_agent / "models.json").read_text(encoding="utf-8"))
    assert rendered_models["providers"]["openai-compat"]["baseUrl"] == "https://custom.example.com/v1"
    assert rendered_models["providers"]["openai-compat"]["apiKey"] == "$LLM_API_KEY"
    assert any(m["id"] == "any-custom-openai-model" for m in rendered_models["providers"]["openai-compat"]["models"])

    env = ws.build_sanitized_env(
        agent_dir=staged_agent,
        llm_api_key="test-llm-key",
        qwen_api_key="test-qwen-key",
        deepseek_api_key="test-ds-key",
        max_steps=8,
        max_tokens=50_000,
        max_wall_seconds=45.0,
    )
    assert env["LLM_API_KEY"] == "test-llm-key"
    assert env["QWEN_API_KEY"] == "test-qwen-key"
    assert env["DEEPSEEK_API_KEY"] == "test-ds-key"
    assert env["ONCALL_SANDBOX_DIR"] == str(ws.root)
    assert "TAVILY_API_KEY" not in env
    assert "LANGSMITH_API_KEY" not in env
    assert "ONCALL_JWT_SECRET" not in env

    ws.cleanup()
    assert not ws.root.exists()


@pytest.mark.asyncio
async def test_pi_rpc_runner_strict_lf_settled_and_block_extraction(tmp_path: Path):
    fake_pi = tmp_path / "fake_pi_rpc.py"
    fake_pi.write_text(
        r'''
import json, sys

line = sys.stdin.buffer.readline().decode("utf-8")
cmd = json.loads(line)
req_id = cmd["id"]

def emit(obj):
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()

emit({"id": req_id, "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})
emit({"type": "agent_start"})
emit({"type": "turn_start", "turnIndex": 0})
emit({"type": "tool_execution_start", "toolCallId": "tc-1", "toolName": "execute_remediation_action", "args": {"action": "restart_pod"}})
emit({"type": "tool_execution_end", "toolCallId": "tc-1", "toolName": "execute_remediation_action", "isError": True, "durationMs": 4, "result": {"content": [{"type": "text", "text": "[HIGH_RISK_BLOCKED] Tool requires approval"}]}})
# Include Unicode U+2028 / U+2029 inside delta to prove strict LF framing does not split JSON
emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Root\u2028cause:\u2029"}})
emit({"type": "message_end", "message": {"usage": {"input": 120, "output": 30, "totalTokens": 150}}})
emit({"type": "turn_end", "turnIndex": 0})
emit({"type": "agent_end", "messages": []})
# Follow-up turn AFTER agent_end must still be consumed before agent_settled!
emit({"type": "turn_start", "turnIndex": 1})
emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "verified."}})
emit({"type": "message_end", "message": {"usage": {"input": 50, "output": 10, "totalTokens": 60}}})
emit({"type": "turn_end", "turnIndex": 1})
emit({"type": "agent_settled", "aborted": False})
''',
        encoding="utf-8",
    )

    mgr = SandboxManager(tmp_path / "sandboxes")
    ws = mgr.create("alice", "s1")
    runner = PiRpcRunner()
    cfg = PiHarnessConfig(model="deepseek-v4.1-flash", max_wall_seconds=10.0)

    stream = [event async for event in runner.stream_run(
        "diagnose",
        ws,
        cfg,
        command_override=[sys.executable, "-u", str(fake_pi)],
    )]
    rounds = [(event.type, event.data["turn_index"]) for event in stream
              if event.type in {"turn_start", "turn_end"}]
    assert rounds == [("turn_start", 1), ("turn_end", 1), ("turn_start", 2), ("turn_end", 2)]
    assert stream[-1].type == "complete"
    result = PiRunResult.model_validate(stream[-1].data)

    assert result.settled is True
    assert result.status == "completed"
    assert result.aborted is False
    assert result.final_text == "Root\u2028cause:\u2029verified."
    assert result.usage.turns == 2
    assert result.usage.total_tokens == 210
    assert len(result.tool_traces) == 1
    assert result.tool_traces[0].blocked_code == "HIGH_RISK_BLOCKED"
    assert len(result.blocked_events) == 1
    assert result.blocked_events[0]["code"] == "HIGH_RISK_BLOCKED"


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "expected"), [
    ("valid", "completed"),
    ("invalid", "failed"),
    ("aborted", "aborted"),
])
async def test_structured_terminal_submit_streams_before_execution(tmp_path, monkeypatch, outcome, expected):
    from app.config import config

    monkeypatch.setattr(config, "llm_api_key", "local-private-test-marker")
    args = {
        "summary": "故障已定位。",
        "explanation": "日志中的值 local-private-test-marker",
        "level": "insufficient_evidence" if outcome != "invalid" else "incorrect",
        "fault_type": "", "root_service": "", "alert_id": "", "evidence_ids": [], "next_check": "",
    }
    encoded = json.dumps(args, ensure_ascii=False)
    fragments = [encoded[:encoded.index("已定位")], encoded[encoded.index("已定位"):]]
    assistant_events = [
        {"type": "thinking_start", "contentIndex": 0},
        {"type": "thinking_delta", "contentIndex": 0, "delta": "核对"},
        {"type": "thinking_delta", "contentIndex": 0, "delta": "告警"},
        {"type": "thinking_end", "contentIndex": 0, "content": "核对告警"},
        {"type": "toolcall_start", "toolName": "submit_diagnosis", "contentIndex": 1},
    ]
    assistant_events.extend({"type": "toolcall_delta", "contentIndex": 1, "delta": part} for part in fragments)
    assistant_events.append({"type": "toolcall_end", "contentIndex": 1,
                             "toolCall": {"name": "submit_diagnosis", "arguments": args}})
    wire = [
        {"type": "turn_start"},
        *({"type": "message_update", "assistantMessageEvent": event} for event in assistant_events),
        {"type": "tool_execution_start", "toolCallId": "submit", "toolName": "submit_diagnosis", "args": args},
        {"type": "tool_execution_end", "toolCallId": "submit", "toolName": "submit_diagnosis",
         "isError": False, "result": {"content": [{"type": "text", "text": "Diagnosis submitted."}]}},
        {"type": "turn_end"},
        {"type": "agent_settled", "aborted": outcome == "aborted"},
    ]
    fake = tmp_path / "rpc_terminal.py"
    fake.write_text(
        "import sys\nsys.stdin.buffer.readline()\n"
        + f"sys.stdout.buffer.write({('\n'.join(json.dumps(row) for row in wire) + '\n').encode()!r})\n"
        + "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    sandbox = SandboxManager(tmp_path / "sandboxes").create("alice", "terminal")
    stream = [event async for event in PiRpcRunner().stream_run(
        "diagnose", sandbox, PiHarnessConfig(),
        command_override=[sys.executable, "-u", str(fake)],
    )]

    previews = [event.message for event in stream if event.type == "report_preview"]
    assert previews == ["故障", "故障已定位。\n\n日志中的值 [redacted]"]
    assert [(event.data, event.message) for event in stream if event.type == "thinking"] == [
        ({"phase": "start", "block_index": 0}, ""),
        ({"phase": "delta", "block_index": 0}, "核对"),
        ({"phase": "delta", "block_index": 0}, "告警"),
        ({"phase": "end", "block_index": 0}, "核对告警"),
    ]
    assert [event.type for event in stream].index("thinking") < [event.type for event in stream].index("report_preview")
    assert [event.type for event in stream].index("report_preview") < [event.type for event in stream].index("tool_start")
    terminal = stream[-1]
    result = PiRunResult.model_validate(terminal.data)
    assert result.status == expected
    assert result.usage.turns == 1
    assert terminal.type == ("complete" if expected == "completed" else "error")
    assert bool(result.final_text) == (expected == "completed")


def test_pi_diagnosis_preview_hides_mixed_batches_and_only_shows_report_fields():
    from app.agent.pi_harness.diagnosis_preview import DiagnosisPreview

    preview = DiagnosisPreview()
    assert preview.consume({"type": "toolcall_start", "toolName": "submit_diagnosis", "contentIndex": 1}) is None
    assert preview.consume({"type": "toolcall_delta", "contentIndex": 1,
                            "delta": '{"root_service":"not public","summary":"check'}) == "check"
    assert preview.consume({"type": "toolcall_start", "toolName": "read", "contentIndex": 2}) == ""
    assert preview.consume({"type": "toolcall_delta", "contentIndex": 1, "delta": ' evidence"}'}) is None
    assert not preview.visible


@pytest.mark.asyncio
async def test_pi_rpc_runner_watchdog_aborts_hung_process(tmp_path: Path):
    hung_pi = tmp_path / "hung_pi_rpc.py"
    hung_pi.write_text(
        '''
import json, sys, time
cmd = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
sys.stdout.buffer.write(json.dumps({"id": cmd["id"], "type": "response", "command": "prompt", "success": True}).encode() + b"\\n")
sys.stdout.buffer.flush()
time.sleep(10)
''',
        encoding="utf-8",
    )

    mgr = SandboxManager(tmp_path / "sandboxes")
    ws = mgr.create("alice", "s2")
    runner = PiRpcRunner()
    cfg = PiHarnessConfig(model="deepseek-v4.1-flash", max_wall_seconds=1.2)

    result = await runner.run(
        "hang",
        ws,
        cfg,
        command_override=[sys.executable, "-u", str(hung_pi)],
    )

    assert result.aborted is True
    assert result.settled is False
    assert result.status == "timeout"
    assert any("timeout" in err.lower() for err in result.errors)


@pytest.mark.asyncio
async def test_nonzero_exit_with_stderr_and_no_report_is_a_terminal_error(tmp_path: Path):
    workspace = SandboxManager(tmp_path).create()
    result = await PiRpcRunner().run(
        "diagnose", workspace, PiHarnessConfig(),
        command_override=[sys.executable, "-c", "import sys; sys.stdin.readline(); sys.stderr.write('x'*300000); sys.exit(3)"],
    )
    assert result.status == "failed"
    assert result.exit_code == 3
    assert not result.final_text


def test_legacy_session_resumes_without_sharing_colliding_paths(tmp_path: Path):
    manager = SandboxManager(tmp_path)
    legacy, store, legacy_id = manager._legacy_paths("alice", "old")
    (legacy / "artifacts").mkdir(parents=True)
    (legacy / "artifacts" / "finding.log").write_text("finding", encoding="utf-8")
    store.mkdir(parents=True)
    legacy_file = store / "session.jsonl"
    legacy_file.write_text(
        json.dumps({"type": "session", "id": legacy_id, "cwd": str(legacy)}) + "\n"
        + json.dumps({"type": "message", "id": "first"}) + "\n",
        encoding="utf-8",
    )
    data = [("alice", "old")]
    workspace = manager.get_or_create_session_workspace("alice", "old", data)
    migrated = next(manager.get_session_store_dir(workspace).glob("*.jsonl"))
    header, message = map(json.loads, migrated.read_text(encoding="utf-8").splitlines())
    assert header["id"] == sanitize_pi_session_id("old")
    assert Path(header["cwd"]) == workspace.root
    assert message["id"] == "first"
    assert (workspace.artifacts_dir / "finding.log").is_file()
    assert manager.get_or_create_session_workspace("alice", "sess/1").root != (
        manager.get_or_create_session_workspace("alice", "sess_1").root
    )
    manager.delete_session("alice", "old", data)
    manager.delete_session("alice", "old", data)
    assert not workspace.root.exists() and not legacy.exists() and not legacy_file.exists()


def test_m2_build_command_flags_and_sandbox_mcp_session_helpers(tmp_path: Path):
    runner = PiRpcRunner()
    cfg = PiHarnessConfig(
        pi_bin_path=sys.executable,
        provider="qwen-maas",
        model="deepseek-v4.1-flash",
        enable_skills=True,
        enable_mcp=True,
        session_id="chat/sess@01",
        session_dir=str(tmp_path / "sessions"),
        append_system_prompt=SRE_SYSTEM_PROMPT,
    )
    cmd = runner.build_command(cfg)

    assert "--no-session" not in cmd
    assert "--session-dir" in cmd
    assert "--session-id" in cmd
    sid = cmd[cmd.index("--session-id") + 1]
    assert sid == sanitize_pi_session_id("chat/sess@01")
    assert sid[0].isalnum() and sid[-1].isalnum()

    assert "-e" in cmd and "builtin:mcp" in cmd
    assert "--no-mcp" not in cmd
    assert "--skill" in cmd
    tools_arg = cmd[cmd.index("--tools") + 1]
    assert "mcp__*" in tools_arg.split(",")
    assert "--append-system-prompt" in cmd
    assert "--system-prompt" not in cmd
    backend_cmd = runner.build_command(cfg.model_copy(update={
        "system_prompt": SRE_SYSTEM_PROMPT, "append_system_prompt": None,
    }))
    assert backend_cmd[backend_cmd.index("--system-prompt") + 1] == SRE_SYSTEM_PROMPT
    assert "--append-system-prompt" not in backend_cmd

    mgr = SandboxManager(tmp_path / "sbx")
    ws1 = mgr.get_or_create_session_workspace("sre_alice", "sess/01")
    ws2 = mgr.get_or_create_session_workspace("sre_alice", "sess/01")
    assert ws1.root == ws2.root
    store_dir = mgr.get_session_store_dir(ws1)
    assert store_dir.exists()

    repo_root = Path(__file__).resolve().parents[1]
    mcp_file = ws1.stage_mcp_config(
        repo_root / ".pi" / "mcp.json",
        python_bin=sys.executable,
        repo_root=repo_root,
    )
    rendered = json.loads(mcp_file.read_text(encoding="utf-8"))
    assert rendered["mcpServers"]["cls"]["command"] == sys.executable
    assert str(repo_root) in rendered["mcpServers"]["cls"]["args"][1]
    assert rendered["mcpServers"]["monitor"]["exposure"] == "direct"


def test_shared_builtin_mcp_staging_preserves_namespaces_and_fixture_isolation(tmp_path):
    workspace = SandboxManager(tmp_path / "sandboxes").create("alice", "staging")
    runner = PiRpcRunner()
    root = runner.repo_root
    endpoint = {"type": "streamable-http", "url": "http://127.0.0.1:8003/mcp", "exposure": "direct"}
    def stage(fixture=None):
        return json.loads(workspace.stage_mcp_config(
            root / ".pi" / "mcp.json", python_bin=sys.executable, repo_root=root,
            builtin_http_servers={"cls": endpoint}, eval_fixture_dir=fixture,
        ).read_text(encoding="utf-8"))["mcpServers"]

    shared = stage()
    assert shared["cls"]["url"] == endpoint["url"]
    assert "command" not in shared["cls"] and "args" not in shared["cls"]
    assert shared["monitor"]["args"][-1] == "--stdio"
    fixture = tmp_path / "fixture"
    evaluation = stage(fixture)
    assert all(server["args"][-1] == "--stdio" for server in evaluation.values())
    assert all(server["env"]["ONCALL_EVAL_FIXTURE_DIR"] == str(fixture.resolve()) for server in evaluation.values())


def test_m2_mcp_server_fixtures_large_log_and_trace_lookup():
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from mcp_servers.cls_server import search_by_trace_id, search_log, search_topic_by_service_name
    from mcp_servers.monitor_server import (
        list_active_alerts,
        query_cpu_metrics,
        query_disk_metrics,
        query_latency_metrics,
        query_memory_metrics,
    )

    def _call(tool_obj, **kwargs):
        fn = getattr(tool_obj, "fn", tool_obj)
        return fn(**kwargs)

    alerts = _call(list_active_alerts)
    assert alerts["total"] >= 5
    svc_names = {a["service_name"] for a in alerts["alerts"]}
    assert {"data-sync-service", "order-worker-service", "api-gateway-service"}.issubset(svc_names)

    cpu = _call(query_cpu_metrics, service_name="data-sync-service")
    assert cpu["statistics"]["spike_detected"] is True
    assert cpu["statistics"]["max"] > 90

    mem = _call(query_memory_metrics, service_name="order-worker-service")
    assert mem["statistics"]["oom_risk"] is True

    disk = _call(query_disk_metrics, service_name="log-collector-node-02")
    assert disk["alert_triggered"] is True and disk["disk_usage_percent"] > 90

    lat = _call(query_latency_metrics, service_name="api-gateway-service")
    assert lat["p99_ms"] > 3000

    topics = _call(search_topic_by_service_name, service_name="data-sync-service")
    assert topics["total"] >= 1
    end_ms = 1_764_300_000_000
    log_res = _call(search_log, topic_id="topic-001", start_time=end_ms - 3_600_000, end_time=end_ms)
    serialized = json.dumps(log_res, ensure_ascii=False)
    assert len(serialized) > 10_000
    assert "tr-cpu-8801" in serialized
    assert "RegexCatastrophicBacktracking" in serialized

    trace_res = _call(search_by_trace_id, trace_id="tr-cpu-8801")
    assert trace_res["found"] is True
    assert trace_res["root_service"] == "data-sync-service"


@pytest.mark.asyncio
async def test_m2_aiops_service_sse_translation_and_memory_in_user_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.services.aiops_service.config.pi_sandboxes_dir", str(tmp_path / "sbx"))
    service = AIOpsService()

    mem_ctx = MemoryRunContext(
        user_id="sre_alice",
        session_id="sess-m2",
        request_id="req-1",
        status="matched",
        reference='{"incidents":[{"title":"HikariPool Exhaustion"}]}',
        incidents=(RecalledIncident(memory_id="m1", revision=1, title="HikariPool Exhaustion"),),
    )
    prompt = build_pi_prompt_with_memory("排查 api-gateway 慢响应", mem_ctx, "sre_alice", "sess-m2")
    assert "HikariPool Exhaustion" in prompt
    assert "<historical_memory_reference>" in prompt
    assert "HikariPool Exhaustion" not in SRE_SYSTEM_PROMPT

    captured: dict[str, str] = {}

    async def fake_stream_run(prompt_arg, sandbox, cfg, **kwargs):
        captured["prompt"] = prompt_arg
        captured["system"] = cfg.system_prompt or ""
        assert cfg.append_system_prompt is None
        yield PiStreamEvent(type="status", message="启动 Pi 沙盒内核", data={"run_id": sandbox.run_id})
        yield PiStreamEvent(
            type="tool_end",
            message="工具完成",
            data=ToolCallTrace(
                tool_call_id="tc1",
                tool_name="mcp__cls__search_log",
                offloaded_artifact="artifacts/mcp__cls__search_log_tc1.log",
                output_preview="[ARTIFACT_OFFLOADED]",
            ).model_dump(),
        )
        yield PiStreamEvent(
            type="complete",
            message="完成",
            data=PiRunResult(
                run_id=sandbox.run_id,
                session_id=cfg.session_id,
                provider=cfg.provider,
                model=cfg.model,
                settled=True,
                status="completed",
                final_text="# 根因报告\ntr-slow-7712",
                tool_traces=[ToolCallTrace(
                    tool_call_id="submission", tool_name="submit_diagnosis",
                    args={"level": "insufficient_evidence", "explanation": "tr-slow-7712"},
                )],
                skills_loaded=["slow-response"],
                offloaded_artifacts=["artifacts/mcp__cls__search_log_tc1.log"],
            ).model_dump(),
        )

    monkeypatch.setattr(service.pi_runner, "stream_run", fake_stream_run)

    emitted = []
    async for ev in service.diagnose(
        session_id="sess-m2",
        user_id="sre_alice",
        memory_context=mem_ctx,
        symptoms="P99 > 4s",
    ):
        emitted.append(ev)

    assert "HikariPool Exhaustion" in captured["prompt"]
    assert captured["system"] == SRE_SYSTEM_PROMPT
    types = [e["type"] for e in emitted]
    assert types == ["status", "step_complete", "report", "complete"]
    assert emitted[1]["offloaded_artifact"] == "artifacts/mcp__cls__search_log_tc1.log"
    assert emitted[-1]["diagnosis"]["skills_loaded"] == ["slow-response"]
    assert "tr-slow-7712" in emitted[-1]["diagnosis"]["report"]
