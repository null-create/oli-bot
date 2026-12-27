"""Tests for the session REST API and WebSocket session persistence.

These drive the real ``api_server`` app over ``TestClient`` with the same stub
harness as ``test_api_server.py``, but point the ``ConversationStore`` at a
temporary directory so nothing touches ``~/.config/oli/sessions``.
"""

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import oli_bot.api_server as api_server
from oli_bot.agent import Agent
from oli_bot.config import AppConfig
from oli_bot.mcp_client import MCPClientManager
from oli_bot.models import Message, TextChunk, ToolCall, ToolCallChunk
from oli_bot.sessions import ConversationStore, Session
from oli_bot.tools.manager import BuiltinToolManager
from tests.api_auth_helpers import install_test_auth


class _TextStub:
    model = "stub-text"

    def set_base_url(self, url):
        self.base_url = url

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        yield TextChunk("Hello ")
        yield TextChunk("from stub")


class _ToolStub:
    """Backend that requests one builtin tool call, then answers."""

    model = "stub-tool"

    def __init__(self):
        self._calls = 0

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        self._calls += 1
        if self._calls == 1:
            yield ToolCallChunk(
                [ToolCall(id="c1", name="builtin__echo", parameters={"x": 1})]
            )
        else:
            yield TextChunk("done after tool")


class _HistoryProbeStub:
    """Counts the messages it sees so a test can assert persisted history."""

    model = "stub-text"

    def __init__(self):
        self.seen = []

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        self.seen.append([m.role for m in messages])
        yield TextChunk(f"n={len(messages)}")


def _make_harness(backend) -> Agent:
    config = AppConfig(_env_file=None, backend="ollama", ollama_model="stub")
    session = Session(workspace=None)
    builtin = BuiltinToolManager(
        session=session,
        backend=backend,
        config=config,
    )

    def _echo(x: int) -> str:
        return f"echoed-{x}"

    builtin.register_tool(
        name="echo",
        description="Echo back the input.",
        parameters={
            "type": "object",
            "properties": {"x": {"type": "integer"}},
        },
        handler=_echo,
    )

    mcp = MCPClientManager(
        builtin_tools=builtin,
        offline_mode=True,
        config_path="/tmp/opencode/test-mcp-servers.json",
    )
    agent = Agent(
        role="root",
        backend=backend,
        mcp_manager=mcp,
        profile_name="none",
        config=config,
    )
    agent.set_mode("agent")
    agent._session = session
    return agent


class _API:
    def __init__(self, application: FastAPI, store):
        self.application = application
        self.client = TestClient(application, headers=install_test_auth(application))
        self.store = store

    def reset(self, backend) -> None:
        self.application.state.agent = _make_harness(backend)
        api_server._wire_todo_relay(self.application.state.agent)
        self.application.state.lock = asyncio.Lock()
        self.application.state.config = AppConfig(_env_file=None, backend="ollama")
        self.application.state.session_store = self.store


@pytest.fixture
def api(tmp_path):
    store = ConversationStore(sessions_dir=str(tmp_path / "sessions"))
    harness = _API(api_server.app, store)
    harness.reset(_TextStub())
    yield harness


def _recv_until_done(ws) -> list[dict]:
    frames = []
    while True:
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == "done":
            return frames


# --- REST round-trip -------------------------------------------------------- #


