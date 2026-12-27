"""MCP server configuration CRUD under ``/v1/mcp``."""

import dataclasses
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException

from ...agent import Agent
from ...models import MCPServerConfig
from ...service.operations import ServiceOperations
from ..deps import get_operations, reject_process_wide_session_binding

router = APIRouter(prefix="/v1/mcp", tags=["mcp"])


def _mcp_list(agent: Agent) -> List[Dict[str, Any]]:
    return [dataclasses.asdict(cfg) for cfg in agent.mcp_manager.list_servers()]


def _validate_mcp_config(cfg: MCPServerConfig) -> Optional[str]:
    if not cfg.name or not cfg.name.strip():
        return "Server name is required"
    if cfg.transport not in ("stdio", "http"):
        return f"Unknown transport: {cfg.transport}"
    if cfg.transport == "http":
        if not cfg.url or not cfg.url.strip():
            return "URL is required for HTTP transport"
    elif not cfg.command or not cfg.command.strip():
        return "Command is required for stdio transport"
    return None


@router.get("")
async def list_mcp_servers(
    operations: ServiceOperations = Depends(get_operations),
) -> List[Dict[str, Any]]:
    return operations.list_mcp()


@router.post("")
async def add_mcp_server(
    cfg: MCPServerConfig,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    error = _validate_mcp_config(cfg)
    if error:
        raise HTTPException(status_code=422, detail=error)
    try:
        return await operations.mutate(lambda: operations.add_mcp(cfg))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/{name}")
async def update_mcp_server(
    name: str,
    cfg: MCPServerConfig,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    error = _validate_mcp_config(cfg)
    if error:
        raise HTTPException(status_code=422, detail=error)
    try:
        return await operations.mutate(lambda: operations.update_mcp(name, cfg))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{name}")
async def remove_mcp_server(
    name: str,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    try:
        return await operations.mutate(lambda: operations.remove_mcp(name))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
