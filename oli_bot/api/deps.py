"""FastAPI dependencies replacing the old module-global ``app`` lookups."""

import asyncio
from typing import Any

from fastapi import HTTPException, Request, WebSocket

from ..agent import Agent
from ..config import AppConfig
from ..sessions import ConversationStore, WorkspaceManager
from ..service.operations import ServiceOperations


def get_agent(request: Request) -> Agent:
    return request.app.state.agent


def get_store(request: Request) -> ConversationStore:
    return request.app.state.session_store


def get_lock(request: Request) -> Any:
    """The process-wide ``asyncio.Lock`` serializing ``Agent.process()`` runs.

    The shared ``Agent`` (and its builtin/todo state and backend connection)
    is not safe for concurrent in-flight requests, so requests are serialized
    in-process. An ``asyncio.Lock`` (not a threading lock) is required: the
    lock is held across ``await`` points, so contention must be scheduled on
    the event loop rather than per-thread.
    """
    return request.app.state.lock


def get_config(request: Request) -> AppConfig:
    return request.app.state.config


def get_session_server(request: Request) -> str:
    """Return the active upstream namespace for the current shared runtime."""
    runtime = getattr(request.app.state, "runtime", None)
    if (
        runtime is not None
        and getattr(runtime, "agent", None) is request.app.state.agent
    ):
        return runtime.server_name
    return "default"


def get_ws_session_server(websocket: WebSocket) -> str:
    runtime = getattr(websocket.app.state, "runtime", None)
    if (
        runtime is not None
        and getattr(runtime, "agent", None) is websocket.app.state.agent
    ):
        return runtime.server_name
    return "default"


def get_workspace_manager(request: Request) -> WorkspaceManager:
    """Return the process-wide ``WorkspaceManager`` (recent workspace list).

    Built in ``init_state``; recreated lazily here so tests that rewire
    ``app.state`` without it keep working.
    """
    manager = getattr(request.app.state, "workspace_manager", None)
    if manager is None:
        manager = WorkspaceManager()
        request.app.state.workspace_manager = manager
    return manager


# --- WebSocket variants ----------------------------------------------------- #
# A WebSocket route can't depend on ``Request``, so mirror the above against
# ``WebSocket``.


def get_ws_agent(websocket: WebSocket) -> Agent:
    return websocket.app.state.agent


def get_ws_lock(websocket: WebSocket) -> Any:
    return websocket.app.state.lock


def reject_process_wide_session_binding(request: Request) -> None:
    """Reject conversation binding on operations that mutate the shared agent."""
    if request.query_params.get("session_id"):
        raise HTTPException(
            status_code=400,
            detail="This operation changes process-wide state; omit session_id",
        )


def _get_app_operations(request: Request) -> ServiceOperations:
    """Return the legacy app-scoped facade, adapting embedded test state."""
    cached = getattr(request.app.state, "operations", None)
    if (
        cached is None
        or cached.agent is not request.app.state.agent
        or cached.lock is not get_lock(request)
        or cached.store is not getattr(request.app.state, "session_store", None)
        or cached.config is not get_config(request)
    ):
        runtime = getattr(request.app.state, "runtime", None)
        if runtime is not None and runtime.agent is request.app.state.agent:
            cached = ServiceOperations(
                runtime,
                lock=get_lock(request),
                settings_manager=getattr(request.app.state, "settings_manager", None),
            )
        else:
            cached = ServiceOperations(
                agent=get_agent(request),
                config=get_config(request),
                lock=get_lock(request),
                store=getattr(request.app.state, "session_store", None),
                workspace_manager=getattr(request.app.state, "workspace_manager", None),
                upstream_manager=getattr(request.app.state, "upstream_manager", None),
                settings_manager=getattr(request.app.state, "settings_manager", None),
            )
        previous = getattr(request.app.state, "operations", None)
        if previous is not None and previous.agent is cached.agent:
            # Reconfiguration replaces app.state.config/agent references and
            # must not silently reset the live conversation to [].
            cached.messages = list(previous.messages)
            cached.current_session_id = previous.current_session_id
            cached.total_tokens = previous.total_tokens
            cached.tokens_estimated = previous.tokens_estimated
        request.app.state.operations = cached
    return cached


def get_operations(request: Request) -> ServiceOperations:
    """Return app state or a lazy facade for the client's selected session.

    ``OliClient`` identifies its current conversation with this header. The
    facade loads inside ``mutate``'s lock, so management commands cannot save a
    stale pre-turn snapshot or another WebSocket client's history.
    """
    operations = _get_app_operations(request)
    session_id = request.headers.get("X-Oli-Session-ID")
    if not session_id:
        return operations
    from ..service.operations import OperationNotFound
    from ..sessions import _validate_session_id

    try:
        session_id = _validate_session_id(session_id)
        if (
            operations._require_store().load_session(operations.server_name, session_id)
            is None
        ):
            raise OperationNotFound("Session not found")
        return operations.for_session_reference(session_id)
    except ValueError as exc:
        status = 404 if isinstance(exc, OperationNotFound) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


def get_conversation_operations(request: Request) -> ServiceOperations:
    """Bind only explicitly conversation-scoped routes to a persisted session."""
    operations = get_operations(request)
    session_id = request.query_params.get("session_id")
    if not session_id:
        return operations
    from ..service.operations import OperationNotFound

    try:
        return operations.for_saved_conversation(session_id)
    except ValueError as exc:
        status = 404 if isinstance(exc, OperationNotFound) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


def get_agent_pool(request: Request) -> Any:
    return getattr(request.app.state, "agent_pool", None)


def get_ws_agent_pool(websocket: WebSocket) -> Any:
    return getattr(websocket.app.state, "agent_pool", None)