def test_sessions_round_trip(api):
    resp = api.client.post("/v1/sessions")
    assert resp.status_code == 200
    created = resp.json()
    assert created["id"]
    assert created["messages"] == []

    sid = created["id"]

    listed = api.client.get("/v1/sessions")
    assert listed.status_code == 200
    ids = [s["id"] for s in listed.json()["sessions"]]
    assert sid in ids

    loaded = api.client.get(f"/v1/sessions/{sid}")
    assert loaded.status_code == 200
    assert loaded.json()["id"] == sid

    renamed = api.client.put(f"/v1/sessions/{sid}", json={"name": "stub session"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "stub session"

    deleted = api.client.delete(f"/v1/sessions/{sid}")
    assert deleted.status_code == 200

    gone = api.client.get(f"/v1/sessions/{sid}")
    assert gone.status_code == 404


def test_sessions_conflicts(api):
    assert api.client.get("/v1/sessions/nope").status_code == 404
    assert api.client.put("/v1/sessions/nope", json={"name": "x"}).status_code == 404
    assert api.client.delete("/v1/sessions/nope").status_code == 404
    created = api.client.post("/v1/sessions").json()
    assert (
        api.client.put(f"/v1/sessions/{created['id']}", json={"name": "  "}).status_code
        == 422
    )


# --- WebSocket persistence -------------------------------------------------- #


def test_websocket_persists_a_turn_to_the_session(api):
    sid = api.client.post("/v1/sessions").json()["id"]
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "hi", "session_id": sid})
        frames = _recv_until_done(ws)
        assert frames[-1]["type"] == "done"
        assert "session_created" not in [f["type"] for f in frames]

    stored = api.client.get(f"/v1/sessions/{sid}").json()
    roles = [m["role"] for m in stored["messages"]]
    assert roles == ["user", "assistant"]
    assert stored["messages"][0]["content"] == "hi"
    assert stored["messages"][1]["content"] == "Hello from stub"


def test_websocket_recreates_missing_session(api):
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "hi", "session_id": "nope"})
        frames = _recv_until_done(ws)
        created = [f for f in frames if f["type"] == "session_created"]
        assert len(created) == 1
        new_id = created[0]["data"]["session"]["id"]
        assert new_id != "nope"

    stored = api.client.get(f"/v1/sessions/{new_id}").json()
    assert [m["role"] for m in stored["messages"]] == ["user", "assistant"]


def test_websocket_stateful_history_over_session(api):
    probe = _HistoryProbeStub()
    api.reset(probe)
    sid = api.client.post("/v1/sessions").json()["id"]
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "first", "session_id": sid})
        _recv_until_done(ws)
        ws.send_json({"content": "second", "session_id": sid})
        _recv_until_done(ws)

    # Each turn sees the full accumulated history from the persisted file:
    # turn 2 sees system header + user(first) + assistant + user(second).
    assert probe.seen[1][-2:] == ["assistant", "user"]
    assert probe.seen[1][-1] == "user"

    stored = api.client.get(f"/v1/sessions/{sid}").json()
    contents = [m["content"] for m in stored["messages"]]
    assert contents == ["first", "n=2", "second", "n=4"]


def test_websocket_clear_wipes_persisted_session(api):
    sid = api.client.post("/v1/sessions").json()["id"]
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "hi", "session_id": sid})
        _recv_until_done(ws)
        ws.send_json({"action": "clear", "session_id": sid})
        assert ws.receive_json()["type"] == "cleared"

    stored = api.client.get(f"/v1/sessions/{sid}").json()
    assert stored["messages"] == []


def test_rest_command_after_socket_turn_does_not_save_stale_history(api, tmp_path):
    api.application.state.agent.mcp_manager.config_path = str(
        tmp_path / "isolated-mcp.json"
    )
    api.application.state.agent.mcp_manager.servers.clear()
    sid = api.client.post("/v1/sessions").json()["id"]
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "persisted", "session_id": sid})
        assert _recv_until_done(ws)[-1]["type"] == "done"

        # A server switch saves the old namespace before creating a session in
        # the new one. It must see socket history, not the facade's initial [].
        operations = api.application.state.operations
        operations.upstream_manager.add_server("default", "http://127.0.0.1:1")
        operations.upstream_manager.add_server("other", "http://127.0.0.1:2")
        response = api.client.put(
            "/v1/servers/other/switch", headers={"X-Oli-Session-ID": sid}
        )
        assert response.status_code == 200

    stored = api.store.load_session("default", sid)
    assert stored is not None
    contents = [message["content"] for message in stored["messages"]]
    assert "persisted" in contents
    assert "Hello from stub" in contents


