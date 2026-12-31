"""Tests for /servers command parsing and session rebinding in the TUI."""

import asyncio

import pytest

from oli_bot.chat import OliBot


class _FakeClient:
    def __init__(self, servers, *, removed_session=None):
        self.servers = servers
        self.removed_session = removed_session
        self.session_id = "old-session"
        self.calls = []

    async def remove_server(self, name):
        self.calls.append(("remove", name))
        remaining = [s for s in self.servers if s["name"] != name]
        status = {"session_id": self.removed_session} if self.removed_session else {}
        return {"servers": remaining, "status": status}

    async def add_server(self, name, url):
        self.calls.append(("add", name, url))
        return {"servers": self.servers, "status": {}}

    async def set_default_server(self, name):
        self.calls.append(("default", name))
        return {"status": {"session_id": "new-default-session"}}

    async def switch_server(self, name):
        self.calls.append(("switch", name))
        return {"server": {"url": "http://two.test"}, "status": {}}

    async def set_server_model(self, name, model):
        self.calls.append(("use-model", name, model))
        return {"servers": self.servers}


def _bot(client):
    bot = object.__new__(OliBot)
    bot.client = client
    bot.servers = client.servers
    bot.current_session_id = "old-session"
    bot.status = {}
    bot.settings = {}
    bot.config = None
    bot.workspace = None
    bot.messages = []
    bot._startup_complete = True
    bot._started = []
    bot._messages = []
    bot._bound = []
    bot._start_command = lambda coro: bot._started.append(coro)
    bot._add_message = lambda role, text: bot._messages.append((role, text))
    bot._refresh_state = lambda: asyncio.sleep(0)
    bot._bind_new_session = lambda state: _bind(bot, state)
    return bot


async def _bind(bot, state):
    bot._bound.append(state)
    bot.current_session_id = state["session_id"]
    bot.client.session_id = state["session_id"]


@pytest.mark.asyncio
async def test_handle_server_command_remove_rebinds_session():
    client = _FakeClient(
        [
            {"name": "one", "url": "http://one.test", "active": False},
            {"name": "two", "url": "http://two.test", "active": True},
        ],
        removed_session="new-session",
    )
    bot = _bot(client)
    bot._handle_server_command("/servers remove two")
    assert len(bot._started) == 1
    await bot._started.pop()

    assert client.calls == [("remove", "two")]
    assert [s["name"] for s in bot.servers] == ["one"]
    assert bot._bound == [{"session_id": "new-session"}]
    assert bot.client.session_id == "new-session"
    assert any("removed" in text for _, text in bot._messages)


@pytest.mark.asyncio
async def test_handle_server_command_parsing_edges():
    client = _FakeClient([{"name": "one", "url": "http://one.test"}])
    bot = _bot(client)

    bot._handle_server_command("/servers remove")
    assert bot._started == []
    assert "Usage:" in bot._messages[-1][1]

    bot._handle_server_command("/servers add  two   http://two.test")
    assert len(bot._started) == 1
    await bot._started.pop()
    assert client.calls[-1] == ("add", "two", "http://two.test")

    bot._handle_server_command("/servers one use-model  small")
    await bot._started.pop()
    assert client.calls[-1] == ("use-model", "one", "small")

    bot._handle_server_command("/servers default two")
    await bot._started.pop()
    assert client.calls[-1] == ("default", "two")
    assert bot._bound == [{"session_id": "new-default-session"}]
