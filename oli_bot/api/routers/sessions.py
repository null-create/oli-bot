"""Session CRUD routes under ``/v1/sessions``."""

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from ...agent import Agent
from ...service.turns import create_conversation
from ..deps import get_agent, get_session_server, get_store
from ..schemas import RenameSessionBody
from ...sessions import ConversationStore, _validate_session_id

router = APIRouter(prefix="/v1/sessions", tags=["sessions"])


def _checked_id(session_id: str) -> str:
    try:
        return _validate_session_id(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("")
async def list_sessions(
    request: Request,
    store: ConversationStore = Depends(get_store),
) -> Dict[str, Any]:
    return {"sessions": store.list_sessions(get_session_server(request))}


@router.post("")
async def create_session(
    request: Request,
    store: ConversationStore = Depends(get_store),
    agent: Agent = Depends(get_agent),
) -> Dict[str, Any]:
    server = get_session_server(request)
    session_id = create_conversation(store, agent, server)
    return store.load_session(server, session_id) or {}


@router.get("/{session_id}")
async def get_session(
    session_id: str,
    request: Request,
    store: ConversationStore = Depends(get_store),
) -> Any:
    session_id = _checked_id(session_id)
    data = store.load_session(get_session_server(request), session_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return data


@router.put("/{session_id}")
async def rename_session(
    session_id: str,
    payload: RenameSessionBody,
    request: Request,
    store: ConversationStore = Depends(get_store),
) -> Any:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name is required")
    session_id = _checked_id(session_id)
    server = get_session_server(request)
    if not store.rename_session(server, session_id, name):
        raise HTTPException(status_code=404, detail="Session not found")
    return store.load_session(server, session_id) or {}


@router.delete("/{session_id}")
async def delete_session(
    session_id: str,
    request: Request,
    store: ConversationStore = Depends(get_store),
) -> Any:
    session_id = _checked_id(session_id)
    if not store.delete_session(get_session_server(request), session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"deleted": session_id}
