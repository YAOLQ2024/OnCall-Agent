"""Recover round numbers for saved tool previews from the same Pi session."""

from collections.abc import Iterator
import json
from pathlib import Path

from app.agent.pi_harness.sandbox import SandboxManager

_HISTORY_BUDGET = 32 * 1024 * 1024


def _progress(event):
    if isinstance(event, dict) and event.get("type") == "aiops_progress":
        data = event.get("data")
        if isinstance(data, dict):
            return data
    return {}


def _tool_id(data):
    blocked = data.get("blocked")
    call_id = blocked.get("tool_call_id") if isinstance(blocked, dict) else data.get("tool_call_id")
    return call_id if isinstance(call_id, str) and call_id else None


def _pi_rounds(path: Path, size: int) -> Iterator[tuple[int, int, list[str]]]:
    remaining = size
    prompt = 0
    turn = 0
    with path.open("rb") as stream:
        while line := stream.readline(remaining):
            remaining -= len(line)
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(entry, dict) or entry.get("type") != "message":
                continue
            message = entry.get("message")
            if not isinstance(message, dict):
                continue
            if message.get("role") == "user":
                prompt += 1
                turn = 0
            elif prompt and message.get("role") == "assistant":
                turn += 1
                content = message.get("content")
                call_ids = [
                    item["id"] for item in content
                    if isinstance(item, dict) and item.get("type") == "toolCall" and isinstance(item.get("id"), str)
                ] if isinstance(content, list) else []
                yield prompt, turn, call_ids


def restore_legacy_pi_turns(traces, sandboxes: SandboxManager, user_id: str, session_id: str):
    """Decorate only saved previews whose call IDs match a single Pi prompt."""
    legacy = {}
    for index, trace in enumerate(traces):
        if not trace:
            continue
        progress = [_progress(event) for event in trace]
        if any(data.get("turn_index") for data in progress):
            continue
        ids = {call_id for data in progress if (call_id := _tool_id(data))}
        if ids:
            legacy[index] = ids
    if not legacy:
        return traces

    try:
        files = sandboxes.session_history_files(user_id, session_id)
    except (OSError, ValueError):
        return traces
    wanted = set().union(*legacy.values())
    matches = {}
    final_rounds = {}
    remaining = _HISTORY_BUDGET
    for path in reversed(files):
        try:
            size = path.stat().st_size
            if size > remaining:
                continue
            remaining -= size
            for prompt, turn, call_ids in _pi_rounds(path, size):
                key = (path, prompt)
                final_rounds[key] = (turn, not call_ids)
                for call_id in wanted.intersection(call_ids):
                    matches[call_id] = None if call_id in matches else (key, turn)
        except OSError:
            continue

    result = list(traces)
    for index, ids in legacy.items():
        points = {call_id: matches.get(call_id) for call_id in ids}
        if any(point is None for point in points.values()):
            continue
        prompts = {point[0] for point in points.values()}
        if len(prompts) != 1:
            continue
        next_turn = None
        grouped = []
        for event in reversed(traces[index]):
            data = _progress(event)
            call_id = _tool_id(data)
            if call_id:
                next_turn = points[call_id][1]
            if next_turn and (call_id or data.get("stage") == "assistant_progress"):
                event = {**event, "data": {**data, "turn_index": next_turn}}
            grouped.append(event)
        grouped.reverse()
        last_tool_turn = max(point[1] for point in points.values())
        final_turn, final_has_no_tools = final_rounds[prompts.pop()]
        if final_has_no_tools and final_turn > last_tool_turn:
            grouped.append({"type": "aiops_progress", "data": {
                "type": "status", "stage": "pi_turn_end", "turn_index": final_turn,
            }})
        result[index] = grouped
    return result
