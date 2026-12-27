"""Agent profile listing, selection, and generation under ``/v1/profiles``."""

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException

from ...service.operations import OperationError, ServiceOperations
from ..deps import get_operations, reject_process_wide_session_binding
from ..schemas import CreateProfileBody

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/profiles", tags=["profiles"])


def _summary(operations: ServiceOperations, name: str) -> Dict[str, Any]:
    return next(
        profile for profile in operations.list_profiles() if profile["name"] == name
    )


@router.get("")
async def list_profiles(
    operations: ServiceOperations = Depends(get_operations),
) -> List[Dict[str, Any]]:
    return operations.list_profiles()


@router.put("/{name}")
async def select_profile(
    name: str,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Dict[str, Any]:
    try:
        await operations.mutate(lambda: operations.load_profile(name))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except OSError as exc:
        logger.warning("Loaded profile '%s' but failed to persist it: %s", name, exc)
    return _summary(operations, name)


@router.put("/{name}/mcp/{server_name}")
async def allow_profile_mcp_server(
    name: str,
    server_name: str,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Dict[str, Any]:
    try:
        return await operations.mutate(
            lambda: operations.allow_mcp_server(name, server_name)
        )
    except (OperationError, ValueError, OSError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("")
async def create_profile(
    body: CreateProfileBody,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Dict[str, Any]:
    try:
        return await operations.mutate(lambda: operations.create_profile(body.name))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OperationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
