"""Tests for shared turn execution, history, persistence, and dispatch context."""

from __future__ import annotations

import asyncio
import ast
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from oli_bot.config import AppConfig
from oli_bot.models import Done, Message, StreamChunk, Usage, UsageEvent
from oli_bot.models import HostConfig
from oli_bot.service.dispatch import (
    get_active_question,
    make_dispatch_handler,
    set_active_confirm,
    reset_active_confirm,
)
from oli_bot.service.runtime import ServiceRuntime
from oli_bot.service.turns import (
    TurnRunner,
    prune_history,
    rollback_turn,
    save_conversation,
)
from oli_bot.sessions import ConversationStore


def test_prune_history_starts_retained_messages_at_a_user_turn():
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="old"),
        Message(role="assistant", content="old answer"),
        Message(role="user", content="keep"),
        Message(role="assistant", content="answer"),
    ]

    pruned = prune_history(messages, max_messages=3)

    assert [m.content for m in pruned] == ["sys", "keep", "answer"]


def test_prune_history_never_starts_with_a_tool_result():
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="old"),
        Message(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "builtin__echo", "arguments": "{}"},
                }
            ],
        ),
        Message(role="tool", content="result", tool_call_id="call-1"),
        Message(role="user", content="keep"),
        Message(role="assistant", content="answer"),
    ]

    pruned = prune_history(messages, max_messages=4)

    assert pruned[1].role == "user"
    assert pruned[1].content == "old"
    assert [m.role for m in pruned[1:4]] == ["user", "assistant", "tool"]
    assert pruned[1:4] == messages[1:4]


def test_prune_history_handles_limits_smaller_than_the_system_prompt():
    messages = [
        Message(role="system", content="one"),
        Message(role="system", content="two"),
        Message(role="user", content="hello"),
    ]

    assert prune_history(messages, max_messages=1) == messages[:2]


def test_rollback_turn_refuses_to_clobber_a_replaced_user_message():
    messages = [Message(role="user", content="new prompt")]

    assert rollback_turn(messages, user_index=0, user_text="old prompt") is False
    assert [m.content for m in messages] == ["new prompt"]


def test_rollback_turn_removes_the_partial_turn():
    messages = [
        Message(role="user", content="keep"),
        Message(role="assistant", content="answer"),
        Message(role="user", content="interrupt"),
        Message(role="assistant", content="partial"),
    ]

    assert rollback_turn(messages, user_index=2, user_text="interrupt") is True
    assert [m.content for m in messages] == ["keep", "answer"]


class _Agent:
    mode = "chat"
    profile_name = "default"
    system_prompt = "sys"

    def __init__(self):
        self.backend = SimpleNamespace(model="service-test")
        self.mcp_manager = SimpleNamespace(pending_todos=[])

    async def process(self, messages, tools=None, confirm_callback=None):
        yield StreamChunk("shared ")
        yield StreamChunk("response")
        yield UsageEvent(Usage(prompt_tokens=2, completion_tokens=3))
        yield Done(full_text="shared response", activity={"thinking": "pin me"})


@pytest.mark.asyncio
async def test_turn_runner_owns_final_history_timestamps_usage_and_activity():
    agent = _Agent()
    messages = [
        Message(role="user", content="hello", timestamp="2026-01-01T00:00:00+00:00")
    ]
    turn = TurnRunner(agent, messages, config=AppConfig(_env_file=None))
    events = []

    await turn.run(lambda _description: "once", events.append)

    assert [type(event) for event in events] == [
        StreamChunk,
        StreamChunk,
        UsageEvent,
        Done,
    ]
    assert turn.total_tokens == 5
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[-1].content == "shared response"
    assert messages[-1].timestamp is not None
    assert messages[-1].activity == {"thinking": "pin me"}


@pytest.mark.asyncio
async def test_turn_runner_cancellation_rolls_back_even_while_waiting_for_lock():
    agent = _Agent()
    messages = [Message(role="user", content="queued")]
    turn = TurnRunner(
        agent,
        messages,
        config=AppConfig(_env_file=None),
        user_index=0,
        user_text="queued",
    )
    lock = asyncio.Lock()
    await lock.acquire()
    task = asyncio.create_task(
        turn.run(lambda _description: "once", lambda _event: None, lock=lock)
    )
    await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert messages == []
    lock.release()


