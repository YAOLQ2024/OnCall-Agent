"""Webhook auth, durable deduplication, Pi dispatch, notifications and event audit."""

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import SecretStr

from app.api import auth, webhooks
from app.config import Settings
from app.services.webhook_service import WebhookService
from app.storage.session_db import SessionDatabaseManager, SessionOwnershipError

SECRET = "local-webhook-test-secret"
BEARER = {"Authorization": f"Bearer {SECRET}"}
ALERT = {
    "alert_id": "cloud-42", "alert_name": "High5xx", "service_name": "payments",
    "severity": "critical", "summary": "503 increased",
}


@pytest_asyncio.fixture
async def webhook_api(tmp_path, monkeypatch):
    db = SessionDatabaseManager(str(tmp_path / "sessions.db"))
    settings = Settings(_env_file=None, webhook_shared_secret=SecretStr(SECRET), webhook_notify_url="")
    calls = []

    async def diagnose(**kwargs):
        calls.append(kwargs)
        yield {"type": "complete", "diagnosis": {"report": "# RCA 即时报告", "verdict": {"level": "confirmed"}}}

    engine = SimpleNamespace(diagnose=diagnose)
    service = WebhookService(db, engine, settings)
    monkeypatch.setattr(auth, "session_db_manager", db)
    monkeypatch.setattr(webhooks, "webhook_service", service)
    app = FastAPI()
    app.include_router(webhooks.router, prefix="/api")
    service.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        try:
            yield SimpleNamespace(db=db, settings=settings, client=client, service=service, engine=engine, calls=calls)
        finally:
            await service.close()


async def drain(api):
    if api.service._tasks:
        await asyncio.wait_for(asyncio.gather(*tuple(api.service._tasks)), timeout=5)


def signed(body: bytes) -> dict[str, str]:
    digest = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Webhook-Signature": f"sha256={digest}", "Content-Type": "application/json"}


@pytest.mark.asyncio
async def test_secret_fail_closed_and_bad_credentials(webhook_api):
    api = webhook_api
    api.settings.webhook_shared_secret = SecretStr("")
    assert (await api.client.post("/api/webhooks/alert", json=ALERT, headers=BEARER)).status_code == 503
    api.settings.webhook_shared_secret = SecretStr(SECRET)
    for bad in ({}, {"Authorization": "Bearer wrong"}, {"X-Webhook-Signature": "sha256=0000"}):
        response = await api.client.post("/api/webhooks/alert", json=ALERT, headers=bad)
        assert response.status_code == 401
    challenge = {"type": "url_verification", "challenge": " check-exact "}
    assert (await api.client.post("/api/webhooks/im", json=challenge)).status_code == 401
    challenge_body = json.dumps(challenge).encode()
    result = await api.client.post("/api/webhooks/im", content=challenge_body, headers=signed(challenge_body))
    assert result.status_code == 200 and result.json() == {"challenge": challenge["challenge"]}
    assert api.db.list_webhook_events() == []


@pytest.mark.asyncio
async def test_raw_signature_and_bearer_create_cloud_events(webhook_api):
    api = webhook_api
    body = b" \n" + json.dumps(ALERT).encode() + b"\n"
    assert (await api.client.post("/api/webhooks/alert", content=body.strip(), headers=signed(body))).status_code == 401
    reply = await api.client.post("/api/webhooks/alert", content=body, headers=signed(body))
    assert reply.status_code == 202
    accepted = reply.json()["accepted"][0]
    second = await api.client.post("/api/webhooks/alert", json={**ALERT, "alert_id": "other"}, headers=BEARER)
    assert second.status_code == 202 and len(second.json()["accepted"]) == 1
    await drain(api)
    rows = api.db.list_webhook_events()
    assert len(rows) == 2 and {row["status"] for row in rows} == {"completed"}
    assert {row["notify_status"] for row in rows} == {"skipped_unconfigured"}
    with api.db._get_connection() as conn:
        stored = conn.execute("SELECT notify_payload_json FROM webhook_events WHERE event_id = ?", (accepted["event_id"],)).fetchone()
    assert json.loads(stored[0])["msg_type"] == "interactive"
    assert api.calls[0]["user_id"] == api.settings.webhook_bot_user_id
    messages = api.db.get_messages(accepted["session_id"], api.settings.webhook_bot_user_id)
    assert [msg.role for msg in messages] == ["user", "assistant"]
    assert messages[-1].content == "# RCA 即时报告"
    assert api.db.authenticate_user(api.settings.webhook_bot_user_id, "123456") is None
    assert api.settings.webhook_bot_user_id not in {account.user_id for account in api.db.list_users()}
    with pytest.raises(SessionOwnershipError):
        api.db.create_or_touch_session("im_reserved", user_id="sre_alice")


