"""Pi Agent --mode rpc 异步 JSONL 调度客户端（严格 LF 帧切分 + 外部超时看门狗）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from loguru import logger

from app.agent.pi_harness.diagnosis import (
    EVIDENCE_TOOLS, evidence_payload, render_diagnosis, submitted_diagnosis, validate_diagnosis,
)
from app.agent.pi_harness.diagnosis_preview import DiagnosisPreview

from app.agent.pi_harness.models import (
    HarnessUsage,
    PiHarnessConfig,
    PiRunResult,
    PiStreamEvent,
    ToolCallTrace,
)
from app.agent.pi_harness.sandbox import SandboxWorkspace, sanitize_pi_session_id
from app.agent.pi_harness.worker_pool import PiWorkerPool
from app.config import config
from app.utils.trace_preview import trace_preview

REPO_ROOT = Path(__file__).resolve().parents[3]
_BLOCK_CODE_RE = re.compile(
    r"\[(HIGH_RISK_BLOCKED|SANDBOX_VIOLATION|LOOP_BREAKER_TRIPPED|LOOP_BREAKER|BUDGET_EXCEEDED)\]"
)
_OFFLOAD_PATH_RE = re.compile(r"\[ARTIFACT_OFFLOADED\].*?saved to '([^']+)'")
_EVIDENCE_ID_RE = re.compile(r"\[Evidence ID:\s*([^\]]+)\]")
_EVIDENCE_TAG_RE = re.compile(r"^\[Evidence ID: [^\r\n]+\]\s*")


async def _drain_pipe(pipe: asyncio.StreamReader | None, tail: bytearray | None = None) -> None:
    if pipe is None:
        return
    while chunk := await pipe.read(8192):
        if tail is not None:
            tail.extend(chunk)
            del tail[:-1024]


def resolve_pi_binary(configured: str | None = None, repo_root: Path = REPO_ROOT) -> str:
    """按优先级解析 Pi 可执行文件，兼容 Linux ext4 安装与仓库本地 runtime。"""
    modules = repo_root / "pi_runtime" / "node_modules"
    local = (
        modules / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
        if os.name == "nt" else modules / ".bin" / "pi"
    )
    candidates = [
        configured or "",
        config.pi_bin_path or "",
        str(local),
        "/home/xhq/.pi-runtime/node_modules/.bin/pi",
        shutil.which("pi") or "",
    ]
    for item in candidates:
        if item and Path(item).exists():
            return item
    raise FileNotFoundError("未找到 pi 可执行文件，请检查 PI_BIN_PATH 或 pi_runtime 安装状态。")


def _extract_tool_output_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            parts = [
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            if parts:
                return "\n".join(parts)
        return json.dumps(result, ensure_ascii=False)
    return str(result)


def _extract_evidence(trace: ToolCallTrace, text: str, artifact: Any, sandbox: SandboxWorkspace) -> dict | None:
    if trace.tool_name not in EVIDENCE_TOOLS or trace.is_error or trace.blocked_code:
        return None
    try:
        if isinstance(artifact, str):
            path = sandbox.resolve_path(artifact)
            if path.parent != sandbox.artifacts_dir or path.suffix != ".log":
                return None
            with path.open(encoding="utf-8") as stream:
                text = stream.read(512 * 1024)
        payload = json.loads(_EVIDENCE_TAG_RE.sub("", text))
    except (ValueError, OSError):
        return None
    return evidence_payload(trace.tool_name, payload)


def _extract_usage_tokens(msg: dict[str, Any]) -> tuple[int, int, int]:
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0
    inp = int(usage.get("input") or usage.get("input_tokens") or 0)
    out = int(usage.get("output") or usage.get("output_tokens") or 0)
    tot = int(usage.get("totalTokens") or usage.get("total_tokens") or (inp + out))
    return inp, out, tot


def _extract_skill_name_from_args(args: Any) -> str | None:
    if not isinstance(args, dict):
        return None
    raw_path = args.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    norm = raw_path.replace("\\", "/").rstrip("/")
    if not norm.endswith("/SKILL.md") and norm != "SKILL.md":
        return None
    parent = Path(norm).parent.name
    return parent or None


class _RpcChild:
    def __init__(self, process: asyncio.subprocess.Process):
        self.process = process
        self.stderr_tail = bytearray()
        self.stderr_task = asyncio.create_task(_drain_pipe(process.stderr, self.stderr_tail))

    async def send(self, payload: dict[str, Any]) -> None:
        if self.process.stdin and not self.process.stdin.is_closing():
            self.process.stdin.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            await self.process.stdin.drain()

    async def readline(self) -> bytes:
        assert self.process.stdout is not None
        return await self.process.stdout.readline()

    async def close(self, settled: bool) -> int | None:
        proc = self.process
        stdout_task = asyncio.create_task(_drain_pipe(proc.stdout))
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=2)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(stdout_task, self.stderr_task), timeout=2)
        return proc.returncode


class PiRpcRunner:
    """通过 JSONL over stdin/stdout 驱动隔离沙盒中的 Pi Agent 子进程。"""

    def __init__(self, repo_root: Path | None = None):
        self.repo_root = (repo_root or REPO_ROOT).resolve()
        self.worker_pool: PiWorkerPool | None = None
        self._resident_sessions: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _resolved_skill_paths(self, cfg: PiHarnessConfig) -> list[Path]:
        if not cfg.enable_skills:
            return []
        raw_paths = cfg.skill_paths or [str(self.repo_root / ".pi" / "skills")]
        resolved: list[Path] = []
        for item in raw_paths:
            p = Path(item)
            if not p.is_absolute():
                p = (self.repo_root / p).resolve()
            else:
                p = p.resolve()
            if p.exists():
                resolved.append(p)
        return resolved

    def build_command(self, cfg: PiHarnessConfig) -> list[str]:
        pi_bin = resolve_pi_binary(cfg.pi_bin_path, self.repo_root)
        ext_path = Path(
            cfg.extension_path or (self.repo_root / ".pi" / "extensions" / "oncall-harness.ts")
        ).resolve()

        effective_tools = list(cfg.tools)
        if cfg.enable_mcp and not any(t.startswith("mcp__") for t in effective_tools):
            effective_tools.append("mcp__*")

        launcher = [pi_bin]
        if Path(pi_bin).suffix in {".js", ".mjs"}:
            node = shutil.which("node")
            if node is None:
                raise FileNotFoundError("运行 Pi JavaScript 入口需要 Node.js")
            launcher = [node, pi_bin]
        cmd = [
            *launcher,
            "--mode",
            "rpc",
            "--provider",
            cfg.provider,
            "--model",
            cfg.model,
        ]

        if cfg.thinking_level is not None:
            cmd.extend(["--thinking", cfg.thinking_level])

        if cfg.session_id:
            session_dir = Path(cfg.session_dir or (self.repo_root / "data" / "sandboxes" / "pi_sessions"))
            if not session_dir.is_absolute():
                session_dir = (self.repo_root / session_dir).resolve()
            cmd.extend(
                [
                    "--session-dir",
                    str(session_dir),
                    "--session-id",
                    sanitize_pi_session_id(cfg.session_id),
                ]
            )
        else:
            cmd.append("--no-session")

        cmd.append("--no-extensions")
        if cfg.enable_mcp:
            cmd.extend(["-e", "builtin:mcp"])
        cmd.extend(["-e", str(ext_path)])

        cmd.extend(
            [
                "--approve",
                "--offline",
                "--no-context-files",
                "--no-skills",
                "--tools",
                ",".join(effective_tools),
            ]
        )

        if cfg.enable_skills:
            for skill_path in self._resolved_skill_paths(cfg):
                cmd.extend(["--skill", str(skill_path)])

        if not cfg.enable_mcp:
            cmd.append("--no-mcp")

        if cfg.system_prompt:
            cmd.extend(["--system-prompt", cfg.system_prompt])
        if cfg.append_system_prompt:
            cmd.extend(["--append-system-prompt", cfg.append_system_prompt])

        return cmd

    async def stream_run(
        self,
        prompt: str,
        sandbox: SandboxWorkspace,
        cfg: PiHarnessConfig,
        *,
        command_override: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> AsyncIterator[PiStreamEvent]:
        """以异步事件流形式执行 Pi Agent 排障任务，末尾发出 complete/error 事件。"""
        session_lock = contextlib.nullcontext()
        if self.worker_pool is not None and cfg.session_id:
            # Pi SDK caches some provider resources by session id process-wide.
            session_lock = self._resident_sessions.setdefault(sanitize_pi_session_id(cfg.session_id), asyncio.Lock())
        async with session_lock, contextlib.aclosing(
            self._stream_run(prompt, sandbox, cfg, command_override=command_override, extra_env=extra_env)
        ) as stream:
            async for event in stream:
                yield event

    async def _stream_run(
        self,
        prompt: str,
        sandbox: SandboxWorkspace,
        cfg: PiHarnessConfig,
        *,
        command_override: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> AsyncIterator[PiStreamEvent]:
        agent_dir = Path(cfg.agent_dir or config.pi_agent_dir)
        if not agent_dir.is_absolute():
            agent_dir = (self.repo_root / agent_dir).resolve()

        allowed_dirs = [Path(p) for p in cfg.allowed_read_dirs]
        for skill_dir in self._resolved_skill_paths(cfg):
            if skill_dir not in allowed_dirs:
                allowed_dirs.append(skill_dir)

        remote_servers = config.pi_remote_mcp_servers() if cfg.use_managed_mcp else {}
        shared_builtins = (
            config.pi_builtin_http_servers()
            if cfg.use_managed_mcp and not cfg.eval_fixture_dir and not cfg.mcp_config_path
            else {}
        )
        fixture_dir = Path(cfg.eval_fixture_dir) if cfg.eval_fixture_dir else None
        if fixture_dir is not None and not fixture_dir.is_absolute():
            fixture_dir = (self.repo_root / fixture_dir).resolve()
        fixture_metric_window = None
        if fixture_dir is not None:
            with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                fixture = json.loads((fixture_dir / "monitor.json").read_text(encoding="utf-8"))
                start, end = fixture["metric_observation_window"]
                fixture_metric_window = float(start), float(end)
        inventory_file = sandbox.resolve_path(f".pi/mcp-tools-{sandbox.run_id}.json")
        staged_mcp = None
        if cfg.enable_mcp:
            mcp_tpl = Path(cfg.mcp_config_path or (self.repo_root / ".pi" / "mcp.json"))
            if not mcp_tpl.is_absolute():
                mcp_tpl = (self.repo_root / mcp_tpl).resolve()
            if mcp_tpl.exists():
                staged_mcp = sandbox.stage_mcp_config(
                    mcp_tpl,
                    python_bin=sys.executable,
                    repo_root=self.repo_root,
                    eval_fixture_dir=fixture_dir,
                    remote_servers=remote_servers,
                    builtin_http_servers=shared_builtins,
                    require_live_data=config.oncall_require_live_data,
                )

        api_base, active_api_key = config.get_provider_api_config(cfg.provider)
        staged_agent_dir = sandbox.stage_agent_dir(
            agent_dir,
            provider=cfg.provider,
            model_id=cfg.model,
            api_base=api_base,
            api_key_env_var="LLM_API_KEY",
            thinking_format=cfg.thinking_format,
        )

        env = sandbox.build_sanitized_env(
            agent_dir=staged_agent_dir,
            llm_api_key=active_api_key if cfg.thinking_format else config.llm_api_key or active_api_key,
            qwen_api_key="" if cfg.thinking_format else config.qwen_api_key,
            deepseek_api_key="" if cfg.thinking_format else config.deepseek_api_key or config.llm_api_key,
            max_steps=cfg.max_steps,
            max_tokens=cfg.max_tokens,
            max_wall_seconds=cfg.max_wall_seconds,
            loop_repeat_limit=cfg.loop_repeat_limit,
            max_consecutive_errors=cfg.max_consecutive_errors,
            allow_remediation=cfg.allow_remediation,
            artifact_offload_chars=cfg.artifact_offload_chars,
            allowed_read_dirs=allowed_dirs,
            extra_env={
                **(extra_env or {}),
                "ONCALL_MCP_INVENTORY_FILE": str(inventory_file),
                "ONCALL_REMOTE_MCP_PREFIXES": ",".join(
                    f"mcp__{name.replace('-', '_')}__" for name in (shared_builtins | remote_servers)
                ),
            },
        )

        use_worker = (
            self.worker_pool is not None
            and command_override is None and cfg.extension_path is None and cfg.pi_bin_path is None
            and not cfg.eval_fixture_dir and not cfg.mcp_config_path and not cfg.allow_remediation
            and (not cfg.enable_mcp or (staged_mcp is not None and set(shared_builtins) == {"cls", "monitor"}))
        )
        t0 = time.perf_counter()
        result = PiRunResult(
            run_id=sandbox.run_id,
            session_id=cfg.session_id,
            provider=cfg.provider,
            model=cfg.model,
            fixture_metric_window=fixture_metric_window,
        )
        text_chunks: list[str] = []
        last_assistant_text: str | None = None
        diagnosis_preview = DiagnosisPreview()
        active_tools: dict[str, ToolCallTrace] = {}
        turns = 0
        prompt_id = f"req-{sandbox.run_id}"
        connections = contextlib.AsyncExitStack()
        transport = None
        try:
            if use_worker:
                assert self.worker_pool is not None
                session_id = sanitize_pi_session_id(cfg.session_id) if cfg.session_id else None
                session_dir = Path(cfg.session_dir or self.repo_root / "data/sandboxes/pi_sessions")
                tools = list(cfg.tools)
                if cfg.enable_mcp and not any(name.startswith("mcp__") for name in tools):
                    tools.append("mcp__*")
                transport = await connections.enter_async_context(self.worker_pool.checkout(sandbox.run_id, {
                    "cwd": str(sandbox.root),
                    "agent_dir": str(staged_agent_dir),
                    "mcp_config": str(staged_mcp) if staged_mcp else None,
                    "provider": cfg.provider,
                    "model": cfg.model,
                    "api_key": active_api_key,
                    "thinking_level": cfg.thinking_level,
                    "session_id": session_id,
                    "session_dir": str((self.repo_root / session_dir).resolve()),
                    "system_prompt": cfg.system_prompt,
                    "append_system_prompt": cfg.append_system_prompt,
                    "skills": [str(path) for path in self._resolved_skill_paths(cfg)],
                    "tools": tools,
                    "harness_env": {key: value for key, value in env.items() if key.startswith("ONCALL_")},
                }))
                t0 = time.perf_counter()  # The Worker slot has been assigned.
            else:
                cmd = command_override or self.build_command(cfg)
                proc = await asyncio.create_subprocess_exec(
                    *cmd, cwd=str(sandbox.root), env=env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    limit=4 * 1024 * 1024,
                )
                transport = _RpcChild(proc)
            yield PiStreamEvent(
                type="status",
                message=f"启动 Pi 沙盒内核 ({cfg.provider}/{cfg.model})",
                data={"run_id": sandbox.run_id, "execution_mode": "worker" if use_worker else "subprocess"},
            )
            await asyncio.wait_for(
                transport.send({"id": prompt_id, "type": "prompt", "message": prompt}),
                timeout=max(0, cfg.max_wall_seconds - (time.perf_counter() - t0)),
            )
            while True:
                remaining = cfg.max_wall_seconds - (time.perf_counter() - t0)
                if remaining <= 0:
                    raise asyncio.TimeoutError

                try:
                    raw_line = await asyncio.wait_for(
                        transport.readline(),
                        timeout=min(remaining, 5.0),
                    )
                except asyncio.TimeoutError:
                    continue

                if not raw_line:
                    break

                # 严格按 LF 拆行，避免 U+2028/U+2029 破坏 JSONL 帧
                line = raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    result.errors.append(f"Invalid JSONL record: {exc}")
                    continue

                if not isinstance(record, dict):
                    result.errors.append("Invalid Pi RPC record: expected an object.")
                    break
                rtype = str(record.get("type", "unknown"))
                if rtype not in result.raw_event_types:
                    result.raw_event_types.append(rtype)

                if rtype == "response":
                    if record.get("id") == prompt_id and not record.get("success", True):
                        err_msg = str(record.get("error") or "Prompt rejected by Pi RPC")
                        result.errors.append(err_msg)
                        break
                    continue

                tools = None
                if rtype == "mcp_inventory":
                    tools = record.get("tools")
                elif rtype in {"tool_execution_start", "message_end", "agent_settled"} and inventory_file.is_file():
                    # Short-lived RPC publishes via a file that can be mid-write.
                    with contextlib.suppress(FileNotFoundError, json.JSONDecodeError):
                        tools = json.loads(inventory_file.read_text(encoding="utf-8"))
                        inventory_file.unlink(missing_ok=True)
                if isinstance(tools, list):
                    yield PiStreamEvent(type="mcp_inventory", data={
                        "tools": [name for name in tools if isinstance(name, str)],
                        "remote_servers": remote_servers,
                    })

                if rtype in {"turn_start", "turn_end"}:
                    if rtype == "turn_start":
                        if diagnosis_preview.visible:
                            yield PiStreamEvent(type="report_preview")
                        diagnosis_preview = DiagnosisPreview()
                        turns += 1
                    if turns:
                        yield PiStreamEvent(type=rtype, data={"turn_index": turns})
                    continue

                if rtype == "message_update":
                    ev = record.get("assistantMessageEvent") or {}
                    kind = ev.get("type")
                    if kind == "text_delta":
                        delta = str(ev.get("delta", ""))
                        if delta:
                            text_chunks.append(delta)
                            yield PiStreamEvent(type="text_delta", message=delta)
                    elif kind in {"thinking_start", "thinking_delta", "thinking_end"}:
                        block_index = ev.get("contentIndex")
                        if isinstance(block_index, int) and block_index >= 0:
                            text = ev.get("delta" if kind == "thinking_delta" else "content")
                            yield PiStreamEvent(
                                type="thinking",
                                message=text if isinstance(text, str) else "",
                                data={"phase": kind.removeprefix("thinking_"), "block_index": block_index},
                            )
                    elif kind == "error":
                        result.errors.append(str(ev))
                    else:
                        preview = diagnosis_preview.consume(ev)
                        if preview is not None:
                            yield PiStreamEvent(type="report_preview", message=preview)
                    continue

                if rtype == "message_end":
                    msg = record.get("message") or {}
                    if isinstance(msg, dict):
                        inp, out, tot = _extract_usage_tokens(msg)
                        result.usage.input_tokens += inp
                        result.usage.output_tokens += out
                        result.usage.total_tokens += tot
                        if msg.get("role") == "assistant":
                            last_assistant_text = ""
                            if msg.get("stopReason") == "stop":
                                last_assistant_text = "".join(
                                    part["text"] for part in msg.get("content") or []
                                    if isinstance(part, dict) and part.get("type") == "text"
                                    and isinstance(part.get("text"), str)
                                ).strip()
                        if msg.get("stopReason") == "error" or msg.get("errorMessage"):
                            result.errors.append(str(msg.get("errorMessage") or "Model error"))
                    continue

                if rtype == "tool_execution_start":
                    tc_id = str(record.get("toolCallId", ""))
                    t_name = str(record.get("toolName", "unknown"))
                    if t_name != "submit_diagnosis" and diagnosis_preview.invalidate():
                        yield PiStreamEvent(type="report_preview")
                    trace = ToolCallTrace(
                        tool_call_id=tc_id,
                        tool_name=t_name,
                        args=record.get("args"),
                    )
                    active_tools[tc_id] = trace
                    yield PiStreamEvent(
                        type="tool_start",
                        message=f"调用工具 {t_name}",
                        data={"tool_call_id": tc_id, "tool_name": t_name, "args": record.get("args")},
                    )
                    continue

                if rtype == "tool_execution_end":
                    tc_id = str(record.get("toolCallId", ""))
                    t_name = str(record.get("toolName", "unknown"))
                    is_err = bool(record.get("isError", False))
                    duration_ms = record.get("durationMs")
                    tool_result = record.get("result")
                    out_text = _extract_tool_output_text(tool_result)
                    match = _BLOCK_CODE_RE.search(out_text) if is_err else None
                    blocked_code = match.group(1) if match else None
                    offload_match = _OFFLOAD_PATH_RE.search(out_text)
                    offloaded_path = offload_match.group(1) if offload_match else None
                    ev_id_match = _EVIDENCE_ID_RE.search(out_text)
                    evidence_id = ev_id_match.group(1).strip() if ev_id_match else None

                    trace = active_tools.pop(
                        tc_id,
                        ToolCallTrace(tool_call_id=tc_id, tool_name=t_name),
                    )
                    trace.evidence_id = evidence_id
                    trace.is_error = is_err
                    trace.duration_ms = int(duration_ms) if duration_ms is not None else None
                    trace.blocked_code = blocked_code
                    trace.offloaded_artifact = offloaded_path
                    trace.output_preview = out_text[:400]
                    details = tool_result.get("details") if isinstance(tool_result, dict) else None
                    artifact = details.get("offloaded_artifact") if isinstance(details, dict) else None
                    trace.evidence = _extract_evidence(trace, out_text, artifact, sandbox)
                    result.tool_traces.append(trace)
                    if t_name == "submit_diagnosis" and (is_err or blocked_code) and diagnosis_preview.invalidate():
                        yield PiStreamEvent(type="report_preview")

                    if offloaded_path and offloaded_path not in result.offloaded_artifacts:
                        result.offloaded_artifacts.append(offloaded_path)

                    if t_name == "read" and not is_err:
                        skill_name = _extract_skill_name_from_args(trace.args)
                        if skill_name and skill_name not in result.skills_loaded:
                            result.skills_loaded.append(skill_name)

                    if blocked_code:
                        blocked_info = {
                            "tool_call_id": tc_id,
                            "tool_name": t_name,
                            "code": blocked_code,
                            "reason": out_text[:300],
                        }
                        result.blocked_events.append(blocked_info)
                        yield PiStreamEvent(type="blocked", message=out_text[:300], data=blocked_info)

                    yield PiStreamEvent(
                        type="tool_end",
                        message=f"工具 {t_name} 执行完成",
                        data={
                            **trace.model_dump(exclude={"evidence"}),
                            "result_preview": trace_preview(out_text),
                        },
                    )
                    continue

                if rtype == "agent_settled":
                    result.settled = True
                    result.aborted = bool(record.get("aborted", result.aborted))
                    break

        except asyncio.TimeoutError:
            result.status = "timeout"
            result.errors.append(f"Wall-clock timeout ({cfg.max_wall_seconds}s) exceeded.")
            result.aborted = True
            if isinstance(transport, _RpcChild):
                with contextlib.suppress(OSError, asyncio.TimeoutError):
                    await asyncio.wait_for(transport.send({"id": f"abort-{sandbox.run_id}", "type": "abort"}), 0.25)
        except (OSError, ValueError) as error:
            result.errors.append(str(error))
        finally:
            try:
                if transport is not None:
                    result.exit_code = await transport.close(result.settled)
            finally:
                await connections.aclose()
                inventory_file.unlink(missing_ok=True)

        result.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        result.usage.turns = turns
        submission = submitted_diagnosis(result)
        result.final_text = (
            last_assistant_text if submission is None and last_assistant_text is not None
            else "".join(text_chunks).strip()
        )
        if result.status != "timeout":
            if result.aborted:
                result.status = "aborted"
            elif result.exit_code == 0 and result.settled and not result.errors and (
                result.final_text or submission is not None
            ):
                result.status = "completed"
                if not result.final_text:
                    result.final_text = render_diagnosis(validate_diagnosis(result))
            elif not result.errors:
                result.errors.append(
                    f"Pi exited with code {result.exit_code} before successful settlement."
                    if not result.settled or result.exit_code != 0 else "Pi returned neither text nor a valid diagnosis submission."
                )
        if isinstance(transport, _RpcChild) and transport.stderr_tail and result.status != "completed":
            logger.debug("Pi RPC exited with stderr output (run {}, exit {}).", sandbox.run_id, result.exit_code)
        event_type = "complete" if result.status == "completed" else "error"
        yield PiStreamEvent(
            type=event_type, message=result.errors[0] if result.errors else result.status, data=result.model_dump(),
        )

    async def run(
        self,
        prompt: str,
        sandbox: SandboxWorkspace,
        cfg: PiHarnessConfig,
        *,
        command_override: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> PiRunResult:
        """执行单次排障并直接返回最终 PiRunResult。"""
        final_result: PiRunResult | None = None
        async for ev in self.stream_run(
            prompt,
            sandbox,
            cfg,
            command_override=command_override,
            extra_env=extra_env,
        ):
            if ev.type in {"complete", "error"}:
                final_result = PiRunResult.model_validate(ev.data)
        if final_result is None:
            raise RuntimeError("PiRpcRunner stream ended without complete event.")
        return final_result
