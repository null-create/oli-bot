"""The single dispatch handler shared by in-process and API frontends."""

from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from typing import Any, Callable, List, Optional

from ..agent import (
    Agent,
    AgentPool,
    _egress_for_run,
    _sanitize_todos_for_egress,
    prepare_dispatch_runs,
    run_agent_dispatch,
)
from ..models import SubAgentRun

logger = logging.getLogger(__name__)


async def auto_confirm(_description: str) -> str:
    """REST has no interactive channel, so it grants the current session."""
    return "session"


_ACTIVE_CONFIRM: ContextVar[Optional[Callable[[str], Any]]] = ContextVar(
    "oli_active_confirm", default=None
)
_ACTIVE_SESSION: ContextVar[str] = ContextVar("oli_active_session", default="")
_ACTIVE_QUESTION: ContextVar[Optional[Callable[[List[dict]], Any]]] = ContextVar(
    "oli_active_question", default=None
)


def set_active_confirm(callback: Optional[Callable[[str], Any]]) -> Token:
    return _ACTIVE_CONFIRM.set(callback)


def reset_active_confirm(token: Token) -> None:
    _ACTIVE_CONFIRM.reset(token)


def get_active_confirm() -> Callable[[str], Any]:
    return _ACTIVE_CONFIRM.get() or auto_confirm


def set_active_session(session_id: Optional[str]) -> Token:
    return _ACTIVE_SESSION.set(str(session_id or ""))


def reset_active_session(token: Token) -> None:
    _ACTIVE_SESSION.reset(token)


def get_active_session() -> str:
    return _ACTIVE_SESSION.get() or ""


def set_active_question(
    callback: Optional[Callable[[List[dict]], Any]],
) -> Token:
    return _ACTIVE_QUESTION.set(callback)


def reset_active_question(token: Token) -> None:
    _ACTIVE_QUESTION.reset(token)


def get_active_question() -> Optional[Callable[[List[dict]], Any]]:
    return _ACTIVE_QUESTION.get()


def wire_todo_relay(agent: Agent) -> None:
    """Queue root and egress-safe sub-agent todo snapshots for API clients."""

    def _on_todos_changed(todos: list) -> None:
        agent.mcp_manager.pending_todos.append({"todos": list(todos)})

    def _on_sub_todos_changed(run: SubAgentRun, todos: list) -> None:
        egress = _egress_for_run(run)
        safe_todos = _sanitize_todos_for_egress(list(todos), egress, run.agent_name)
        agent.mcp_manager.pending_todos.append(
            {
                "todos": safe_todos,
                "task_id": run.task_id,
                "agent_name": run.agent_name,
                "data_sensitivity": egress.data_sensitivity.value,
                "egress": egress.policy.value,
            }
        )

    agent.mcp_manager._builtin_tools.set_todo_callback(_on_todos_changed)
    agent.mcp_manager._builtin_tools.set_sub_todo_callback(_on_sub_todos_changed)


def make_dispatch_handler(
    agent: Agent,
    pool: AgentPool,
    *,
    confirm_callback: Optional[Callable[[str], Any]] = None,
    session_id: Optional[Callable[[], str]] = None,
    on_runs: Optional[Callable[[List[SubAgentRun]], None]] = None,
    on_finish: Optional[Callable[[], None]] = None,
) -> Callable[[List[dict]], Any]:
    """Build the one concurrent, sensitivity-checking dispatch implementation."""

    async def _dispatch_tasks(tasks: List[dict]) -> str:
        if not tasks:
            return "Error: dispatch called with no tasks"

        available_tools = await agent.mcp_manager.get_available_tools()
        sub_tools = [t for t in available_tools if t.get("name") != "builtin__dispatch"]
        runs, dispatch_runs = await prepare_dispatch_runs(
            tasks,
            pool,
            event_sink=agent.mcp_manager.sub_agent_queue,
        )
        if on_runs is not None:
            on_runs(runs)

        try:
            aggregated = ""
            if dispatch_runs:
                aggregated = await run_agent_dispatch(
                    pool=pool,
                    runs=dispatch_runs,
                    tools=sub_tools,
                    confirm_callback=confirm_callback or get_active_confirm(),
                    event_sink=agent.mcp_manager.sub_agent_queue,
                    session_id=(
                        session_id() if session_id is not None else get_active_session()
                    ),
                )
            rejected = [r for r in runs if r not in dispatch_runs]
            if rejected:
                rejected_text = "\n\n".join(
                    f"## {r.agent_name}\n{r.egress_text}" for r in rejected
                )
                aggregated = (
                    rejected_text + ("\n\n" + aggregated if aggregated else "")
                ).strip()
            return aggregated
        finally:
            if on_finish is not None:
                on_finish()

    return _dispatch_tasks
