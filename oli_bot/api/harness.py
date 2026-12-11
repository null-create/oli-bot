"""Agent harness construction for the API server.

Builds the shared ``Agent`` exactly like the TUI does (minus the Textual
UI), wires the todo relay, and provides the ``dispatch`` tool handler factory
for agent pooling.
"""

import logging
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional

from ..agent import Agent, AgentPool, run_agent_dispatch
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
        agent.mcp_manager.pending_todos.append(
            {
                "todos": list(todos),
                "task_id": run.task_id,
                "agent_name": run.agent_name,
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

        now = datetime.now(timezone.utc).isoformat()
        runs: List[SubAgentRun] = []
        dispatch_runs: List[SubAgentRun] = []
        for i, spec in enumerate(tasks):
            agent_name = str(spec.get("agent", ""))
            pool_name = str(spec.get("pool", "default"))
            task_text = str(spec.get("task", ""))
            task_sensitivity = str(spec.get("sensitivity", "") or "")
            run = SubAgentRun(
                task_id=f"run-{i + 1}",
                agent_name=agent_name,
                pool_name=pool_name,
                task=task_text,
                started_at=now,
                task_sensitivity=task_sensitivity,
            )
            try:
                sub_agent = pool.select_agent(pool_name, agent_name)
                eg = getattr(sub_agent, "egress", None)
                if eg is not None:
                    run.data_sensitivity = eg.data_sensitivity.value
                    run.egress = eg.policy.value
                if task_sensitivity:
                    from ..egress import parse_data_sensitivity
                    req = parse_data_sensitivity(task_sensitivity)
                    agent_sens = eg.data_sensitivity if eg is not None else parse_data_sensitivity("public")
                    order = {"public":0,"internal":1,"confidential":2,"restricted":3}
                    if order[req.value] > order[agent_sens.value]:
                        run.status = "error"
                        run.activity = "rejected: task sensitivity exceeds agent policy"
                        run.egress_text = (
                            f"Error: task sensitivity '{req.value}' exceeds agent '{agent_name}' "
                            f"data_sensitivity '{agent_sens.value}'"
                        )
                        run.full_text = run.egress_text
                        runs.append(run)
                        continue
            except Exception:
                pass
            runs.append(run)
            dispatch_runs.append(run)

        aggregated = ""
        if dispatch_runs:
            aggregated = await run_agent_dispatch(
                pool=pool,
                runs=dispatch_runs,
                tools=sub_tools,
                confirm_callback=get_active_confirm(),
                event_sink=agent.mcp_manager.sub_agent_queue,
            )
        rejected = [r for r in runs if r not in dispatch_runs]
        if rejected:
            rej_text = "\n\n".join(f"## {r.agent_name}\n{r.egress_text}" for r in rejected)
            aggregated = (rej_text + ("\n\n" + aggregated if aggregated else "")).strip()
        return aggregated

    return _dispatch_tasks
