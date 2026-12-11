"""Agent harness construction for the API server.

Builds the shared ``Agent`` exactly like the TUI does (minus the Textual
UI), wires the todo relay, and provides the ``dispatch`` tool handler factory
for agent pooling.
"""

import logging
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Callable, List, Optional

from ..agent import (
    Agent,
    AgentPool,
    _egress_for_run,
    _sanitize_todos_for_egress,
    prepare_dispatch_runs,
    run_agent_dispatch,
)
from ..backends import ModelBackend, create_model_backend
from ..config import AppConfig
from ..mcp_client import MCPClientManager
from ..models import SubAgentRun
from ..sessions import Session, is_sensitive_path
from ..tools.manager import BuiltinToolManager

logger = logging.getLogger(__name__)


def _select_model(config: AppConfig, backend: ModelBackend) -> None:
    """Fill in the active model if the factory defaulted to empty."""
    if backend.model and str(backend.model):
        return
    if config.backend == "openai":
        backend.model = config.openai_model
    elif config.backend == "huggingface":
        backend.model = config.huggingface_model
    elif config.backend == "transformers":
        backend.model = config.transformers_model
    else:
        backend.model = config.ollama_model
    backend.model = str(backend.model) or None


def _build_agent(config: AppConfig, mode: str, profile: str) -> Agent:
    """Construct the shared Agent harness exactly like ``chat.py`` does,
    minus the Textual TUI."""
    url = config.ollama_base_url
    backend = create_model_backend(url, config.backend, None, config=config)
    _select_model(config, backend)

    cwd = Path.cwd()
    session = Session(workspace=None if is_sensitive_path(cwd) else cwd)
    builtin_tools = BuiltinToolManager(
        session=session,
        backend=backend,
        config=config,
    )
    mcp_manager = MCPClientManager(
        config=config,
        builtin_tools=builtin_tools,
        offline_mode=config.offline_mode,
        session=session,
    )
    agent = Agent(
        role="root",
        backend=backend,
        mcp_manager=mcp_manager,
        profile_name=profile,
        config=config,
    )
    agent.set_mode(mode)
    agent._session = session
    return agent


async def _api_confirm(description: str) -> str:
    """Auto-allow every permission scope (REST mode has no interactive prompt)."""
    return "session"


# The active turn's confirm callback. The WebSocket endpoint sets this to its
# permission broker before running the agent; the dispatch handler resolves it
# lazily so sub-agents inherit the same prompt channel. REST leaves it unset
# and falls back to ``_api_confirm``.
_ACTIVE_CONFIRM: ContextVar[Optional[Callable[[str], Any]]] = ContextVar(
    "oli_api_active_confirm", default=None
)


def set_active_confirm(callback: Optional[Callable[[str], Any]]) -> Token:
    return _ACTIVE_CONFIRM.set(callback)


def reset_active_confirm(token: Token) -> None:
    _ACTIVE_CONFIRM.reset(token)


def get_active_confirm() -> Callable[[str], Any]:
    return _ACTIVE_CONFIRM.get() or _api_confirm


# Active turn's session id, set alongside the confirm callback so dispatch
# audit records can carry it without threading it through every handler.
_ACTIVE_SESSION: ContextVar[str] = ContextVar("oli_api_active_session", default="")


def set_active_session(session_id: Optional[str]) -> Token:
    return _ACTIVE_SESSION.set(str(session_id or ""))


def reset_active_session(token: Token) -> None:
    _ACTIVE_SESSION.reset(token)


def get_active_session() -> str:
    return _ACTIVE_SESSION.get() or ""


# Note: the ``builtin__question`` tool needs an interactive human. The API
# server never registers a question callback on ``BuiltinToolManager``, so a
# call to it returns an error result telling the model to proceed on its own.
# If an out-of-band ask flow is ever desired, wire ``set_question_callback``
# here the same way ``set_todo_callback`` is wired in ``_wire_todo_relay``.


def _wire_todo_relay(agent: Agent) -> None:
    """Relay ``builtin__todowrite`` updates to WebSocket clients.

    The tool manager invokes these synchronously from inside the tool handler;
    we append snapshots to ``mcp_manager.pending_todos`` which the socket loop
    drains after each agent event. ``task_id`` is present for sub-agent runs so
    the client can demux the update.
    """

    def _on_todos_changed(todos: list) -> None:
        agent.mcp_manager.pending_todos.append({"todos": list(todos)})

    def _on_sub_todos_changed(run: SubAgentRun, todos: list) -> None:
        # Non-unrestricted sub-agents must not leak raw todo text into the
        # WebSocket relay (and thus into the browser/session projection).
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


def make_dispatch_handler(agent: Agent, pool: AgentPool) -> Callable[[List[dict]], str]:
    """Build the API-server ``dispatch`` tool handler bound to ``agent``/``pool``.

    Fans a batch of tasks out to pooled sub-agents concurrently, mirroring the
    TUI's implementation. Sub-agent lifecycle events are pushed onto
    ``mcp_manager.sub_agent_queue`` (set by the agent's tool loop while the
    dispatch call is in flight) so the WebSocket relay streams them live.
    """

    async def _dispatch_tasks(tasks: List[dict]) -> str:
        if not tasks:
            return "Error: dispatch called with no tasks"

        available_tools = await agent.mcp_manager.get_available_tools()
        sub_tools = [t for t in available_tools if t.get("name") != "builtin__dispatch"]

        # Shared validation: builds run records, rejects sensitivity
        # mismatches before execution, and emits safe lifecycle events.
        runs, dispatch_runs = await prepare_dispatch_runs(
            tasks,
            pool,
            event_sink=agent.mcp_manager.sub_agent_queue,
        )

        aggregated = ""
        if dispatch_runs:
            aggregated = await run_agent_dispatch(
                pool=pool,
                runs=dispatch_runs,
                tools=sub_tools,
                confirm_callback=get_active_confirm(),
                event_sink=agent.mcp_manager.sub_agent_queue,
                session_id=get_active_session(),
            )
        rejected = [r for r in runs if r not in dispatch_runs]
        if rejected:
            rej_text = "\n\n".join(f"## {r.agent_name}\n{r.egress_text}" for r in rejected)
            aggregated = (rej_text + ("\n\n" + aggregated if aggregated else "")).strip()
        return aggregated

    return _dispatch_tasks
