"""Validate an RCA submission against evidence actually returned during this run."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.agent.pi_harness.models import PiRunResult

METRIC_TOOLS = {"query_cpu_metrics", "query_memory_metrics", "query_disk_metrics", "query_latency_metrics"}
EVIDENCE_TOOLS = {
    "mcp__monitor__list_active_alerts",
    "mcp__monitor__query_all_services_metrics",
    "mcp__cls__search_topic_by_service_name",
    "mcp__cls__search_log",
    "mcp__cls__search_by_trace_id",
    *("mcp__monitor__" + name for name in METRIC_TOOLS),
}
LABELS = {"confirmed": "已确认", "suspected": "疑似", "insufficient_evidence": "证据不足"}


class DiagnosisVerdict(BaseModel):
    level: Literal["confirmed", "suspected", "insufficient_evidence"]
    root_service: str = Field(default="", max_length=128)
    fault_type: str = Field(default="", max_length=128)
    alert_id: str = Field(default="", max_length=128)
    evidence_ids: list[str] = Field(default_factory=list, max_length=12)
    explanation: str = Field(default="", max_length=3000)
    next_check: str = Field(default="", max_length=1000)
    verified_metric: bool = False
    verified_log: bool = False
    has_unverified_refs: bool = False
    unverified_ids: list[str] = Field(default_factory=list)
    data_source_modes: list[str] = Field(default_factory=list)


def evidence_payload(tool: str, payload: Any) -> dict | None:
    if tool not in EVIDENCE_TOOLS or not isinstance(payload, dict):
        return None
    if isinstance(payload.get("result"), dict):
        payload = payload["result"]
    if payload.get("error"):
        return None
    keys = {
        "alerts", "services", "topics", "matches", "topic_id", "service_name", "root_service", "trace_id",
        "logs", "spans", "found", "alert_info", "alert_triggered", "statistics", "data_points",
        "data_source_mode",
    }
    evidence = {key: value for key, value in payload.items() if key in keys}
    for key in ("alerts", "services", "topics", "matches", "logs", "spans", "data_points"):
        if key not in evidence:
            continue
        rows = evidence[key]
        evidence[key] = [
            {field: row[field] for field in (
                "alert_id", "first_triggered_at", "last_triggered_at", "trace_id", "topic_id",
                "service_name", "service", "container_name", "timestamp", "level", "status", "error",
                "anomaly_score", "top_signals",
            ) if field in row}
            for row in rows[:500] if isinstance(row, dict)
        ] if isinstance(rows, list) else []
    return evidence or None


def _time(value: Any) -> float | None:
    if isinstance(value, str) and len(value) >= 16:
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 10**14:
        return value / 1000 if value >= 10**11 else float(value)
    return None


def _in_window(value: Any, window: tuple[float, float]) -> bool:
    at = _time(value)
    return at is not None and window[0] <= at <= window[1]


def _metric_matches(payload: dict, args: Any, window: tuple[float, float], fixture_window: tuple[float, float] | None) -> bool:
    triggered = (
        payload.get("alert_triggered") is True
        or (isinstance(payload.get("alert_info"), dict) and payload["alert_info"].get("triggered") is True)
        or (isinstance(payload.get("statistics"), dict) and payload["statistics"].get("spike_detected") is True)
    )
    if not triggered:
        return False
    if fixture_window:
        return window[0] <= fixture_window[0] <= fixture_window[1] <= window[1]
    start = args.get("start_time", "") if isinstance(args, dict) else ""
    end = args.get("end_time", "") if isinstance(args, dict) else ""
    requested_start, requested_end = _time(start), _time(end)
    if requested_start is not None or requested_end is not None:
        if (requested_start is None or requested_end is None
                or not window[0] <= requested_start <= requested_end <= window[1]):
            return False
    day = start[:10] if isinstance(start, str) and isinstance(end, str) and start[:10] == end[:10] else ""
    for point in payload.get("data_points", []):
        ts = point.get("timestamp")
        if day and isinstance(ts, str) and len(ts) == 5:
            ts = f"{day} {ts}"
        if _in_window(ts, window):
            return True
    return False


def _expected_metric_tools_for_fault(fault_type: str) -> set[str] | None:
    """按声明的故障类型映射必须核验的专属单服务指标工具，防止跨维度或仅凭综合排行误定 confirmed。"""
    ft = (fault_type or "").strip().lower()
    if not ft:
        return None
    if any(tok in ft for tok in ("disk", "diskio", "storage", "inode", "磁盘", "i/o", "io")):
        return {"mcp__monitor__query_disk_metrics"}
    if any(tok in ft for tok in ("cpu", "处理器", "算力")):
        return {"mcp__monitor__query_cpu_metrics"}
    if any(tok in ft for tok in ("mem", "memory", "oom", "heap", "gc", "内存")):
        return {"mcp__monitor__query_memory_metrics"}
    if any(tok in ft for tok in ("delay", "latency", "slow", "loss", "socket", "503", "unavailable", "timeout", "延迟", "慢", "丢包", "连接", "不可用")):
        return {"mcp__monitor__query_latency_metrics"}
    return None


def validate_diagnosis(result: PiRunResult) -> DiagnosisVerdict:
    traces = [item for item in result.tool_traces if not item.is_error and not item.blocked_code]
    evidence_traces = [trace for trace in traces if trace.evidence]
    actual: dict[str, Any] = {}
    for trace in evidence_traces:
        actual[trace.tool_call_id] = trace
        if trace.evidence_id:
            actual[trace.evidence_id] = trace
    submitted = next((t.args for t in reversed(traces) if t.tool_name == "submit_diagnosis"), None)
    try:
        verdict = DiagnosisVerdict.model_validate(submitted)
    except ValidationError:
        return DiagnosisVerdict(
            level="insufficient_evidence",
            evidence_ids=[(t.evidence_id or t.tool_call_id) for t in evidence_traces][-12:],
            next_check="核对本次调查已返回的证据，再提交完整排障结论。",
        )

    requested_ids = list(dict.fromkeys(verdict.evidence_ids))
    refs: list[Any] = []
    seen_call_ids: set[str] = set()
    unverified: list[str] = []
    for ref in requested_ids:
        hit = actual.get(ref)
        if hit is None:
            unverified.append(ref)
            continue
        if hit.tool_call_id not in seen_call_ids:
            seen_call_ids.add(hit.tool_call_id)
            refs.append(hit)
    verdict.evidence_ids = [trace.evidence_id or trace.tool_call_id for trace in refs]
    verdict.unverified_ids = unverified
    verdict.has_unverified_refs = bool(unverified)
    verdict.data_source_modes = sorted(
        {
            str((trace.evidence or {}).get("data_source_mode"))
            for trace in evidence_traces
            if (trace.evidence or {}).get("data_source_mode")
        }
    )

    alert = next((
        item for trace in traces if trace.tool_name == "mcp__monitor__list_active_alerts"
        for item in (trace.evidence or {}).get("alerts", [])
        if verdict.alert_id and item.get("alert_id") == verdict.alert_id
    ), {})
    start, end = _time(alert.get("first_triggered_at")), _time(alert.get("last_triggered_at"))
    service = verdict.root_service.strip().casefold()
    matched_metric_tools: set[str] = set()
    overview_metric = False
    diagnostic_log = False
    if start is not None and end is not None and start <= end and service:
        window = (start, end)
        topics = {
            topic["topic_id"]
            for trace in traces if trace.tool_name == "mcp__cls__search_topic_by_service_name"
            for topic in (trace.evidence or {}).get("topics", []) + (trace.evidence or {}).get("matches", [])
            if isinstance(topic.get("topic_id"), str) and str(topic.get("service_name", "")).casefold() == service
        }
        for trace in refs:
            data = trace.evidence or {}
            if trace.tool_name in {"mcp__monitor__" + name for name in METRIC_TOOLS}:
                if str(data.get("service_name", "")).casefold() == service:
                    if _metric_matches(data, trace.args, window, result.fixture_metric_window):
                        matched_metric_tools.add(trace.tool_name)
            elif trace.tool_name == "mcp__monitor__query_all_services_metrics" and result.fixture_metric_window:
                if window[0] <= result.fixture_metric_window[0] <= result.fixture_metric_window[1] <= window[1]:
                    for row in data.get("services", []):
                        if (
                            str(row.get("service_name", "")).casefold() == service
                            and float(row.get("anomaly_score") or 0.0) >= 2.0
                        ):
                            overview_metric = True
            elif trace.tool_name == "mcp__cls__search_log":
                for row in data.get("logs", []):
                    source = str(row.get("service_name") or row.get("container_name") or "").casefold()
                    if (source == service or (not source and data.get("topic_id") in topics)) and (
                        _in_window(row.get("timestamp"), window)
                        and str(row.get("level", "")).upper() in {"WARN", "WARNING", "ERROR", "CRITICAL", "FATAL"}
                    ):
                        diagnostic_log = True
            elif trace.tool_name == "mcp__cls__search_by_trace_id":
                if (data.get("found") is True and alert.get("trace_id")
                        and data.get("trace_id") == alert["trace_id"]
                        and str(data.get("root_service", "")).casefold() == service
                        and data.get("spans")):
                    diagnostic_log = True

    expected_metric_tools = _expected_metric_tools_for_fault(verdict.fault_type)
    single_metric_ok = bool(matched_metric_tools) and (
        expected_metric_tools is None or bool(matched_metric_tools & expected_metric_tools)
    )
    verdict.verified_metric = single_metric_ok or overview_metric
    verdict.verified_log = diagnostic_log

    if result.status != "completed":
        verdict.level = "insufficient_evidence"
    if verdict.level != "confirmed":
        if not refs:
            verdict.level = "insufficient_evidence"
        if not verdict.next_check:
            verdict.next_check = "继续核实本次告警时间窗内的指标、日志或链路。"
        return verdict

    if (not verdict.has_unverified_refs and start is not None and end is not None and start <= end
            and service and verdict.fault_type.strip() and verdict.explanation.strip()
            and single_metric_ok and diagnostic_log):
        return verdict

    verdict.level = "suspected" if refs and service else "insufficient_evidence"
    verdict.next_check = "核实同一告警时间窗内，指向候选根因服务的对应维度单服务异常指标和日志或 Trace。"
    return verdict


def render_diagnosis(verdict: DiagnosisVerdict) -> str:
    lines = [f"# 排障报告\n\n**结论状态：{LABELS[verdict.level]}**"]
    if "mock_demo" in verdict.data_source_modes:
        lines.append("**数据来源：** 内置演示模拟数据（`mock_demo`，非生产实时数据源；生产部署请设置 `ONCALL_REQUIRE_LIVE_DATA=true` 并接入真实监控/日志端点）")
    if verdict.alert_id:
        lines.append(f"**告警：** {verdict.alert_id}")
    if verdict.root_service or verdict.fault_type:
        label = "根因" if verdict.level == "confirmed" else "候选根因"
        lines.append(f"**{label}：** {verdict.root_service} {verdict.fault_type}".rstrip())
    if verdict.explanation:
        lines.append("**排障分析**\n\n" + verdict.explanation)
    if verdict.evidence_ids:
        lines.append("**证据编号：** " + "、".join(verdict.evidence_ids))
    if verdict.next_check:
        lines.append(f"**后续核验：** {verdict.next_check}")
    return "\n\n".join(lines)
