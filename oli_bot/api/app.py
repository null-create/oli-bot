"""FastAPI app factory, lifespan, and state initialization."""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ..config import AppConfig

from .auth import ApiAuthMiddleware, bootstrap_auth_state, install_auth_state
from .errors import register_exception_handlers
from .routers import (
    agents,
    chat,
    config,
    health,
    mcp,
    operations,
    profiles,
    sessions,
    workspace,
    ws,
)

logger = logging.getLogger(__name__)


def init_state(
    app: FastAPI,
    *,
    config: AppConfig | None = None,
    model: str | None = None,
    base_url: str | None = None,
) -> None:
    """Build the shared agent/backend/MCP state onto ``app.state``.

    Called explicitly from ``main()`` (before the banner) and idempotently from
    the lifespan so ``TestClient``-driven code that never enters the lifespan
    can still initialize state on demand.
    """
    from ..settings import SettingsManager
    from .harness import _wire_todo_relay, build_runtime

    if config is None:
        config = SettingsManager().to_appconfig(SettingsManager().load())
    runtime = build_runtime(
        config,
        mode=config.api_mode,
        profile=config.api_profile,
        base_url=base_url,
        model=model,
    )
    agent = runtime.agent
    app.state.runtime = runtime
    app.state.config = config
    app.state.agent = agent
    app.state.lock = runtime.turn_lock
    app.state.settings_manager = SettingsManager()
    app.state.session_store = runtime.store
    app.state.workspace_manager = runtime.workspace_manager
    app.state.upstream_manager = runtime.upstream_manager
    # Auth + Origin allowlist from the loaded settings (overrides the
    # env-only bootstrap values set in create_app()).
    install_auth_state(app, config)
    # Per-session-ID locks for the WebSocket endpoint. Serialize turns
    # against the same session so concurrent connections can't clobber each
    # other's persisted history (last-write-wins race).
    app.state.session_locks: dict[str, asyncio.Lock] = {}

    # Relay todo-list updates (from ``builtin__todowrite``) to WebSocket
    # clients. The tool manager invokes these synchronously; we just append
    # snapshots to a queue the socket loop drains after each agent event.
    _wire_todo_relay(agent)

    # Pool construction and dispatch registration live in ServiceRuntime.
    app.state.agent_pool = runtime.agent_pool
    if runtime.agent_pool is not None:
        logger.info(
            "Agent pooling enabled: %s", list(runtime.agent_pool.agent_pool.keys())
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not hasattr(app.state, "agent"):
        init_state(app)
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="oli", version="1.0.0", lifespan=lifespan)
    register_exception_handlers(app)
    for router in (
        health.router,
        chat.router,
        ws.router,
        sessions.router,
        config.router,
        operations.router,
        mcp.router,
        profiles.router,
        workspace.router,
        agents.router,
    ):
        app.include_router(router)
    # Fail-closed auth state from the environment; init_state() replaces it
    # with the settings-resolved values once the config is loaded.
    bootstrap_auth_state(app)
    app.add_middleware(ApiAuthMiddleware)
    return app
