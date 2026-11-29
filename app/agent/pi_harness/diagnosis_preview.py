"""Public report previews assembled from Pi's streamed submit_diagnosis arguments."""

from typing import Any

import pydantic_core

from app.utils.trace_preview import trace_preview

_MAX_ARGUMENT_CHARS = 64 * 1024
_PREVIEW_FIELDS = ("summary", "explanation")
_PARSE_PARTIAL = getattr(pydantic_core, "from_json", None)


class DiagnosisPreview:
    def __init__(self) -> None:
        self._index: int | None = None
        self._arguments = ""
        self._text = ""
        self._invalidated = False

    @property
    def visible(self) -> bool:
        return bool(self._text)

    def invalidate(self) -> bool:
        """Suppress this turn's preview when it contains other work or a failed submission."""
        self._invalidated = True
        was_visible = self.visible
        self._text = ""
        return was_visible

    def consume(self, event: dict[str, Any]) -> str | None:
        if self._invalidated:
            return None

        kind = event.get("type")
        index = event.get("contentIndex")
        if kind == "toolcall_start":
            if event.get("toolName") != "submit_diagnosis" or self._index is not None:
                return "" if self.invalidate() else None
            if isinstance(index, int):
                self._index = index
            return None

        if self._index is None or index != self._index:
            return None

        if kind == "toolcall_delta":
            delta = event.get("delta")
            if not isinstance(delta, str) or len(self._arguments) + len(delta) > _MAX_ARGUMENT_CHARS:
                return "" if self.invalidate() else None
            if _PARSE_PARTIAL is None:
                return None
            self._arguments += delta
            try:
                # Older pydantic-core versions fall back to the exact toolcall_end arguments.
                args = _PARSE_PARTIAL(self._arguments, allow_partial="trailing-strings")
            except (TypeError, ValueError):
                return None
        elif kind == "toolcall_end":
            tool_call = event.get("toolCall")
            if not isinstance(tool_call, dict) or tool_call.get("name") != "submit_diagnosis":
                return None
            args = tool_call.get("arguments")
        else:
            return None

        if not isinstance(args, dict):
            return None
        text = trace_preview("\n\n".join(
            value for field in _PREVIEW_FIELDS if isinstance(value := args.get(field), str) and value.strip()
        ), 4000)
        if text == self._text:
            return None
        self._text = text
        return text
