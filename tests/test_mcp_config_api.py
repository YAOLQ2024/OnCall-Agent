"""MCP administration and Pi runtime configuration."""

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api import auth, tools
from app.config import Settings, config
from app.storage.session_db import SessionDatabaseManager

APPROVED = "https://monitor.example.invalid/mcp"


@pytest.fixture
def mcp_api(tmp_path, monkeypatch):
    sessions = SessionDatabaseManager(str(tmp_path / "test_sessions.db"))
    monkeypatch.setattr(auth, "session_db_manager", sessions)
    path = tmp_path / "mcp_servers.json"
    monkeypatch.setattr(Settings, "mcp_servers_file", property(lambda _: path))
    monkeypatch.setattr(config, "mcp_approved_remote_urls", [APPROVED])
    monkeypatch.setattr(tools.mcp_registry, "reload_config", AsyncMock())
    monkeypatch.setattr(tools.aiops_service, "_pi_mcp_inventory", None)
    app = FastAPI()
    app.include_router(tools.router, prefix="/api", dependencies=[Depends(auth.resolve_user_id)])
    return TestClient(app), path


def auth_headers(user="admin", role="admin"):
    return {"Authorization": f"Bearer {auth.create_access_token(user, role)}"}


def test_non_admin_can_see_status_but_cannot_read_or_manage_config(mcp_api):
    client, path = mcp_api
    headers = auth_headers("sre_alice", "admin")
    assert client.get("/api/tools/status", headers=headers).status_code == 200
    assert client.get("/api/tools/config", headers=headers).status_code == 403
    assert client.post("/api/tools/config", headers=headers, json={"config": {}}).status_code == 403
    assert client.post("/api/tools/refresh", headers=headers).status_code == 403
    assert not path.exists()


def test_web_connector_requires_approved_remote_and_preserves_local_configuration(mcp_api):
    client, path = mcp_api
    provisioned = {"local": {"transport": "stdio", "command": "trusted-server"}}
    path.write_text(json.dumps({"mcpServers": provisioned}), encoding="utf-8")
    headers = auth_headers()
    for entry in ({"transport": "stdio"}, {"url": "https://unapproved.example.invalid/mcp"}):
        assert client.post("/api/tools/servers", headers=headers, json={"name": "remote", "server": entry}).status_code == 400
    assert client.post("/api/tools/config", headers=headers, json={"config": {}}).status_code == 400
    assert client.delete("/api/tools/servers/local", headers=headers).status_code == 400
    response = client.post("/api/tools/servers", headers=headers, json={"name": "remote", "server": {"url": APPROVED}})
    assert response.status_code == 200
    remote = next(s for s in response.json()["data"]["pi"]["servers"] if s["name"] == "remote")
    assert remote["status"] == "pending"
    assert config.pi_remote_mcp_servers()["remote"]["url"] == APPROVED

    tools.aiops_service._pi_mcp_inventory = (config.pi_remote_mcp_servers(), ["mcp__remote__query"])
    response = client.get("/api/tools/status", headers=headers)
    remote = next(s for s in response.json()["data"]["pi"]["servers"] if s["name"] == "remote")
    assert remote["status"] == "available"
    assert remote["tools"] == ["mcp__remote__query"]
    assert client.delete("/api/tools/servers/remote", headers=headers).status_code == 200
    assert config.read_custom_mcp_config() == {"mcpServers": provisioned}
