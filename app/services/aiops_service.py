"""
AIOps 故障排查服务：纯正 Pi Agent Harness 单栈沙盒内核。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from pathlib import Path
from textwrap import dedent
from typing import Any, AsyncGenerator, Dict

from loguru import logger

from app.agent.pi_harness import PiHarnessConfig, PiRpcRunner, PiRunResult, SandboxManager
from app.agent.pi_harness.diagnosis import render_diagnosis, validate_diagnosis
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
    "1. Batch independent read-only calls in parallel to finish in 4-7 turns:\n"
    "   - Turn 1: in parallel, read() the matching SKILL.md (if any in <available_skills>), call mcp__monitor__list_active_alerts(), and for cluster-wide alerts call mcp__monitor__query_all_services_metrics().\n"
    "   - Turn 2: in parallel, query single-service monitor metrics for the top 1-2 anomalous services plus mcp__cls__search_topic_by_service_name() and mcp__cls__get_current_timestamp().\n"
    "   - Turn 3: run 1-2 targeted mcp__cls__search_log() calls inside the explicit alert start/end window. If top 1-2 only show downstream symptoms or evidence conflicts, follow the implicated dependency along logs/traces outside the initial ranking.\n"
    "   - Do NOT repeat identical/broad search_log calls or exhaustively inspect healthy low-score services.\n"
    "2. Your current working directory is already the sandbox root. When a tool output returns [ARTIFACT_OFFLOADED], inspect the saved artifacts/*.log directly via read(path=\"artifacts/...\", offset=..., limit=...) or read-only bash grep/head/tail/awk/sed (never use python3/node).\n"
    "3. Call submit_diagnosis alone as the final action. Use ONLY exact IDs copied verbatim from `[Evidence ID: ...]` lines returned by monitor/cls tools (never fabricate IDs or include bash/read IDs):\n"
    "   - Use `confirmed` ONLY when BOTH an anomalous metric AND a WARN/ERROR/FATAL log (or error trace) identify the same culprit inside the alert window and explain its impact.\n"
    "   - Use `suspected` when an anomalous metric identifies the culprit inside the alert window but logs show only INFO/no errors (or corroboration is incomplete), and clearly state the next verification check.\n"
    "   - Use `insufficient_evidence` when active alerts are empty, evidence is missing/contradictory, or the budget runs out.\n"
    "4. Write for human SRE readability: populate `summary` with 1-2 plain Chinese sentences stating what failed, why, and business impact; populate `remediation_steps` with ordered approval-gated actions (mitigate first, fix root cause second); and format `explanation` as concise Markdown bullets (metrics, logs/traces, excluded unrelated alerts, recovery verification) instead of a dense wall of text."
)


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
                append_system_prompt=SRE_SYSTEM_PROMPT,
            )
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
                    elif ev.type == "report_preview":
                        yield {"type": "report_preview", "text": ev.message}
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
            report = render_diagnosis(verdict)
            if result.status != "completed" or not result.final_text.strip():
                yield {
                    "type": "error",
                    "stage": "error",
                    "message": terminal_message or "Pi Agent 未正常完成诊断",
                    "run_status": result.status,
                    "diagnosis": {"verdict": verdict.model_dump(), "report": report},
                }
                return
            yield {
                "type": "report",
                "stage": "final_report",
                "message": "最终报告已生成",
                "report": report,
            }
            yield {
                "type": "complete",
                "stage": "complete",
                "message": "任务执行完成",
                "response": report,
                "verdict": verdict.model_dump(),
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
