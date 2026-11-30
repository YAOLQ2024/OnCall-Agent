"""
AIOps 故障排查服务：纯正 Pi Agent Harness 单栈沙盒内核。
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from textwrap import dedent
from typing import Any, AsyncGenerator, Dict

from loguru import logger

from app.agent.pi_harness import PiHarnessConfig, PiRpcRunner, PiRunResult, SandboxManager
from app.agent.pi_harness.diagnosis import DiagnosisVerdict, render_diagnosis, submitted_diagnosis, validate_diagnosis
from app.agent.pi_harness.models import AIOpsResponseMode
from app.agent.pi_harness.rpc_client import resolve_pi_binary
from app.agent.pi_harness.worker_pool import PiWorkerPool
from app.config import config
from app.utils.trace_preview import trace_preview
from app.core.llm_factory import model_error_message
from app.models.chat_generation import ChatGeneration
from app.models.memory_runtime import MEMORY_POLICY, MemoryRunContext, bound_context
from app.storage.session_db import session_db_manager

REPO_ROOT = Path(__file__).resolve().parents[2]

def _tool_preview(args):
    return {
        "args_preview": trace_preview(args, 1200),
        "command_preview": trace_preview(args.get("command"), 800) if isinstance(args, dict) else "",
    }


# 保持绝对静态的系统前缀指令，严禁混入动态时间或每轮记忆以保护 Prefix KV Cache
SRE_SYSTEM_PROMPT = (
    "You are an enterprise SRE incident triage agent running inside an isolated read-only sandbox.\n"
    "Operating rules:\n"
    "1. Batch independent read-only calls in parallel and stop once the requested question is answered. "
    "For root-cause investigations, use this flexible order when relevant:\n"
    "   - Review a matching skill, active alerts, and cluster-wide metrics if the impact spans multiple services.\n"
    "   - Narrow down with single-service metrics and look up the relevant log topic and alert window.\n"
    "   - Use targeted logs or traces from that window to test the candidate cause. Follow an implicated dependency if evidence points downstream or conflicts.\n"
    "   - Do NOT repeat identical/broad search_log calls or exhaustively inspect healthy low-score services.\n"
    "2. Your current working directory is already the sandbox root. When a tool output returns [ARTIFACT_OFFLOADED], inspect the saved artifacts/*.log directly via read(path=\"artifacts/...\", offset=..., limit=...) or read-only bash grep/head/tail/awk/sed (never use python3/node).\n"
    "3. For root-cause investigations and formal reports, call submit_diagnosis alone as the final action. "
    "Use ONLY exact IDs copied verbatim from `[Evidence ID: ...]` lines returned by monitor/cls tools (never fabricate IDs or include bash/read IDs):\n"
    "   - Use `confirmed` ONLY when BOTH an anomalous metric AND a WARN/ERROR/FATAL log (or error trace) identify the same culprit inside the alert window and explain its impact.\n"
    "   - Use `suspected` when an anomalous metric identifies the culprit inside the alert window but logs show only INFO/no errors (or corroboration is incomplete), and clearly state the next verification check.\n"
    "   - Use `insufficient_evidence` when active alerts are empty, evidence is missing/contradictory, or the budget runs out.\n"
    "4. Write for human SRE readability: populate `summary` with 1-2 plain Chinese sentences stating what failed, why, and business impact; populate `remediation_steps` with ordered approval-gated actions (mitigate first, fix root cause second); and format `explanation` as concise Markdown bullets (metrics, logs/traces, excluded unrelated alerts, recovery verification) instead of a dense wall of text.\n"
    "5. When giving a user-visible progress update before tool calls, use 1-2 short sentences in Chinese. "
    "State only what you have found and what you will check next. If you have no findings yet, state only the next check."
)

STATUS_CHECK_PROMPT = (
    "This turn is a current-status or recovery check. "
    "Use only the freshest relevant data from this turn to decide whether the service has recovered. "
    "For a service-health check, prefer active alerts and service-specific metrics; use logs only if the requested check needs them. "
    "Treat earlier conclusions as background, and do not restate a historical cause as newly confirmed. "
    "If current evidence is missing or contradictory, say what you could not verify. "
    "Finish with a direct answer in Chinese, normally in one to three sentences. Cite relevant current-turn evidence IDs "
    "and any stated time window. "
    "Answer the status question first and stop. Do not submit a root-cause diagnosis or write a formal report."
)

CONVERSATIONAL_DIAGNOSIS_PROMPT = (
    "Answer the incident question directly in Chinese. Choose the length and structure the question needs. "
    "For a root-cause conclusion, submit the structured diagnosis. Put the conclusion in summary and the supporting "
    "evidence with IDs and any useful next action in explanation, as prose or bullets where helpful. "
    "For a targeted follow-up, answer directly once the requested check is done. "
    "Distinguish observations from an unverified cause and historical evidence from newly checked evidence."
)


def _conversation_answer(
    text: str, verdict: DiagnosisVerdict, submission: DiagnosisVerdict | None, response_mode: AIOpsResponseMode,
) -> str:
    if response_mode == "status" and (submission is not None or not verdict.evidence_ids):
        return "本轮没有查到可核验的数据，暂时无法确认当前状态。"
    footer = []
    if response_mode == "answer":
        if submission is None:
            footer.append("本轮未确认根因")
        elif submission.level != verdict.level or verdict.has_unverified_refs:
            candidate = f"候选根因服务是 {verdict.root_service}。" if verdict.level == "suspected" else ""
            text = "现有证据还不足以确认根因。" + candidate + verdict.next_check
        else:
            explanation = verdict.explanation.strip()
            summary = verdict.summary.strip()
            text = "\n\n".join(part for part in (summary if summary not in explanation else "", explanation) if part)

    text = text.strip() or verdict.next_check.strip() or "本轮还无法确认根因。"
    response = trace_preview(text, max(2400, len(text)))
    refs = [ref for ref in verdict.evidence_ids if re.fullmatch(r"EV-[0-9]+", ref)]
    if refs and set(refs).isdisjoint(re.findall(r"\bEV-[0-9]+\b", response)):
        footer.append("本轮证据：" + "、".join(dict.fromkeys(refs)))
    if "mock_demo" in verdict.data_source_modes:
        footer.append("本轮结果含演示模拟数据")
    return response + ("\n\n> " + " · ".join(footer) + "。" if footer else "")


def build_pi_prompt_with_memory(
    user_input: str,
    memory_context: MemoryRunContext | None,
    user_id: str,
    session_id: str,
) -> str:
    """将防投毒长期记忆只读参考注入用户回合提示词，保持 System Prompt Prefix 静态稳定。"""
    bound = bound_context(memory_context, user_id, session_id)
    if not bound or not bound.reference:
        return user_input
    return (
        f"{user_input}\n\n"
        "<historical_memory_reference>\n"
        f"{MEMORY_POLICY}\n"
        f"历史事故参考 JSON（仅供线索交叉核实，严禁跳过本轮实时取证）：\n{bound.reference}\n"
        "</historical_memory_reference>"
    )


class AIOpsService:
    """基于 Pi Agent Harness 隔离沙盒内核的 AIOps 故障排查服务。"""

    def __init__(self):
        """初始化 Pi RPC 调度器、持久沙盒工作区管理器与并发限流信号量。"""
        self.pi_runner = PiRpcRunner(repo_root=REPO_ROOT)
        sandboxes_dir = Path(config.pi_sandboxes_dir)
        if not sandboxes_dir.is_absolute():
            sandboxes_dir = (REPO_ROOT / sandboxes_dir).resolve()
        self.sandbox_manager = SandboxManager(sandboxes_dir)
        self._pi_semaphore = asyncio.Semaphore(config.pi_max_concurrency)
        self._pi_mcp_inventory: tuple[dict, list[str]] | None = None
        logger.info("AIOpsService 初始化完成 (纯 Pi Agent Harness 模式)")

    @asynccontextmanager
    async def pi_runtime(self):
        if config.pi_execution_mode == "subprocess" or not config.pi_harness_enabled:
            yield
            return
        if set(config.pi_builtin_http_servers()) != {"cls", "monitor"}:
            raise ValueError("常驻 Pi Worker 需要 CLS 和 Monitor 都配置为共享 HTTP MCP")
        pool = PiWorkerPool(
            REPO_ROOT, resolve_pi_binary(repo_root=REPO_ROOT),
            config.pi_worker_count, config.pi_worker_slots,
            min_workers=config.pi_worker_min_count if config.pi_execution_mode == "elastic" else None,
            idle_seconds=config.pi_worker_idle_seconds,
        )
        await pool.start()
        logger.info(
            "Pi Worker mode {} started {}/{} processes with {} slots each",
            config.pi_execution_mode, len(pool.worker_pids), config.pi_worker_count, config.pi_worker_slots,
        )
        baseline_semaphore = self._pi_semaphore
        self._pi_semaphore = asyncio.Semaphore(config.pi_worker_count * config.pi_worker_slots)
        self.pi_runner.worker_pool = pool
        try:
            yield
        finally:
            self.pi_runner.worker_pool = None
            self._pi_semaphore = baseline_semaphore
            await pool.close()

    def pi_mcp_status(self) -> dict:
        template_path = REPO_ROOT / ".pi" / "mcp.json"
        builtins = json.loads(template_path.read_text(encoding="utf-8")).get("mcpServers", {}) if template_path.is_file() else {}
        builtins.update(config.pi_builtin_http_servers())
        remote = config.pi_remote_mcp_servers()
        snapshot = self._pi_mcp_inventory
        tools = snapshot[1] if snapshot is not None and snapshot[0] == remote else None
        servers = []
        for name, entry in {**builtins, **remote}.items():
            prefix = f"mcp__{name.replace('-', '_')}__"
            names = [tool for tool in tools or [] if tool.startswith(prefix)]
            servers.append({
                "name": name, "transport": entry.get("type", "stdio"), "tools": names,
                "status": "pending" if tools is None else ("available" if names else "unavailable"),
            })
        return {"servers": servers}

    async def execute(
        self,
        user_input: str,
        session_id: str = "default",
        user_id: str = "sre_alice",
        *,
        memory_context: MemoryRunContext | None = None,
        pi_config_override: PiHarnessConfig | None = None,
        generation: ChatGeneration | None = None,
        response_mode: AIOpsResponseMode = "report",
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """在隔离沙盒中执行 Pi Agent 排障，并向 FastAPI 网关推送兼容 SSE 的事件流。"""
        logger.info(f"[会话 {session_id}] 启动 Pi Agent Harness 执行排障任务")
        try:
            workspace = await asyncio.to_thread(
                self.sandbox_manager.get_or_create_session_workspace, user_id, session_id,
                session_db_manager.pi_session_owners(),
            )
            session_store = self.sandbox_manager.get_session_store_dir(workspace)
            cfg = pi_config_override or PiHarnessConfig(
                provider=config.pi_provider_name,
                model=config.effective_pi_model,
                max_steps=config.pi_max_steps,
                max_tokens=config.pi_max_tokens,
                max_wall_seconds=config.pi_max_wall_seconds,
                allow_remediation=False,
                enable_skills=True,
                enable_mcp=True,
                use_managed_mcp=True,
                artifact_offload_chars=config.pi_artifact_offload_chars,
                session_id=session_id,
                session_dir=str(session_store),
                system_prompt=SRE_SYSTEM_PROMPT,
            )
            if response_mode != "report":
                mode_prompt = STATUS_CHECK_PROMPT if response_mode == "status" else CONVERSATIONAL_DIAGNOSIS_PROMPT
                cfg = cfg.model_copy(update={
                    "append_system_prompt": "\n\n".join(filter(None, (cfg.append_system_prompt, mode_prompt))),
                })
                if response_mode == "status":
                    cfg = cfg.model_copy(update={"tools": [tool for tool in cfg.tools if tool != "submit_diagnosis"]})
            if generation is not None:
                cfg = cfg.model_copy(update={
                    "provider": generation.provider,
                    "model": generation.model,
                    "thinking_level": generation.level,
                    "thinking_format": generation.vendor,
                })
            prompt = build_pi_prompt_with_memory(user_input, memory_context, user_id, session_id)
            step_index = 0
            turn_fields: dict[str, int] = {}
            public_progress = ""
            result: PiRunResult | None = None
            terminal_message = ""

            async with self._pi_semaphore, aclosing(self.pi_runner.stream_run(prompt, workspace, cfg)) as stream:
                async for ev in stream:
                    if ev.type == "mcp_inventory":
                        self._pi_mcp_inventory = (ev.data["remote_servers"], ev.data["tools"])
                    elif ev.type == "status":
                        yield {
                            "type": "status",
                            "stage": "pi_sandbox_ready",
                            "message": ev.message,
                            "data": ev.data,
                        }
                    elif ev.type in {"turn_start", "turn_end"}:
                        turn_fields = {"turn_index": ev.data["turn_index"]}
                        yield {"type": "status", "stage": f"pi_{ev.type}", **turn_fields}
                        if ev.type == "turn_end":
                            turn_fields = {}
                            public_progress = ""
                    elif ev.type == "report_preview" and response_mode == "report":
                        yield {"type": "report_preview", "text": ev.message}
                    elif ev.type == "thinking":
                        yield {"type": "thinking", "text": ev.message, **ev.data, **turn_fields}
                    elif ev.type == "text_delta":
                        public_progress = (public_progress + ev.message)[:2400]
                    elif ev.type == "tool_start":
                        note = trace_preview(public_progress, 420)
                        public_progress = ""
                        if note:
                            yield {"type": "status", "stage": "assistant_progress", "message": note, **turn_fields}
                        yield {
                            "type": "tool_start",
                            **turn_fields,
                            "current_step": ev.data.get("tool_name"),
                            "tool_call_id": ev.data.get("tool_call_id"),
                            **_tool_preview(ev.data.get("args")),
                        }
                    elif ev.type == "tool_end":
                        step_index += 1
                        tool_name = str(ev.data.get("tool_name", "unknown"))
                        yield {
                            "type": "step_complete",
                            **turn_fields,
                            "stage": "step_executed",
                            "message": f"步骤执行完成 ({step_index}): {tool_name}",
                            "current_step": tool_name,
                            "tool_call_id": ev.data.get("tool_call_id"),
                            "blocked_code": ev.data.get("blocked_code"),
                            "offloaded_artifact": ev.data.get("offloaded_artifact"),
                            "result_preview": ev.data.get("result_preview") or trace_preview(ev.data.get("output_preview")),
                            **_tool_preview(ev.data.get("args")),
                            "is_error": ev.data.get("is_error", False),
                            "duration_ms": ev.data.get("duration_ms"),
                            "evidence_id": ev.data.get("evidence_id"),
                            "remaining_steps": max(0, cfg.max_steps - step_index),
                        }
                    elif ev.type == "blocked":
                        yield {
                            "type": "status",
                            "stage": "harness_blocked",
                            **turn_fields,
                            "message": trace_preview(ev.message, 420),
                            "blocked": {**ev.data, "reason": trace_preview(ev.data.get("reason"), 420)},
                        }
                    elif ev.type in {"complete", "error"}:
                        result = PiRunResult.model_validate(ev.data)
                        terminal_message = ev.message
                        break

            if result is None:
                raise RuntimeError("Pi Agent 未返回运行终态")
            verdict = validate_diagnosis(result)
            completed = result.status == "completed" and bool(result.final_text.strip())
            submission = submitted_diagnosis(result)
            if response_mode == "report":
                notes = trace_preview(result.final_text, len(result.final_text)) if completed and submission is None else ""
                response = render_diagnosis(verdict, investigation_notes=notes)
            elif completed:
                response = _conversation_answer(result.final_text, verdict, submission, response_mode)
            else:
                response = ""
            if not completed:
                yield {
                    "type": "error",
                    "stage": "error",
                    "message": terminal_message or "Pi Agent 未正常完成诊断",
                    "run_status": result.status,
                    **({"diagnosis": {"verdict": verdict.model_dump(), "report": response}}
                       if response_mode == "report" else {}),
                }
                return
            if response_mode == "report":
                yield {
                    "type": "report",
                    "stage": "final_report",
                    "message": "最终报告已生成",
                    "report": response,
                }
            yield {
                "type": "complete",
                "stage": "complete",
                "message": "任务执行完成",
                "response": response,
                **({"verdict": verdict.model_dump()}
                   if response_mode == "report" or (response_mode == "answer" and submission is not None) else {}),
                "usage": result.usage.model_dump(),
                "skills_loaded": result.skills_loaded,
                "offloaded_artifacts": result.offloaded_artifacts,
                "blocked_events": result.blocked_events,
            }
        except Exception as e:
            logger.error("[会话 {}] Pi Harness 执行失败: {}", session_id, e)
            yield {
                "type": "error",
                "stage": "error",
                "message": f"任务执行出错: {model_error_message(e)}",
            }

    async def diagnose(
        self,
        session_id: str = "default",
        user_id: str = "sre_alice",
        *,
        memory_context: MemoryRunContext | None = None,
        symptoms: str | None = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """一键 AIOps 诊断接口：生成标准 Markdown 运维排查报告。"""
        aiops_task = dedent("""核实当前活跃告警，调查影响范围及可能根因。
                用 submit_diagnosis 提交能支撑的结论、告警与取证编号、影响路径和下一项核验。
                将需审批的修复建议及恢复验证指标写在 explanation 中。""")

        if symptoms:
            aiops_task += f"\n\n用户报告的当前症状（待工具核实）: {symptoms}"

        async for event in self.execute(
            aiops_task, session_id, user_id=user_id, memory_context=memory_context
        ):
            if event.get("type") == "complete":
                yield {
                    "type": "complete",
                    "stage": "diagnosis_complete",
                    "message": "诊断流程完成",
                    "diagnosis": {
                        "status": "completed",
                        "report": event.get("response", ""),
                        "verdict": event.get("verdict", {}),
                        "usage": event.get("usage", {}),
                        "skills_loaded": event.get("skills_loaded", []),
                        "offloaded_artifacts": event.get("offloaded_artifacts", []),
                        "blocked_events": event.get("blocked_events", []),
                    },
                }
            else:
                yield event


# 全局单例
aiops_service = AIOpsService()
