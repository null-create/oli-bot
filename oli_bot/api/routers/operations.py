"""REST adapters for UI-independent command operations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...service.operations import (
    OperationError,
    OperationNotFound,
    ServiceOperations,
    StateBusy,
)
from ..deps import get_conversation_operations, get_operations
from ..schemas import (
    ModelBody,
    ModeBody,
    ServerBody,
    ServerModelBody,
    TierBody,
    ToggleBody,
)

router = APIRouter(prefix="/v1", tags=["operations"])


def _error(exc: OperationError) -> HTTPException:
    status = (
        409
        if isinstance(exc, StateBusy)
        else 404 if isinstance(exc, OperationNotFound) else 422
    )
    return HTTPException(status_code=status, detail=str(exc))


async def _mutate(request: Request, operations: ServiceOperations, operation) -> object:
    if request.query_params.get("session_id"):
        raise HTTPException(
            status_code=400,
            detail="This operation changes process-wide state; omit session_id",
        )
    try:
        return await operations.mutate(operation)
    except OperationError as exc:
        raise _error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/status")
async def get_status(
    session_id: str | None = Query(default=None),
    operations: ServiceOperations = Depends(get_conversation_operations),
):
    return operations.status()


@router.put("/mode")
async def set_mode(
    request: Request,
    body: ModeBody,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(request, operations, lambda: operations.set_mode(body.mode))


@router.get("/model/available")
async def list_available_models(
    operations: ServiceOperations = Depends(get_operations),
):
    try:
        return {"models": await operations.list_available_models()}
    except OperationError as exc:
        raise _error(exc) from exc


@router.put("/model")
async def set_model(
    request: Request,
    body: ModelBody,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(request, operations, lambda: operations.set_model(body.model))


@router.put("/model/tier")
async def set_tier(
    request: Request,
    body: TierBody,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(
        request, operations, lambda: operations.set_model_tier(body.tier)
    )


@router.put("/model/tier/{tier}")
async def set_tier_model(
    tier: str,
    request: Request,
    body: ModelBody,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(
        request, operations, lambda: operations.set_tier_model(tier, body.model)
    )


@router.put("/offline")
async def set_offline(
    request: Request,
    body: ToggleBody | None = None,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(
        request,
        operations,
        lambda: operations.set_offline(body.enabled if body else None),
    )


@router.put("/dry-run")
async def set_dry_run(
    request: Request,
    body: ToggleBody | None = None,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(
        request,
        operations,
        lambda: operations.set_dry_run(body.enabled if body else None),
    )


@router.get("/servers")
async def list_servers(operations: ServiceOperations = Depends(get_operations)):
    return {"servers": operations.list_servers()}


@router.post("/servers")
async def add_server(
    request: Request,
    body: ServerBody,
    operations: ServiceOperations = Depends(get_operations),
):
    servers = await _mutate(
        request, operations, lambda: operations.add_server(body.name, body.url)
    )
    return {"servers": servers, "status": operations.status()}


@router.delete("/servers/{name}")
async def remove_server(
    name: str,
    request: Request,
    operations: ServiceOperations = Depends(get_operations),
):
    servers = await _mutate(request, operations, lambda: operations.remove_server(name))
    return {"servers": servers, "status": operations.status()}


@router.put("/servers/{name}/switch")
async def switch_server(
    name: str,
    request: Request,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(request, operations, lambda: operations.switch_server(name))


@router.put("/servers/{name}/default")
async def default_server(
    name: str,
    request: Request,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(
        request, operations, lambda: operations.set_default_server(name)
    )


@router.put("/servers/{name}/model")
async def set_server_model(
    name: str,
    request: Request,
    body: ServerModelBody,
    operations: ServiceOperations = Depends(get_operations),
):
    return {
        "servers": await _mutate(
            request, operations, lambda: operations.set_server_model(name, body.model)
        )
    }


@router.get("/model/registry")
async def list_registry(operations: ServiceOperations = Depends(get_operations)):
    try:
        return operations.list_models()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/model/registry")
async def add_registry(
    request: Request,
    body: ModelBody,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(
        request,
        operations,
        lambda: operations.add_model(body.name, body.actual, body.tier),
    )


@router.delete("/model/registry/{name}")
async def remove_registry(
    name: str,
    request: Request,
    operations: ServiceOperations = Depends(get_operations),
):
    return await _mutate(request, operations, lambda: operations.remove_model(name))


@router.get("/offline/verify")
async def verify_offline(operations: ServiceOperations = Depends(get_operations)):
    return operations.verify_offline()
