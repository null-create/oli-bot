"""Session CRUD, resume, and purge routes under ``/v1/sessions``."""

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query

from ...service.operations import OperationError, OperationNotFound, ServiceOperations
from ...sessions import _validate_session_id
from ..deps import get_operations, reject_process_wide_session_binding
from ..schemas import RenameSessionBody, SessionPurgeBody

router = APIRouter(prefix="/v1/sessions", tags=["sessions"])


def _checked_id(session_id: str) -> str:
    try:
        return _validate_session_id(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _run(operations: ServiceOperations, operation):
    try:
        return await operations.mutate(operation)
    except OperationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OperationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("")
async def list_sessions(
    operations: ServiceOperations = Depends(get_operations),
) -> Dict[str, Any]:
    return {
        "sessions": operations._require_store().list_sessions(operations.server_name)
    }


@router.post("")
async def create_session(
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Dict[str, Any]:
    state = await _run(operations, operations.new_session)
    # Keep the original raw-session response for existing clients and expose
    # the command state's canonical ID alongside it for newer frontends.
    return {**(state["session"] or {}), "session_id": state["session_id"]}


@router.post("/clear")
async def clear_session(
    session_id: str | None = Query(default=None),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    if session_id is None:
        return await _run(operations, operations.clear_session)

    async def clear_bound() -> Any:
        bound = operations.for_saved_conversation(session_id)
        return bound.clear_session()

    return await _run(operations, clear_bound)


@router.post("/resume-last")
async def resume_last(
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    return await _run(operations, operations.resume_last_session)


@router.post("/purge")
async def purge_sessions(
    body: SessionPurgeBody | None = None,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    return await _run(
        operations, lambda: operations.purge_sessions(body.server if body else None)
    )


@router.get("/{session_id}")
async def get_session(
    session_id: str, operations: ServiceOperations = Depends(get_operations)
) -> Any:
    session_id = _checked_id(session_id)
    data = operations._require_store().load_session(operations.server_name, session_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return data


@router.put("/{session_id}/switch")
async def switch_session(
    session_id: str,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    session_id = _checked_id(session_id)
    return await _run(operations, lambda: operations.switch_session(session_id))


@router.put("/{session_id}")
async def rename_session(
    session_id: str,
    payload: RenameSessionBody,
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    session_id = _checked_id(session_id)
    return await _run(
        operations, lambda: operations.rename_session(session_id, payload.name)
    )


@router.delete("/{session_id}")
async def delete_session(
    session_id: str,
    _: None = Depends(reject_process_wide_session_binding),
    operations: ServiceOperations = Depends(get_operations),
) -> Any:
    session_id = _checked_id(session_id)
    return await _run(operations, lambda: operations.delete_session(session_id))