@pytest.mark.asyncio
async def test_alertmanager_parallel_delivery_deduplicates_and_ignores_resolved(webhook_api):
    api = webhook_api
    firing = {"status": "firing", "fingerprint": "abc123", "labels": {
        "alertname": "Errors", "service": "api-gateway", "severity": "page",
    }, "annotations": {"summary": "high 503"}, "startsAt": "2026-11-28T00:05:00Z"}
    resolved = {**firing, "status": "resolved", "fingerprint": "stale"}
    empty = await api.client.post("/api/webhooks/alert", json={"alerts": [resolved]}, headers=BEARER)
    assert empty.status_code == 200 and empty.json()["ignored_resolved"] == [{"fingerprint": "stale"}]

    both = await asyncio.gather(*[
        api.client.post("/api/webhooks/alert", json={"version": "4", "alerts": [resolved, firing, firing]}, headers=BEARER)
        for _ in range(2)
    ])
    assert {response.status_code for response in both} == {202}
    accepted = [x for response in both for x in response.json()["accepted"]]
    duplicates = [x for response in both for x in response.json()["deduplicated"]]
    assert len(accepted) == 1 and duplicates == accepted * 3
    await drain(api)
    assert len(api.calls) == 1 and "api-gateway" in api.calls[0]["symptoms"]
    assert "2026-11-28T00:05:00Z" in api.calls[0]["symptoms"]
    assert len(api.db.list_webhook_events()) == 1
    with api.db._get_connection() as conn:
        conn.execute("UPDATE webhook_events SET created_at = '2000-01-01T00:00:00+00:00'")
    expired = await api.client.post("/api/webhooks/alert", json={"alerts": [firing]}, headers=BEARER)
    assert len(expired.json()["accepted"]) == 1
    await drain(api)
    assert len(api.calls) == 2


@pytest.mark.asyncio
async def test_im_idempotency_and_same_chat_serialization(webhook_api):
    api = webhook_api
    running = asyncio.Event()
    release = asyncio.Event()
    messages = []

    async def diagnose(**kwargs):
        messages.append(kwargs)
        if len(messages) == 1:
            running.set()
            await release.wait()
        yield {"type": "complete", "diagnosis": {"report": "继续核对指标", "verdict": {"level": "suspected"}}}

    api.engine.diagnose = diagnose
    payload = {"event_id": "msg-1", "chat_id": "ops-team", "sender_id": "human", "text": "@OnCallBot 排查 payment-core 503"}
    first = await api.client.post("/api/webhooks/im", json=payload, headers=BEARER)
    assert first.status_code == 202
    await asyncio.wait_for(running.wait(), timeout=3)
    dup = await api.client.post("/api/webhooks/im", json=payload, headers=BEARER)
    next_turn = await api.client.post("/api/webhooks/im", json={**payload, "event_id": "msg-2", "text": "@_user_1 继续"}, headers=BEARER)
    assert dup.json()["deduplicated"] == first.json()["accepted"]
    assert next_turn.json()["accepted"] == [{"event_id": "msg-2", "session_id": "im_ops-team"}]
    assert len(messages) == 1
    release.set()
    await drain(api)
    assert [msg["symptoms"] for msg in messages] == ["排查 payment-core 503", "继续"]
    assert {msg["session_id"] for msg in messages} == {"im_ops-team"}
    assert {row["verdict_level"] for row in api.db.list_webhook_events()} == {"suspected"}
    assert len(api.db.get_messages("im_ops-team", api.settings.webhook_bot_user_id)) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "verdict", "label", "failed"), [
    ("feishu", "confirmed", "已确认", False),
    ("wecom", "suspected", "疑似", False),
    ("dingtalk", "insufficient_evidence", "证据不足", True),
    ("generic", "confirmed", "已确认", False),
])
async def test_notification_platform_payload_and_terminal_state(webhook_api, monkeypatch, platform, verdict, label, failed):
    api = webhook_api
    api.settings.webhook_notify_platform = platform
    api.settings.webhook_notify_url = "https://mock.invalid/webhook"
    posted = []

    async def fake_pi(**kwargs):
        if failed:
            raise RuntimeError("private provider detail")
        yield {"type": "complete", "diagnosis": {"report": "First line\nDetails", "verdict": {"level": verdict}}}

    async def post(request):
        posted.append(json.loads(request.content))
        payload = {"code": 0} if platform == "feishu" else {"errcode": 0}
        return httpx.Response(200, json=payload)

    api.engine.diagnose = fake_pi
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(post), **kw))
    response = await api.client.post("/api/webhooks/alert", json=ALERT, headers=BEARER)
    assert response.status_code == 202
    await drain(api)
    with api.db._get_connection() as conn:
        row = dict(conn.execute("SELECT * FROM webhook_events").fetchone())
    payload = json.loads(row["notify_payload_json"])
    assert posted == [payload]
    expected_type = {"feishu": "interactive", "wecom": "markdown", "dingtalk": "markdown"}
    if platform != "generic":
        assert payload.get("msg_type", payload.get("msgtype")) == expected_type[platform]
    else:
        assert payload["verdict_level"] == verdict
    assert row["session_id"] in json.dumps(payload, ensure_ascii=False)
    assert label in json.dumps(payload, ensure_ascii=False)
    assert row["notify_status"] == "sent"
    assert row["status"] == ("failed" if failed else "completed")
    assert row["verdict_level"] == verdict
    assert "private provider detail" not in json.dumps(row)
    assert [m.role for m in api.db.get_messages(row["session_id"], api.settings.webhook_bot_user_id)] == (
        ["user"] if failed else ["user", "assistant"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_notification_rejection_preserves_completed_report(webhook_api, monkeypatch, timeout):
    api = webhook_api
    api.settings.webhook_notify_platform = "wecom"
    api.settings.webhook_notify_url = "https://mock.invalid/webhook"
    real_client = httpx.AsyncClient
    def reject(request):
        if timeout:
            raise httpx.ReadTimeout("group endpoint unavailable", request=request)
        return httpx.Response(200, json={"errcode": 40013})
    rejected = httpx.MockTransport(reject)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=rejected, **kw))
    assert (await api.client.post("/api/webhooks/alert", json=ALERT, headers=BEARER)).status_code == 202
    await drain(api)
    row = api.db.list_webhook_events()[0]
    assert row["status"] == "completed" and row["notify_status"] == "failed"


