"""Session persistence helpers shared by the WebSocket and session routes."""

from typing import Any, Dict, List, Optional

from fastapi import Request

from .deps import get_session_server
from ..models import Message
from ..service.turns import (
    create_conversation,
    load_conversation,
    save_conversation,
)
from ..sessions import ConversationStore
from .constants import SESSION_SERVER


def _session_meta(session: Dict[str, Any]) -> Dict[str, Any]:
    """Reduce a stored session dict to the metadata browsers need."""
    return {
        "id": session.get("id", ""),
        "name": session.get("name", ""),
        "created_at": session.get("created_at", ""),
        "updated_at": session.get("updated_at", ""),
        "server": session.get("server", SESSION_SERVER),
        "model": session.get("model", ""),
        "profile": session.get("profile", ""),
        "total_tokens": session.get("total_tokens", 0) or 0,
        "total_tokens_estimated": session.get("total_tokens_estimated", False),
    }


def _session_created_frame(
    store: ConversationStore, session_id: str, server: str = SESSION_SERVER
) -> Dict[str, Any]:
    data = store.load_session(server, session_id) or {}
    return {"type": "session_created", "data": {"session": _session_meta(data)}}


def _persist_session(
    store: ConversationStore,
    agent: Any,
    session_id: str,
    messages: List[Message],
    total_tokens: int,
    tokens_estimated: bool,
    todos: Optional[List[dict]] = None,
    server: str = SESSION_SERVER,
) -> str:
    return save_conversation(
        store,
        agent,
        server,
        session_id,
        messages,
        total_tokens,
        tokens_estimated,
        todos,
    )


def _load_conversation(
    store: ConversationStore,
    agent: Any,
    session_id: str,
    server: str = SESSION_SERVER,
) -> tuple[str, List[Message], int, bool]:
    return load_conversation(store, agent, session_id, server)


def _request_session_server(request: Request) -> str:
    return get_session_server(request)


def _new_session(store: ConversationStore, agent: Any, server: str) -> str:
    return create_conversation(store, agent, server)