@pytest.mark.asyncio
async def test_turn_runner_persists_latest_todos_from_the_frontend(tmp_path):
    store = ConversationStore(sessions_dir=str(tmp_path))
    agent = _Agent()
    session_id = store.create_session("server-a", "service-test", "default", "")
    messages = [Message(role="user", content="hello")]
    latest = [{"content": "new", "status": "pending", "priority": "high"}]
    turn = TurnRunner(
        agent,
        messages,
        config=AppConfig(_env_file=None),
        store=store,
        server_name="server-a",
        session_id=session_id,
        persist=True,
        todos=[],
        todos_provider=lambda: latest,
    )

    await turn.run(lambda _description: "once")

    assert store.load_session("server-a", session_id)["todos"] == latest


@pytest.mark.asyncio
async def test_turn_runner_cancellation_during_persistence_still_rolls_back(tmp_path):
    store = ConversationStore(sessions_dir=str(tmp_path))
    agent = _Agent()
    session_id = store.create_session("server-a", "service-test", "default", "")
    messages = [Message(role="user", content="hello")]
    turn = TurnRunner(
        agent,
        messages,
        config=AppConfig(_env_file=None),
        user_index=0,
        user_text="hello",
        store=store,
        server_name="server-a",
        session_id=session_id,
        persist=True,
    )
    original_save = store.save_session
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_save(*args, **kwargs):
        started.set()
        await release.wait()
        return original_save(*args, **kwargs)

    store.save_session = slow_save
    task = asyncio.create_task(turn.run(lambda _description: "once"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert messages == []


@pytest.mark.asyncio
async def test_turn_runner_interrupt_check_rolls_back_without_finalizing():
    agent = _Agent()
    messages = [Message(role="user", content="hello")]
    turn = TurnRunner(
        agent,
        messages,
        config=AppConfig(_env_file=None),
        user_index=0,
        user_text="hello",
        interrupt_check=lambda: True,
    )

    await turn.run(lambda _description: "once")

    assert not turn.completed
    assert messages == []


def test_save_conversation_uses_the_active_upstream_namespace(tmp_path):
    store = ConversationStore(sessions_dir=str(tmp_path))
    agent = _Agent()
    session_id = store.create_session("server-a", "service-test", "default", "")
    messages = [
        Message(role="user", content="hello", timestamp="2026-01-01T00:00:00+00:00")
    ]

    assert (
        save_conversation(store, agent, "server-a", session_id, messages, 5, False, [])
        == session_id
    )
    assert store.load_session("server-a", session_id)["messages"][0]["timestamp"]
    assert store.load_session("default", session_id) is None


def test_runtime_uses_active_upstream_models_and_namespace(tmp_path):
    config = AppConfig(
        _env_file=None,
        backend="ollama",
        ollama_model="config-large",
        ollama_small_model="config-small",
    )
    upstream = SimpleNamespace(
        seed_default=lambda _url: None,
        get_active=lambda: HostConfig(
            name="server-b",
            url="http://server-b:11434",
            active=True,
            large_model="server-large",
            small_model="server-small",
        ),
    )
    backend = SimpleNamespace(model=None, set_base_url=lambda _url: None)
    store = ConversationStore(sessions_dir=str(tmp_path / "sessions"))
    workspaces = SimpleNamespace()
    agent = SimpleNamespace(set_mode=lambda _mode: None, system_prompt="")

    with (
        patch("oli_bot.service.runtime.UpstreamManager", return_value=upstream),
        patch("oli_bot.service.runtime.create_model_backend", return_value=backend),
        patch("oli_bot.service.runtime.Session"),
        patch("oli_bot.service.runtime.BuiltinToolManager") as tools,
        patch("oli_bot.service.runtime.MCPClientManager"),
        patch("oli_bot.service.runtime.Agent", return_value=agent),
        patch("oli_bot.service.runtime.ConversationStore", return_value=store),
        patch("oli_bot.service.runtime.WorkspaceManager", return_value=workspaces),
        patch("oli_bot.service.runtime.is_sensitive_path", return_value=False),
    ):
        tools.return_value.model_tier = "large"
        runtime = ServiceRuntime(config, upstream_manager=upstream)

    assert runtime.server_name == "server-b"
    assert runtime.get_large_model() == "server-large"
    assert runtime.get_small_model() == "server-small"
    assert runtime.backend.model == "server-large"


@pytest.mark.asyncio
async def test_dispatch_uses_the_active_turn_permission_callback():
    agent = SimpleNamespace(
        mcp_manager=SimpleNamespace(
            sub_agent_queue=asyncio.Queue(),
            get_available_tools=AsyncMock(return_value=[]),
        )
    )
    pool = SimpleNamespace()
    token = set_active_confirm(lambda _description: "deny")
    try:
        with (
            patch(
                "oli_bot.service.dispatch.prepare_dispatch_runs",
                new=AsyncMock(return_value=([], [])),
            ),
            patch(
                "oli_bot.service.dispatch.run_agent_dispatch",
                new=AsyncMock(return_value="done"),
            ) as dispatch,
        ):
            handler = make_dispatch_handler(agent, pool)
            # A runnable run is needed to reach the shared dispatch call.
            run = SimpleNamespace(agent_name="worker", egress_text="")
            with patch(
                "oli_bot.service.dispatch.prepare_dispatch_runs",
                new=AsyncMock(return_value=([run], [run])),
            ):
                assert await handler([{"agent": "worker", "task": "work"}]) == "done"
        assert dispatch.await_args.kwargs["confirm_callback"] is not None
        callback = dispatch.await_args.kwargs["confirm_callback"]
        decision = callback("write")
        if hasattr(decision, "__await__"):
            decision = await decision
        assert decision == "deny"
    finally:
        reset_active_confirm(token)


@pytest.mark.asyncio
async def test_turn_runner_fallback_lock_is_per_agent():
    class MinimalAgent:
        mode = "chat"
        backend = SimpleNamespace(model="model")
        mcp_manager = SimpleNamespace(pending_todos=[])
        generating = False

        async def process(self, messages, tools=None, confirm_callback=None):
            yield StreamChunk("done")

    first = MinimalAgent()
    second = MinimalAgent()
    for agent in (first, second):
        turn = TurnRunner(agent, [], config=AppConfig(_env_file=None))
        async for _ in turn.stream():
            pass
    assert first._turn_lock is not second._turn_lock


@pytest.mark.asyncio
async def test_question_context_is_inherited_by_child_tasks_and_reset():
    messages = [Message(role="user", content="hello")]

    class ChildAgent:
        mode = "chat"
        backend = SimpleNamespace(model="child")
        mcp_manager = SimpleNamespace(pending_todos=[])
        generating = False

        async def process(self, messages, tools=None, confirm_callback=None):
            async def child():
                return get_active_question()

            callback = await asyncio.create_task(child())
            assert callback is not None
            assert await callback([{"question": "child?"}]) == "answer"
            yield StreamChunk("done")

    child_agent = ChildAgent()
    turn = TurnRunner(child_agent, messages, config=AppConfig(_env_file=None))
    events = []
    async for event in turn.stream(
        question_callback=lambda questions: asyncio.sleep(0, result="answer")
    ):
        events.append(event)
    assert events
    assert get_active_question() is None


def test_service_and_api_imports_do_not_load_tui_libraries():
    code = (
        "import sys; import oli_bot.service.runtime; import oli_bot.api.app; "
        "assert 'textual' not in sys.modules; "
        "assert not any(name.startswith('oli_bot.screens') for name in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_service_and_api_have_no_direct_tui_imports():
    roots = [Path("oli_bot/service"), Path("oli_bot/api")]
    offenders = []
    for root in roots:
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    continue
                if any(
                    name == "textual"
                    or name.startswith("textual.")
                    or name == "rich"
                    or name.startswith("rich.")
                    or "screens" in name.split(".")
                    for name in names
                ):
                    offenders.append(f"{path}:{node.lineno}: {names}")
    assert offenders == []