@pytest.mark.asyncio
async def test_pi_error_preserves_partial_report_in_audit(webhook_api):
    api = webhook_api

    async def partial(**kwargs):
        yield {"type": "error", "run_status": "timeout", "diagnosis": {"report": "已核实一项指标，继续排查。"}}

    api.engine.diagnose = partial
    assert (await api.client.post("/api/webhooks/alert", json=ALERT, headers=BEARER)).status_code == 202
    await drain(api)
    row = api.db.list_webhook_events()[0]
    assert (row["status"], row["verdict_level"], row["report_preview"]) == (
        "failed", "insufficient_evidence", "已核实一项指标，继续排查。",
    )


@pytest.mark.asyncio
async def test_audit_requires_login_and_returns_only_newest_50(webhook_api):
    api = webhook_api
    assert (await api.client.get("/api/webhooks/events", headers=BEARER)).status_code == 401
    records = [
        {"event_id": str(i), "source": "cloud", "fingerprint": str(i), "session_id": f"webhook_{i}",
         "alert_name": "test", "service_name": "test", "severity": "warning"}
        for i in range(52)
    ]
    api.db.enqueue_webhook_events(records, 300)
    token = auth.create_access_token("sre_alice", "sre")
    audit = await api.client.get("/api/webhooks/events", headers={"Authorization": f"Bearer {token}"})
    assert audit.status_code == 200 and audit.headers["cache-control"] == "no-store"
    events = audit.json()["data"]["events"]
    assert len(events) == 50 and events[0]["event_id"] == "51" and events[-1]["event_id"] == "2"
    assert {"source", "fingerprint", "status", "verdict_level", "session_id", "notify_status", "report_preview"} <= events[0].keys()


@pytest.mark.asyncio
async def test_shutdown_interrupts_running_and_queued_tasks(webhook_api):
    api = webhook_api
    running = asyncio.Event()
    stopped = asyncio.Event()

    async def diagnose(**kwargs):
        try:
            running.set()
            await asyncio.Event().wait()
            yield {}
        finally:
            stopped.set()

    api.engine.diagnose = diagnose
    payload = {"event_id": "first", "chat_id": "shutdown", "sender_id": "human", "text": "check"}
    assert (await api.client.post("/api/webhooks/im", json=payload, headers=BEARER)).status_code == 202
    await asyncio.wait_for(running.wait(), timeout=3)
    assert (await api.client.post("/api/webhooks/im", json={**payload, "event_id": "second"}, headers=BEARER)).status_code == 202
    await asyncio.wait_for(api.service.close(), timeout=3)
    assert stopped.is_set() and not api.service._tasks
    assert {(row["status"], row["notify_status"]) for row in api.db.list_webhook_events()} == {("failed", "interrupted")}
    assert (await api.client.post("/api/webhooks/alert", json=ALERT, headers=BEARER)).status_code == 503