def test_scoped_rest_mutation_does_not_overwrite_another_socket_session(api):
    first = api.client.post("/v1/sessions").json()["id"]
    second = api.client.post("/v1/sessions").json()["id"]
    with (
        api.client.websocket_connect("/v1/chat") as first_ws,
        api.client.websocket_connect("/v1/chat") as second_ws,
    ):
        assert first_ws.receive_json()["type"] == "connected"
        assert second_ws.receive_json()["type"] == "connected"
        first_ws.send_json({"content": "first only", "session_id": first})
        assert _recv_until_done(first_ws)[-1]["type"] == "done"
        second_ws.send_json({"content": "second only", "session_id": second})
        assert _recv_until_done(second_ws)[-1]["type"] == "done"

        # This command is scoped to the second client. It must not copy the
        # second history into the app facade and later save it over the first.
        response = api.client.put(
            "/v1/mode",
            json={"mode": "ask"},
            headers={"X-Oli-Session-ID": second},
        )
        assert response.status_code == 200
        first_ws.send_json({"content": "first again", "session_id": first})
        assert _recv_until_done(first_ws)[-1]["type"] == "done"

    first_data = api.store.load_session("default", first)
    second_data = api.store.load_session("default", second)
    assert [m["content"] for m in first_data["messages"] if m["role"] == "user"] == [
        "first only",
        "first again",
    ]
    assert [m["content"] for m in second_data["messages"] if m["role"] == "user"] == [
        "second only"
    ]


def test_done_frame_follows_session_persistence(api):
    sid = api.client.post("/v1/sessions").json()["id"]
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "save before done", "session_id": sid})
        while True:
            frame = ws.receive_json()
            if frame["type"] != "done":
                continue
            stored = api.client.get(f"/v1/sessions/{sid}").json()
            assert [m["content"] for m in stored["messages"]] == [
                "save before done",
                "Hello from stub",
            ]
            break


def test_websocket_load_action_rebinds_without_erasing_history(api):
    first = api.client.post("/v1/sessions").json()["id"]
    second = api.client.post("/v1/sessions").json()["id"]
    api.store.save_session(
        "default",
        second,
        [Message(role="user", content="second history")],
        "stub",
        "none",
    )
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "first turn", "session_id": first})
        assert _recv_until_done(ws)[-1]["type"] == "done"
        ws.send_json({"action": "load", "session_id": second})
        assert ws.receive_json() == {
            "type": "loaded",
            "data": {"session_id": second},
        }
        ws.send_json({"content": "next", "session_id": second})
        assert _recv_until_done(ws)[-1]["type"] == "done"

    first_data = api.store.load_session("default", first)
    second_data = api.store.load_session("default", second)
    assert [m["content"] for m in first_data["messages"]] == [
        "first turn",
        "Hello from stub",
    ]
    assert [m["content"] for m in second_data["messages"]] == [
        "second history",
        "next",
        "Hello from stub",
    ]


def test_websocket_persists_turn_activity(api):
    """A tool turn stores its activity so the browser can rebuild the view."""
    api.reset(_ToolStub())
    sid = api.client.post("/v1/sessions").json()["id"]
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "use the tool", "session_id": sid})
        frames = _recv_until_done(ws)
        assert frames[-1]["type"] == "done"

    stored = api.client.get(f"/v1/sessions/{sid}").json()
    assistant = [m for m in stored["messages"] if m["role"] == "assistant"]
    assert assistant, "expected an assistant message"
    activity = assistant[-1].get("activity")
    assert activity is not None
    assert len(activity["tool_calls"]) == 1
    call = activity["tool_calls"][0]
    assert call["name"] == "builtin__echo"
    assert call["parameters"] == {"x": 1}
    assert call["result"] == "echoed-1"
    assert call["elapsed"] >= 0
    assert activity["elapsed"] >= 0


def test_websocket_activity_does_not_pollute_the_model_payload(api):
    """The stored activity must never be replayed to the model."""
    api.reset(_ToolStub())
    sid = api.client.post("/v1/sessions").json()["id"]
    with api.client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "first", "session_id": sid})
        _recv_until_done(ws)
        ws.send_json({"content": "second", "session_id": sid})
        _recv_until_done(ws)

    stored = api.client.get(f"/v1/sessions/{sid}").json()
    assert all(
        "activity" not in m or m["role"] == "assistant" for m in stored["messages"]
    )
    # The second turn's replayed history must not contain the activity blob.
    replayed = json.dumps([m for m in stored["messages"] if m["role"] == "user"])
    assert "tool_calls" not in replayed
