#!/home/xhq/.venvs/oncall-agent/bin/python
"""M2 真实模型联调验证脚本（Skills 按需加载 + 原生 MCP + 大日志落盘 + 多轮会话续接）。

使用最先到期的免费模型 `deepseek-v4.1-flash`，节省旗舰额度。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.agent.pi_harness import PiHarnessConfig, PiRpcRunner, SandboxManager
from app.services.aiops_service import SRE_SYSTEM_PROMPT


async def main() -> int:
    sandbox_mgr = SandboxManager(REPO_ROOT / "data" / "sandboxes")
    runner = PiRpcRunner(repo_root=REPO_ROOT)

    # ------------------------------------------------------------------
    # Case 1: Skills 按需加载 + 原生 MCP (Monitor & CLS) + 大日志落盘卸载
    # ------------------------------------------------------------------
    ws1 = sandbox_mgr.create(user_id="verify_m2", session_id="cpu_alert")
    cfg1 = PiHarnessConfig(
        provider="qwen-maas",
        model="deepseek-v4.1-flash",
        max_steps=10,
        max_tokens=50_000,
        max_wall_seconds=90.0,
        allow_remediation=False,
        enable_skills=True,
        enable_mcp=True,
        artifact_offload_chars=4000,
        append_system_prompt=SRE_SYSTEM_PROMPT,
    )
    prompt1 = (
        "收到告警 HighCPUUsage：服务 data-sync-service CPU 持续超过 95%。\n"
        "请严格按 <available_skills> 中对应的 SKILL.md 手册进行只读排障：\n"
        "1. 先用 read 读取对应 SKILL.md；\n"
        "2. 通过 mcp__monitor__* 查指标，并用 mcp__cls__search_topic_by_service_name -> "
        "get_current_timestamp -> search_log（先不加 query 过滤以获取完整上下文窗口，limit=120）排查 topic-001；\n"
        "3. 如果触发 [ARTIFACT_OFFLOADED]，用 read 或只读 grep 查看落盘日志，必要时查 trace_id，最后输出根因与建议。"
    )

    try:
        res1 = await runner.run(prompt1, ws1, cfg1)
        tool_names1 = [t.tool_name for t in res1.tool_traces]
        print(
            "[M2 Case 1] "
            f"settled={res1.settled}, turns={res1.usage.turns}, tokens={res1.usage.total_tokens}, "
            f"skills={res1.skills_loaded}, offloaded={res1.offloaded_artifacts}, tools={tool_names1}"
        )

        assert res1.settled, f"Case 1 未正常收敛: errors={res1.errors}"
        assert "cpu-high-usage" in res1.skills_loaded, f"未按需加载 cpu-high-usage SKILL.md: {res1.skills_loaded}"
        assert any(t.startswith("mcp__monitor__") and not tr.is_error for t, tr in zip(tool_names1, res1.tool_traces)), (
            f"未成功调用 Monitor MCP 工具: {res1.tool_traces}"
        )
        assert any(t.startswith("mcp__cls__") and not tr.is_error for t, tr in zip(tool_names1, res1.tool_traces)), (
            f"未成功调用 CLS MCP 工具: {res1.tool_traces}"
        )
        assert len(res1.offloaded_artifacts) >= 1, f"未触发大日志落盘卸载: traces={res1.tool_traces}"
        for rel in res1.offloaded_artifacts:
            assert (ws1.root / rel).exists(), f"落盘文件不存在: {ws1.root / rel}"
        assert any(k in res1.final_text for k in ("tr-cpu-8801", "RegexCatastrophicBacktracking", "SyncBatchWorker")), (
            f"Case 1 结论缺少关键根因证据:\n{res1.final_text}"
        )
    finally:
        ws1.cleanup()

    # ------------------------------------------------------------------
    # Case 2: 跨子进程的多轮对话 Session 持久化续接验证
    # ------------------------------------------------------------------
    sess_id = "m2-verify-persist-session"
    ws_persist = sandbox_mgr.get_or_create_session_workspace("verify_m2", sess_id)
    session_store = sandbox_mgr.get_session_store_dir("verify_m2")
    ws_persist.cleanup()
    ws_persist = sandbox_mgr.get_or_create_session_workspace("verify_m2", sess_id)

    cfg2_turn1 = PiHarnessConfig(
        provider="qwen-maas",
        model="deepseek-v4.1-flash",
        max_steps=8,
        max_tokens=45_000,
        max_wall_seconds=90.0,
        allow_remediation=False,
        enable_skills=True,
        enable_mcp=True,
        artifact_offload_chars=4000,
        session_id=sess_id,
        session_dir=str(session_store),
        append_system_prompt=SRE_SYSTEM_PROMPT,
    )
    turn1_prompt = (
        "请排查 order-worker-service 为什么触发 HighMemoryUsage 告警，"
        "读取 memory-high-usage skill，核对监控和 topic-004 日志，给出简短根因并标出 trace_id。"
    )
    res2_t1 = await runner.run(turn1_prompt, ws_persist, cfg2_turn1)
    print(
        "[M2 Case 2 / Turn 1] "
        f"settled={res2_t1.settled}, turns={res2_t1.usage.turns}, tokens={res2_t1.usage.total_tokens}"
    )
    assert res2_t1.settled, f"Case 2 Turn 1 失败: {res2_t1.errors}"
    assert "tr-oom-4420" in res2_t1.final_text or "ExportReportCache" in res2_t1.final_text

    # Turn 2: 全新 Pi 子进程，禁用工具以验证记忆纯粹来自 Session JSONL 恢复
    cfg2_turn2 = PiHarnessConfig(
        provider="qwen-maas",
        model="deepseek-v4.1-flash",
        max_steps=4,
        max_tokens=20_000,
        max_wall_seconds=60.0,
        allow_remediation=False,
        enable_skills=False,
        enable_mcp=False,
        tools=[],
        session_id=sess_id,
        session_dir=str(session_store),
    )
    turn2_prompt = "不要调用任何工具，请直接用一句话复述你上一轮排查的服务名、根因以及对应的 trace_id。"
    res2_t2 = await runner.run(turn2_prompt, ws_persist, cfg2_turn2)
    print(
        "[M2 Case 2 / Turn 2 (New Process Resume)] "
        f"settled={res2_t2.settled}, text={res2_t2.final_text}"
    )
    assert res2_t2.settled, f"Case 2 Turn 2 失败: {res2_t2.errors}"
    assert "order-worker-service" in res2_t2.final_text, f"Turn 2 未记住服务名: {res2_t2.final_text}"
    assert "tr-oom-4420" in res2_t2.final_text, f"Turn 2 未记住 trace_id: {res2_t2.final_text}"

    print("M2_CONTEXT_VERIFIED_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
