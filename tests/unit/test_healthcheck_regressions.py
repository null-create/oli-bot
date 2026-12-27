"""Regressions from the application health check.

Each test pins one of the bugs fixed during the health-check pass so it can't
silently come back: session-id traversal, SSE tool-round duplication, WS
cumulative token totals and interrupt/clear handling, permission gating, and
backend factory/constructor correctness.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

import oli_bot.api_server as api_server
from oli_bot.agent import Agent
from oli_bot.backends import (
    HuggingFaceBackend,
    OllamaBackend,
    create_model_backend,
)
from oli_bot.config import AppConfig
from oli_bot.mcp_client import MCPClientManager
from oli_bot.models import (
    AssistantResponse,
    Done,
    Message,
    StreamChunk,
    TextChunk,
    ToolCall,
    ToolCallChunk,
    Usage,
    UsageChunk,
)
from oli_bot.sessions import ConversationStore, Session, _validate_session_id
from oli_bot.tools.manager import BuiltinToolManager
from tests.api_auth_helpers import install_test_auth


# --------------------------------------------------------------------------- #
# Session IDs must never escape the sessions directory                        #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "bad",
    [
        "../../settings",
        "../default/other",
        "a/b",
        "a\\b",
        "..",
        "",
        "x" * 200,
        "with space",
    ],
)
def test_validate_session_id_rejects_path_traversal(bad):
    with pytest.raises(ValueError):
        _validate_session_id(bad)


def test_store_rejects_traversal_session_id(tmp_path):
    store = ConversationStore(sessions_dir=tmp_path)
    with pytest.raises(ValueError):
        store.load_session("srv", "../../settings")
    with pytest.raises(ValueError):
        store.save_session("srv", "../../settings", [], "m", "p")
    with pytest.raises(ValueError):
        store.delete_session("srv", "../../settings")

    outside = tmp_path.parent / "settings.json"
    assert not outside.exists()


def test_session_api_rejects_traversal_id(tmp_path):
    store = ConversationStore(sessions_dir=tmp_path / "sessions")
    api_server.app.state.session_store = store
    client = TestClient(api_server.app, headers=install_test_auth(api_server.app))
    resp = client.get("/v1/sessions/../../settings")
    assert resp.status_code in (400, 404, 422)


# --------------------------------------------------------------------------- #
# SSE must not replay streamed tool-round text                                 #
# --------------------------------------------------------------------------- #


class _TextThenToolStub:
    """Streams text in the first round together with a tool call, then answers."""

    model = "stub-round"

    def __init__(self):
        self._calls = 0

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        self._calls += 1
        if self._calls == 1:
            yield TextChunk("round one")
            yield ToolCallChunk(
                [ToolCall(id="c1", name="builtin__echo", parameters={"x": 1})]
            )
        else:
            yield TextChunk("round two")


def _text_chunks(sse_text: str) -> list[str]:
    import json

    out = []
    for line in sse_text.splitlines():
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        payload = json.loads(line[len("data: ") :])
        choices = payload.get("choices") or []
        for choice in choices:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                out.append(delta["content"])
    return out


def test_sse_does_not_duplicate_tool_round_text():
    config = AppConfig(_env_file=None, backend="ollama", ollama_model="stub-round")
    backend = _TextThenToolStub()
    builtin = BuiltinToolManager(session=Session(workspace=None), backend=backend, config=config)
    builtin.register_tool(
        name="echo",
        description="Echo",
        parameters={"type": "object", "properties": {"x": {"type": "integer"}}},
        handler=lambda x: f"echo-{x}",
    )
    mcp = MCPClientManager(
        builtin_tools=builtin,
        offline_mode=True,
        config_path="/tmp/opencode/test-mcp-servers.json",
    )
    agent = Agent(role="root", backend=backend, mcp_manager=mcp, config=config)
    agent.set_mode("agent")
    application = api_server.app
    application.state.agent = agent
    application.state.lock = asyncio.Lock()
    application.state.config = config
    api_server._wire_todo_relay(agent)

    client = TestClient(application, headers=install_test_auth(application))
    resp = client.post(
        "/v1/chat/completions",
        json={"stream": True, "messages": [{"role": "user", "content": "go"}]},
    )
    assert resp.status_code == 200
    chunks = _text_chunks(resp.text)
    assert "".join(chunks) == "round oneround two"


# --------------------------------------------------------------------------- #
# Built-in tools must not silently approve a prompt with no callback          #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_builtin_tool_denies_without_confirm_callback(tmp_path):
    config = AppConfig(_env_file=None, backend="ollama", offline_mode=True)
    session = Session(workspace=tmp_path)
    builtin = BuiltinToolManager(session=session, backend=None, config=config)
    builtin.register_tool(
        name="write_file",
        description="Write",
        parameters={"type": "object", "properties": {"file_path": {"type": "string"}}},
        handler=lambda file_path: "wrote",
    )
    result = await builtin.call_tool(
        "write_file", {"file_path": str(tmp_path / "out.txt")}
    )
    assert result.startswith("Error: Permission prompt required")
    assert not (tmp_path / "out.txt").exists()


# --------------------------------------------------------------------------- #
# WebSocket token totals / clear binding                                       #
# --------------------------------------------------------------------------- #


class _UsageStub:
    model = "stub-usage"

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        yield TextChunk("answer")
        yield UsageChunk(Usage(prompt_tokens=5, completion_tokens=2))


def _recv_until_done(ws):
    frames = []
    while True:
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == "done":
            return frames


def _make_ws_harness(backend, tmp_path):
    config = AppConfig(_env_file=None, backend="ollama", ollama_model="stub-usage")
    session = Session(workspace=None)
    builtin = BuiltinToolManager(session=session, backend=backend, config=config)
    mcp = MCPClientManager(
        builtin_tools=builtin,
        offline_mode=True,
        config_path="/tmp/opencode/test-mcp-servers.json",
    )
    agent = Agent(role="root", backend=backend, mcp_manager=mcp, config=config)
    agent.set_mode("agent")
    application = api_server.app
    application.state.agent = agent
    application.state.lock = asyncio.Lock()
    application.state.config = config
    application.state.session_store = ConversationStore(
        sessions_dir=tmp_path / "sessions"
    )
    application.state.session_locks = {}
    api_server._wire_todo_relay(agent)
    return TestClient(application, headers=install_test_auth(application))


def test_websocket_accumulates_tokens_across_turns(tmp_path):
    client = _make_ws_harness(_UsageStub(), tmp_path)
    sid = client.post("/v1/sessions").json()["id"]

    with client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "first", "session_id": sid})
        _recv_until_done(ws)
        ws.send_json({"content": "second", "session_id": sid})
        _recv_until_done(ws)

    stored = client.get(f"/v1/sessions/{sid}").json()
    # Each turn adds 5 + 2 = 7 tokens; the previous implementation overwrote
    # the running total with just the second turn's 7.
    assert stored["total_tokens"] == 14


@pytest.mark.asyncio
async def test_ws_interrupt_while_queued_on_lock_rolls_back_and_notifies():
    """Cancellation before the global lock is acquired must still terminate."""
    from oli_bot.api.routers.ws import _run_turn

    class _Agent:
        mcp_manager = type("M", (), {"pending_todos": []})()

        async def process(self, messages, tools=None, confirm_callback=None):
            yield StreamChunk("never reached")
            yield Done(full_text="never reached")

    lock = asyncio.Lock()
    await lock.acquire()  # hold the lock so the turn must queue

    messages = [Message(role="user", content="queued")]
    frames = []

    async def send(frame):
        frames.append(frame)

    task = asyncio.create_task(
        _run_turn(
            _Agent(),
            lock,
            None,
            messages,
            None,
            "",
            0,
            0,
            False,
            lambda _: "once",
            send,
        )
    )
    await asyncio.sleep(0)  # let the task block on `async with lock`
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert messages == []
    assert [f["type"] for f in frames] == ["interrupted", "done"]
    assert frames[-1]["data"]["interrupted"] is True
    lock.release()


def test_websocket_clear_without_id_drops_previous_session_binding(tmp_path):
    client = _make_ws_harness(_UsageStub(), tmp_path)
    sid = client.post("/v1/sessions").json()["id"]

    with client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "first", "session_id": sid})
        _recv_until_done(ws)
        ws.send_json({"action": "clear"})
        assert ws.receive_json() == {"type": "cleared", "data": {}}
        # A turn after a session-less clear must not be written back into the
        # session that was just cleared.
        ws.send_json({"content": "after clear"})
        _recv_until_done(ws)

    stored = client.get(f"/v1/sessions/{sid}").json()
    contents = [m["content"] for m in stored["messages"]]
    assert "first" in contents
    assert "answer" in contents
    # The post-clear turn was not written back into the cleared session.
    assert "after clear" not in contents


# --------------------------------------------------------------------------- #
# Backend factory / constructors honour effective config                      #
# --------------------------------------------------------------------------- #


def test_factory_uses_effective_config_for_vision_and_headers():
    cfg = AppConfig(
        _env_file=None,
        openai_api_key="sk-settings",
        openai_base_url="https://settings.example.com/v1",
        openai_model="settings-model",
        openai_vision_style="bedrock",
        openai_responses_enabled=True,
        openai_optional_headers={"X-Settings": "1"},
    )
    backend = create_model_backend("", "openai", config=cfg)
    assert backend.base_url == "https://settings.example.com/v1"
    assert backend.vision_style == "bedrock"
    assert backend.responses_enabled is True
    assert backend.client.default_headers["X-Settings"] == "1"


def test_huggingface_local_url_wins_over_model_id():
    backend = HuggingFaceBackend(
        model="meta-llama/Llama-3",
        api_key="hf-test",
        base_url="http://tgi.local:8080",
    )
    assert backend.model == "meta-llama/Llama-3"
    assert backend.base_url == "http://tgi.local:8080"


def test_ollama_stream_sends_context_window():
    backend = OllamaBackend(model="llama3", base_url="http://localhost:11434")
    backend.n_ctx = 32768
    seen = {}

    async def fake_chat(**kwargs):
        seen.update(kwargs)
        yield_chunks = []

        async def gen():
            for chunk in yield_chunks:
                yield chunk

        return gen()

    backend.client.chat = fake_chat

    async def run():
        async for _ in backend.stream_generate([]):
            pass

    asyncio.run(run())
    assert seen["options"]["num_ctx"] == 32768
    assert "n_ctx" not in seen["options"]


# --------------------------------------------------------------------------- #
# Copy path must not parse literal user/assistant text as Rich markup          #
# --------------------------------------------------------------------------- #


def test_copyable_text_is_literal_for_normal_messages():
    from textual.widgets import Static

    from oli_bot.chat import OliBot

    widget = Static("body")
    widget.plain_text = "[bold]literal[/bold] and [not-a-tag]"
    assert OliBot._copyable_text(widget) == "[bold]literal[/bold] and [not-a-tag]"

    tool_widget = Static("body")
    tool_widget.plain_text = "[green]✓[/green] builtin__read_file"
    tool_widget._plain_is_markup = True
    assert OliBot._copyable_text(tool_widget) == "✓ builtin__read_file"
