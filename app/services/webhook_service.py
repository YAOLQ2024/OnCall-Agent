"""Run authenticated Webhook events through the same Pi diagnostics as interactive requests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import aclosing
from dataclasses import asdict, dataclass
from html import escape
from typing import Any
from weakref import WeakValueDictionary

import httpx
from loguru import logger

from app.config import Settings, config
from app.services.aiops_service import AIOpsService, aiops_service
from app.storage.session_db import SessionDatabaseManager, session_db_manager

_VERDICTS = {
    "confirmed": ("已确认", "green"),
    "suspected": ("疑似", "orange"),
    "insufficient_evidence": ("证据不足", "grey"),
}
_DIAGNOSIS_FAILED = "Pi 排障未成功完成"
_EMPTY_FAILED_REPORT = "排障中断，暂无完整报告。"


@dataclass(frozen=True)
class WebhookEvent:
    event_id: str
    source: str
    fingerprint: str
    session_id: str
    alert_name: str
    service_name: str
    severity: str
    symptoms: str


class WebhookUnavailable(RuntimeError):
    pass


def event_fingerprint(*values: Any) -> str:
    encoded = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def render_notification(
    platform: str, event: WebhookEvent, verdict_level: str, preview: str, *, failed: bool = False,
) -> dict:
    label, color = _VERDICTS[verdict_level]
    title = f"排障{'中断' if failed else '完成'} · {label}"
    fields = (
        ("告警", event.alert_name), ("受影响服务", event.service_name),
        ("级别", event.severity),
    )
    if platform == "generic":
        return {
            "title": title, "verdict_level": verdict_level, "verdict_label": label,
            "status": "failed" if failed else "completed", "alert_name": event.alert_name,
            "service_name": event.service_name, "severity": event.severity,
            "session_id": event.session_id, "report_preview": preview,
        }

    def safe_markdown(value: str) -> str:
        # Keep alert text and report previews as content inside provider Markdown cards.
        return re.sub(r"([\\\[\]\x60*_~#])", r"\\\1", escape(value)).replace("\n", " ")

    lines = [f"**{name}** {safe_markdown(value)}" for name, value in fields]
    session_code = escape(event.session_id).replace(chr(96), "ˋ")
    lines.extend([f"**关联会话** `{session_code}`", f"**报告摘要** {safe_markdown(preview)}"])
    body = "\n\n".join(lines)
    if platform == "feishu":
        return {
            "msg_type": "interactive",
            "card": {
                "schema": "2.0",
                "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
                "body": {"elements": [{"tag": "markdown", "content": body}]},
            },
        }
    markdown = {"content": f"### {title}\n\n{body}"}
    if platform == "dingtalk":
        markdown = {"title": title, "text": markdown["content"]}
    return {"msgtype": "markdown", "markdown": markdown}


class WebhookService:
    def __init__(self, database: SessionDatabaseManager, aiops: AIOpsService, settings: Settings):
        self.database = database
        self.aiops = aiops
        self.settings = settings
        self._accepting = False
        self._lifecycle_lock = asyncio.Lock()
        self._tasks: dict[asyncio.Task, tuple[str, str]] = {}
        self._session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def start(self) -> None:
        self._accepting = True

    async def close(self) -> None:
        async with self._lifecycle_lock:
            self._accepting = False
            tasks = dict(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.to_thread(self.database.interrupt_webhook_events, list(tasks.values()))

    def _task_finished(self, task: asyncio.Task) -> None:
        self._tasks.pop(task, None)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Webhook 后台任务异常: {}", type(error).__name__)

    async def submit(self, events: list[WebhookEvent]) -> dict[str, list[dict[str, str]]]:
        async with self._lifecycle_lock:
            if not self._accepting:
                raise WebhookUnavailable()
            claim = asyncio.create_task(asyncio.to_thread(
                self.database.enqueue_webhook_events, [asdict(event) for event in events],
                self.settings.webhook_dedup_window_seconds,
            ))
            try:
                accepted, deduplicated = await asyncio.shield(claim)
            except asyncio.CancelledError:
                accepted, _ = await claim
                self._schedule(accepted)
                raise
            return {"accepted": self._schedule(accepted), "deduplicated": deduplicated}

    def _schedule(self, accepted: list[dict[str, str]]) -> list[dict[str, str]]:
        responses = []
        for row in accepted:
            event = WebhookEvent(**row)
            task = asyncio.create_task(self._run(event), name=f"webhook-{event.source}")
            self._tasks[task] = (event.source, event.event_id)
            task.add_done_callback(self._task_finished)
            responses.append({"event_id": event.event_id, "session_id": event.session_id})
        return responses

    async def _run(self, event: WebhookEvent) -> None:
        lock = self._session_locks.setdefault(event.session_id, asyncio.Lock())
        async with lock:
            if not await asyncio.to_thread(self.database.start_webhook_event, event.source, event.event_id):
                return
            uid = self.settings.webhook_bot_user_id
            try:
                report, verdict, trace, error_message = await self._diagnose(event, uid)
                await self._finish(event, verdict, report, uid=uid, trace=trace, error_message=error_message)
            except Exception as error:
                logger.warning("Webhook 排障失败 ({}): {}", event.source, type(error).__name__)
                await self._finish(event, "insufficient_evidence", _EMPTY_FAILED_REPORT,
                                   error_message=_DIAGNOSIS_FAILED)

    async def _diagnose(self, event: WebhookEvent, uid: str) -> tuple[str, str, list[dict], str | None]:
        await asyncio.to_thread(self.database.ensure_webhook_bot, uid)
        await asyncio.to_thread(self.database.record_message, event.session_id, "user", event.symptoms, uid)
        trace = []
        async with aclosing(self.aiops.diagnose(
            session_id=event.session_id, user_id=uid, symptoms=event.symptoms,
        )) as stream:
            async for progress in stream:
                if progress.get("type") == "error":
                    partial = (progress.get("diagnosis") or {}).get("report")
                    report = partial.strip() if isinstance(partial, str) else ""
                    return report or _EMPTY_FAILED_REPORT, "insufficient_evidence", trace, _DIAGNOSIS_FAILED
                if progress.get("type") == "complete":
                    diagnosis = progress.get("diagnosis") or {}
                    verdict = diagnosis.get("verdict") or {}
                    level = verdict.get("level") if isinstance(verdict, dict) else None
                    report = str(diagnosis.get("report") or "").strip()
                    if report:
                        verified_level = level if isinstance(level, str) and level in _VERDICTS else "insufficient_evidence"
                        return report, verified_level, trace, None
                    break
                if progress.get("type") in {"step_complete", "plan"} or progress.get("stage") in {"harness_blocked", "assistant_progress"}:
                    trace.append({"type": "aiops_progress", "data": progress})
        raise RuntimeError("Diagnosis ended without a completed report")

    async def _finish(
        self, event: WebhookEvent, verdict: str, report: str, *, uid: str = "",
        trace: list[dict] | None = None, error_message: str | None = None,
    ) -> None:
        platform = self.settings.webhook_notify_platform
        notify_url = self.settings.webhook_notify_url.strip()
        preview = report[:600].strip()
        if len(report) > 600:
            preview += "…"
        payload = render_notification(platform, event, verdict, preview, failed=error_message is not None)
        saved = await asyncio.to_thread(
            self.database.finish_webhook_event, event.source, event.event_id,
            status="failed" if error_message else "completed", verdict_level=verdict,
            report_preview=preview, payload=payload,
            notify_status="pending" if notify_url else "skipped_unconfigured", error_message=error_message,
            report=report, session_id=event.session_id, user_id=uid, execution_trace=trace,
        )
        if saved and notify_url:
            status = await self._notify(notify_url, platform, payload)
            await asyncio.to_thread(self.database.set_webhook_notification, event.source, event.event_id, status)

    @staticmethod
    async def _notify(url: str, platform: str, payload: dict) -> str:
        try:
            async with asyncio.timeout(8), httpx.AsyncClient(timeout=6) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                if platform != "generic":
                    data = response.json()
                    if not isinstance(data, dict):
                        return "failed"
                    code = data.get("code", data.get("StatusCode")) if platform == "feishu" else data.get("errcode")
                    if code not in (0, "0"):
                        return "failed"
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError) as error:
            logger.warning("Webhook 群通知发送失败: {}", type(error).__name__)
            return "failed"
        return "sent"


webhook_service = WebhookService(session_db_manager, aiops_service, config)
