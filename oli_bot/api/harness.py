"""Compatibility wrappers for the shared, UI-independent agent service."""

from typing import Callable, List, Optional

from ..agent import Agent, AgentPool
from ..backends import ModelBackend
from ..config import AppConfig
from ..service.dispatch import (
    auto_confirm as _api_confirm,
    get_active_confirm,
    get_active_question,
    get_active_session,
    make_dispatch_handler,
    reset_active_confirm,
    reset_active_question,
    reset_active_session,
    set_active_confirm,
    set_active_question,
    set_active_session,
    wire_todo_relay as _wire_todo_relay,
)
from ..service.runtime import (
    ServiceRuntime,
    create_runtime,
    select_model as _select_model,
)


def _build_agent(config: AppConfig, mode: str, profile: str) -> Agent:
    """Build the same runtime as the TUI and return its root agent."""
    return build_runtime(config, mode=mode, profile=profile).agent


def build_runtime(
    config: AppConfig,
    mode: str,
    profile: str,
    base_url: str | None = None,
    model: str | None = None,
) -> ServiceRuntime:
    return create_runtime(
        config,
        mode=mode,
        profile=profile,
        base_url=base_url,
        model=model,
    )


__all__ = [
    "Agent",
    "AgentPool",
    "ModelBackend",
    "List",
    "Optional",
    "Callable",
    "_api_confirm",
    "_build_agent",
    "_select_model",
    "_wire_todo_relay",
    "build_runtime",
    "get_active_confirm",
    "get_active_question",
    "get_active_session",
    "make_dispatch_handler",
    "reset_active_confirm",
    "reset_active_question",
    "reset_active_session",
    "set_active_confirm",
    "set_active_question",
    "set_active_session",
]
