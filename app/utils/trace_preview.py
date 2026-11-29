"""Bounded, credential-redacted text for per-message tool details."""

import json
import re
from urllib.parse import quote

from app.config import config
from app.utils.redaction import redact_text

_KEY_TOKEN = re.compile(r"\b(?:sk-|ghp_|gho_|xox[baprs]-)[A-Za-z0-9_-]{10,}\b")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def trace_preview(value, limit: int = 2400) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2, default=str)
    for secret in (
        config.llm_api_key, config.deepseek_api_key, config.qwen_api_key, config.tavily_api_key,
        config.langsmith_api_key.get_secret_value(), config.oncall_jwt_secret.get_secret_value(),
        config.webhook_shared_secret.get_secret_value(),
    ):
        if secret:
            text = text.replace(secret, "[redacted]").replace(quote(secret, safe=""), "[redacted]")
    text = redact_text(_KEY_TOKEN.sub("[redacted]", text))
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).strip()
    return text if len(text) <= limit else text[:limit] + "\n…（预览已截断）"



def redact_history_trace(trace: list[dict] | None) -> list[dict] | None:
    if trace is None:
        return None
    safe_events = []
    for event in trace:
        if not isinstance(event, dict):
            continue
        data = event.get("data")
        if event.get("type") not in {"tool_call", "aiops_progress"} or not isinstance(data, dict):
            safe_events.append(event)
            continue
        data = dict(data)
        for key in ("args_preview", "result_preview", "command_preview", "query", "details", "message"):
            if isinstance(data.get(key), str):
                data[key] = trace_preview(data[key], 2450)
        blocked = data.get("blocked")
        if isinstance(blocked, dict) and isinstance(blocked.get("reason"), str):
            data["blocked"] = {**blocked, "reason": trace_preview(blocked["reason"], 420)}
        safe_events.append({**event, "data": data})
    return safe_events
