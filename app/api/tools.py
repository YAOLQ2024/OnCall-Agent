"""Administrator-managed MCP configuration and runtime status."""

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.agent.mcp_client import mcp_registry
from app.api.auth import require_admin
from app.config import config
from app.services.aiops_service import aiops_service

router = APIRouter()
_config_lock = asyncio.Lock()
_admin = [Depends(require_admin)]


class MCPConfigUpdateRequest(BaseModel):
    content: str | None = None
    config: dict[str, Any] | None = None


class MCPServerUpdateRequest(BaseModel):
    name: str
    server: dict[str, Any]


def _tool_status() -> dict:
    return {**mcp_registry.status(), "pi": aiops_service.pi_mcp_status()}


@router.get("/tools/status")
async def tools_status():
    return {"code": 200, "message": "success", "data": _tool_status()}


@router.post("/tools/refresh", dependencies=_admin)
async def refresh_tools():
    await mcp_registry.start()
    mcp_registry.request_refresh()
    return JSONResponse(status_code=202, content={
        "code": 202, "message": "工具注册表探测已提交，Pi 工具状态会在下次排障时刷新",
    })


@router.get("/tools/config", dependencies=_admin)
async def get_mcp_config():
    parsed = config.read_custom_mcp_config()
    return {
        "code": 200,
        "message": "success",
        "data": {
            "raw": json.dumps(parsed, ensure_ascii=False, indent=2),
            "parsed": parsed,
            "file_path": str(config.mcp_servers_file),
            "status": _tool_status(),
        },
    }


async def _save_entries(current: dict, proposed: dict):
    """Preserve provisioned connectors and validate every change made through the web."""
    for name, entry in current.items():
        if name in proposed and entry == proposed[name]:
            continue
        try:
            config.approved_remote_mcp_entry(name, entry)
        except ValueError:
            raise HTTPException(400, detail=f"服务 {name} 由服务端维护") from None

    normalized = {}
    seen = set()
    for name, entry in proposed.items():
        key = name.replace("-", "_").lower()
        if key in seen:
            raise HTTPException(400, detail="MCP 服务名称重复")
        seen.add(key)
        if name in current and entry == current[name]:
            normalized[name] = entry
            continue
        try:
            normalized[name] = config.approved_remote_mcp_entry(name, entry)
        except ValueError as error:
            raise HTTPException(400, detail=str(error)) from None

    try:
        config.write_custom_mcp_config({"mcpServers": normalized})
    except OSError:
        raise HTTPException(500, detail="保存 MCP 配置文件失败") from None
    await mcp_registry.reload_config()
    return {"code": 200, "message": "MCP 配置已保存，Pi 会在下次排障时加载", "data": _tool_status()}


@router.post("/tools/config", dependencies=_admin)
async def save_mcp_config(req: MCPConfigUpdateRequest):
    try:
        proposed = json.loads(req.content) if req.content is not None else req.config
        if not isinstance(proposed, dict):
            raise ValueError("配置根节点必须是对象")
        entries = config.custom_mcp_entries(proposed)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None

    async with _config_lock:
        current = config.custom_mcp_entries(config.read_custom_mcp_config())
        return await _save_entries(current, entries)


@router.post("/tools/servers", dependencies=_admin)
async def add_or_update_server(req: MCPServerUpdateRequest):
    async with _config_lock:
        current = config.custom_mcp_entries(config.read_custom_mcp_config())
        return await _save_entries(current, {**current, req.name: req.server})


@router.delete("/tools/servers/{server_name}", dependencies=_admin)
async def delete_server(server_name: str):
    async with _config_lock:
        current = config.custom_mcp_entries(config.read_custom_mcp_config())
        if server_name not in current:
            raise HTTPException(404, detail="未在自定义配置中找到服务")
        return await _save_entries(current, {name: entry for name, entry in current.items() if name != server_name})
