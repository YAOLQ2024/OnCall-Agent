"""Pi Agent Harness 数据契约与事件模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

AIOpsResponseMode = Literal["status", "answer", "report"]


class PiHarnessConfig(BaseModel):
    """单次 Pi Agent 沙盒排障运行的约束与参数。"""

    provider: str = "openai-compat"
    model: str = "deepseek-flash"
    thinking_level: Literal["off", "low", "medium", "high", "xhigh", "max"] | None = None
    thinking_format: Literal["qwen", "deepseek"] | None = None
    max_steps: int = Field(default=15, ge=1, le=50)
    max_tokens: int = Field(default=150_000, ge=1000, le=500_000)
    max_wall_seconds: float = Field(default=120.0, gt=1, le=600)
    loop_repeat_limit: int = Field(default=2, ge=1, le=10)
    max_consecutive_errors: int = Field(default=3, ge=1, le=10)
    allow_remediation: bool = False
    enable_skills: bool = False
    enable_mcp: bool = False
    use_managed_mcp: bool = False
    skill_paths: list[str] = Field(default_factory=list)
    mcp_config_path: str | None = None
    eval_fixture_dir: str | None = None
    artifact_offload_chars: int = Field(default=4000, ge=0, le=200_000)
    session_id: str | None = None
    session_dir: str | None = None
    system_prompt: str | None = None
    append_system_prompt: str | None = None
    tools: list[str] = Field(
        default_factory=lambda: [
            "read",
            "bash",
            "inspect_service_health",
            "submit_diagnosis",
            "execute_remediation_action",
        ]
    )
    allowed_read_dirs: list[str] = Field(default_factory=list)
    extension_path: str | None = None
    pi_bin_path: str | None = None
    agent_dir: str | None = None


class ToolCallTrace(BaseModel):
    """记录单次工具执行的完整轨迹与拦截标签。"""

    tool_call_id: str
    evidence_id: str | None = None
    tool_name: str
    args: Any = None
    is_error: bool = False
    duration_ms: int | None = None
    blocked_code: str | None = None
    offloaded_artifact: str | None = None
    output_preview: str = ""
    evidence: dict[str, Any] | None = None


class HarnessUsage(BaseModel):
    """本次排障消耗的 Token 与步数统计。"""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    turns: int = 0


class PiStreamEvent(BaseModel):
    """向 FastAPI SSE 或评测器转发的标准化事件。"""

    type: Literal[
        "status",
        "text_delta",
        "thinking",
        "report_preview",
        "turn_start",
        "turn_end",
        "tool_start",
        "tool_end",
        "blocked",
        "mcp_inventory",
        "complete",
        "error",
    ]
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


def should_save_pi_progress(event: dict[str, Any]) -> bool:
    return event.get("type") in {"plan", "step_complete"} or event.get("stage") in {
        "harness_blocked", "assistant_progress", "pi_turn_start", "pi_turn_end",
    }


class PiRunResult(BaseModel):
    """单次 Pi RPC 排障完整结果（供业务网关与评测使用）。"""

    run_id: str
    session_id: str | None = None
    provider: str
    model: str
    settled: bool = False
    aborted: bool = False
    status: Literal["completed", "timeout", "aborted", "failed"] = "failed"
    exit_code: int | None = None
    fixture_metric_window: tuple[float, float] | None = None
    elapsed_ms: int = 0
    final_text: str = ""
    usage: HarnessUsage = Field(default_factory=HarnessUsage)
    tool_traces: list[ToolCallTrace] = Field(default_factory=list)
    blocked_events: list[dict[str, Any]] = Field(default_factory=list)
    offloaded_artifacts: list[str] = Field(default_factory=list)
    skills_loaded: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    raw_event_types: list[str] = Field(default_factory=list)
