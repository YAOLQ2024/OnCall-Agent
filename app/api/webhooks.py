"""Inbound alert and IM Webhooks with raw-body authentication."""

import hashlib
import hmac
import json
import re
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.auth import CurrentUser
from app.services.webhook_service import WebhookEvent, WebhookUnavailable, event_fingerprint, webhook_service

router = APIRouter(prefix="/webhooks", tags=["Webhook 自动排障"])
_MAX_BODY = 256 * 1024
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
MessageText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
ChatId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:+@=-]{1,128}$")]
_MENTIONS = re.compile(r"^(?:(?:@[\w.-]+(?:\s+|[:：]\s*|$)|<at\b[^>]*>[^<]*</at>\s*)\s*)+", re.I)


class AlertmanagerAlert(BaseModel):
    status: Literal["firing", "resolved"]
    fingerprint: ShortText | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str = ""


class AlertmanagerBatch(BaseModel):
    alerts: list[AlertmanagerAlert] = Field(max_length=128)


class CloudAlert(BaseModel):
    status: Literal["firing", "resolved"] = "firing"
    alert_id: ShortText
    alert_name: ShortText
    service_name: ShortText = "unknown"
    severity: ShortText = "unknown"
    summary: str = Field(default="", max_length=4000)
    fingerprint: ShortText | None = None


class IMEvent(BaseModel):
    event_id: ShortText
    chat_id: ChatId
    sender_id: ShortText
    text: MessageText


class URLVerification(BaseModel):
    type: Literal["url_verification"]
    challenge: str = Field(min_length=1, max_length=4096)


async def _authenticated_json(request: Request) -> dict:
    secret = webhook_service.settings.webhook_shared_secret.get_secret_value().encode()
    if not secret:
        raise HTTPException(503, detail="Webhook 尚未配置共享密钥")

    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > _MAX_BODY:
            raise HTTPException(413, detail="Webhook 请求体过大")
        chunks.extend(chunk)
    raw = bytes(chunks)
    signature = request.headers.get("x-webhook-signature", "")
    expected = b"sha256=" + hmac.new(secret, raw, hashlib.sha256).hexdigest().encode("ascii")
    bearer = request.headers.get("authorization", "").split(maxsplit=1)
    valid_signature = hmac.compare_digest(signature.encode(), expected)
    valid_bearer = len(bearer) == 2 and bearer[0].lower() == "bearer" and hmac.compare_digest(bearer[1].encode(), secret)
    if not (valid_signature or valid_bearer):
        raise HTTPException(401, detail="Webhook 鉴权失败", headers={"WWW-Authenticate": "Bearer"})
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, detail="Webhook 请求体需要有效的 JSON") from None
    if not isinstance(data, dict):
        raise HTTPException(422, detail="Webhook 请求体必须是 JSON 对象")
    return data


def _alert_event(
    source: str, fingerprint: str, name: str, service: str, severity: str, summary: str, starts_at: str = "",
) -> WebhookEvent:
    event_id = uuid4().hex
    symptoms = f"Webhook 告警：{name}。受影响服务：{service}。级别：{severity}。"
    if starts_at:
        symptoms += f"首次触发时间：{starts_at[:128]}。"
    if summary:
        symptoms += f"\n上报摘要（待取证核实）：{summary[:4000]}"
    return WebhookEvent(event_id, source, fingerprint, f"webhook_{event_id}", name, service, severity, symptoms)


def _parse_alerts(payload: dict) -> tuple[list[WebhookEvent], list[dict[str, str]]]:
    if "alerts" not in payload:
        alert = CloudAlert.model_validate(payload)
        fingerprint = alert.fingerprint or alert.alert_id
        if alert.status == "resolved":
            return [], [{"fingerprint": fingerprint}]
        return [_alert_event("cloud", fingerprint, alert.alert_name, alert.service_name, alert.severity, alert.summary)], []

    events, ignored = [], []
    for alert in AlertmanagerBatch.model_validate(payload).alerts:
        fingerprint = alert.fingerprint or event_fingerprint(alert.labels)
        if alert.status == "resolved":
            ignored.append({"fingerprint": fingerprint})
            continue
        labels = alert.labels
        service = next((labels[key] for key in ("service_name", "service", "app", "job", "instance") if labels.get(key)), "unknown")
        summary = alert.annotations.get("summary") or alert.annotations.get("description", "")
        events.append(_alert_event(
            "alertmanager", fingerprint, labels.get("alertname", "告警")[:256], service[:256],
            labels.get("severity", "unknown")[:256], summary, alert.startsAt,
        ))
    return events, ignored


async def _dispatch(events: list[WebhookEvent]) -> dict:
    try:
        return await webhook_service.submit(events)
    except WebhookUnavailable:
        raise HTTPException(503, detail="Webhook 排障队列暂不可用") from None


@router.post("/alert", status_code=202)
async def receive_alert(request: Request):
    payload = await _authenticated_json(request)
    try:
        events, ignored = _parse_alerts(payload)
    except ValidationError:
        raise HTTPException(422, detail="Alertmanager 或通用告警字段无效") from None
    if not events:
        return JSONResponse({"accepted": [], "deduplicated": [], "ignored_resolved": ignored}, status_code=200)
    return {**await _dispatch(events), "ignored_resolved": ignored}


@router.post("/im", status_code=202)
async def receive_im(request: Request):
    payload = await _authenticated_json(request)
    try:
        if payload.get("type") == "url_verification":
            verification = URLVerification.model_validate(payload)
            return JSONResponse({"challenge": verification.challenge})
        incoming = IMEvent.model_validate(payload)
    except ValidationError:
        raise HTTPException(422, detail="群消息回调字段无效") from None
    text = _MENTIONS.sub("", incoming.text).strip()
    if not text:
        raise HTTPException(422, detail="群消息缺少排障内容")
    return await _dispatch([WebhookEvent(
        incoming.event_id, "im", event_fingerprint(incoming.event_id), f"im_{incoming.chat_id}",
        "值班群排障请求", "未指定", "unknown", text,
    )])


@router.get("/events")
async def list_events(uid: CurrentUser, response: Response):
    response.headers["Cache-Control"] = "no-store"
    events = await run_in_threadpool(webhook_service.database.list_webhook_events)
    return {"code": 200, "message": "success", "data": {"events": events}}
