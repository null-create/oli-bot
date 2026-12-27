"""Tests for client-turn Ctrl+I rollback guards and key bindings."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Input

from oli_bot.chat import OliBot
from oli_bot.client import ClientEvent
from oli_bot.models import Message


def _bot(messages, *, turn_id, user_index, user_text):
    bot = object.__new__(OliBot)
    bot.messages = messages
    bot._turn_id = turn_id
    bot._turn_user_index = user_index
    bot._turn_user_text = user_text
    calls: list[str] = []
    bot._refresh_context_tokens = lambda: calls.append("refresh")
    bot._save_session = lambda: calls.append("save")
    return bot, calls


def test_rollback_removes_interrupted_turn_without_local_save():
    bot, calls = _bot(
        [
            Message(role="system", content="sys"),
            Message(role="user", content="keep"),
            Message(role="assistant", content="ok"),
            Message(role="user", content="interrupt me"),
        ],
        turn_id=3,
        user_index=3,
        user_text="interrupt me",
    )
    assert bot._rollback_interrupted_turn(3) is True
    assert [m.content for m in bot.messages] == ["sys", "keep", "ok"]
    assert calls == []  # the server owns persistence and token refresh


def test_rollback_ignores_stale_turn_id():
    """A newer turn started before the old worker noticed the cancel."""
    bot, calls = _bot(
        [Message(role="user", content="new prompt")],
        turn_id=4,
        user_index=0,
        user_text="new prompt",
    )
    assert bot._rollback_interrupted_turn(3) is False
    assert [m.content for m in bot.messages] == ["new prompt"]
    assert calls == []


def test_rollback_ignores_replaced_message_at_same_index():
    bot, calls = _bot(
        [Message(role="user", content="different")],
        turn_id=1,
        user_index=0,
        user_text="original",
    )
    assert bot._rollback_interrupted_turn(1) is False
    assert [m.content for m in bot.messages] == ["different"]
    assert calls == []


def test_rollback_ignores_out_of_range_index():
    bot, calls = _bot([], turn_id=1, user_index=5, user_text="gone")
    assert bot._rollback_interrupted_turn(1) is False
    assert calls == []


def test_response_active_reads_client_turn_state():
    bot = object.__new__(OliBot)
    bot._active_client_turn = None
    bot._turns = {}
    bot._outgoing = type("_Queue", (), {"empty": lambda self: True})()
    assert bot._response_active() is False

    bot._active_client_turn = 3
    assert bot._response_active() is True

    bot._active_client_turn = None
    bot._turns = {3: object()}
    assert bot._response_active() is True

    bot._turns = {}
    bot._outgoing = type("_Queue", (), {"empty": lambda self: False})()
    assert bot._response_active() is True


@pytest.mark.asyncio
async def test_interrupt_during_send_is_deferred_until_turn_id_exists():
    bot = object.__new__(OliBot)
    send_started = asyncio.Event()
    finish_send = asyncio.Event()

    async def send(*_args, **_kwargs):
        send_started.set()
        await finish_send.wait()
        return 9

    bot.client = SimpleNamespace(send=send, interrupt=AsyncMock())
    bot._sending_turn = False
    bot._interrupt_while_sending = False
    bot._active_client_turn = None
    bot._turn_owners = {}
    bot._turns = {}
    bot.current_session_id = "session"
    bot.total_tokens = 0
    bot._add_message = lambda *_args: None
    bot.query_one = lambda *_args: SimpleNamespace(disabled=False)

    async def begin():
        await bot._begin_turn({"owner": 1, "text": "hello"})

    # Replace only the renderer; the production send/deferred-interrupt path
    # remains under test.
    class Stream:
        def __init__(self, _app, _turn_id, _tokens):
            self.interrupted = False

        async def start(self):
            return None

        def mark_interrupted(self):
            self.interrupted = True

    import oli_bot.chat as chat_module

    original = chat_module.TurnStream
    chat_module.TurnStream = Stream
    try:
        task = asyncio.create_task(begin())
        await asyncio.wait_for(send_started.wait(), timeout=2)
        bot._sending_turn = True
        bot._interrupt_while_sending = True
        finish_send.set()
        await asyncio.wait_for(task, timeout=2)
        assert bot._active_client_turn == 9
        assert bot._turns[9].interrupted is True
        bot.client.interrupt.assert_awaited_once()
    finally:
        chat_module.TurnStream = original


@pytest.mark.asyncio
async def test_control_error_with_stale_turn_id_wakes_waiter():
    bot = object.__new__(OliBot)
    loop = asyncio.get_running_loop()
    waiter = loop.create_future()
    bot._control_waiters = {"load": [waiter]}
    bot._control_action_active = True
    bot._turns = {4: object()}
    bot.current_session_id = "old"
    bot.client = None
    await bot._dispatch_client_event(
        ClientEvent("error", {"message": "Cannot load"}, 4)
    )
    with pytest.raises(Exception, match="Cannot load"):
        await waiter
    assert bot._control_waiters["load"] == []


def test_disconnect_restores_pending_prompt_and_reenables_input():
    bot = object.__new__(OliBot)
    bot._control_waiters = {}
    bot._turns = {}
    bot._turn_owners = {1: 1}
    bot._active_client_turn = 1
    bot._sending_turn = True
    bot._turn_user_text = "restore me"
    bot.is_mounted = True
    chat_input = SimpleNamespace(disabled=True, value="", focused=False)

    def focus():
        chat_input.focused = True

    chat_input.focus = focus
    bot.query_one = lambda *_args: chat_input
    bot._fail_active_turns("disconnected")
    assert chat_input.disabled is False
    assert chat_input.value == "restore me"
    assert chat_input.focused is True
    assert bot._active_client_turn is None
    assert bot._sending_turn is False


def test_bindings_use_ctrl_c_for_copy_not_ctrl_y():
    merged = {
        key: [binding.action for binding in bindings]
        for key, bindings in OliBot._merged_bindings.key_to_bindings.items()
    }
    assert merged["ctrl+c"] == ["copy_last_message"]
    assert "ctrl+y" not in merged


class _KeyEvent:
    def __init__(self, key: str) -> None:
        self.key = key
        self.stopped = False
        self.default_prevented = False

    def stop(self) -> None:
        self.stopped = True

    def prevent_default(self) -> None:
        self.default_prevented = True


def test_on_key_interrupts_on_ctrl_i_or_legacy_tab():
    bot = object.__new__(OliBot)
    bot._command_matches = []
    bot._response_active = lambda: True
    calls: list[str] = []
    bot.action_interrupt = lambda: calls.append("interrupt")

    event = _KeyEvent("escape")
    bot.on_key(event)
    assert calls == []
    assert not event.stopped and not event.default_prevented

    # Kitty-protocol terminals send "ctrl+i"; legacy terminals send "tab".
    for key in ("ctrl+i", "tab"):
        calls.clear()
        event = _KeyEvent(key)
        bot.on_key(event)
        assert calls == ["interrupt"]
        assert event.stopped and event.default_prevented


def test_on_key_ignores_legacy_tab_when_idle():
    bot = object.__new__(OliBot)
    bot._command_matches = []
    bot._response_active = lambda: False
    calls: list[str] = []
    bot.action_interrupt = lambda: calls.append("interrupt")

    event = _KeyEvent("tab")
    bot.on_key(event)
    assert calls == []
    assert not event.stopped and not event.default_prevented


class _Suggestions:
    def __init__(self) -> None:
        self.index = 0


def test_on_key_keeps_tab_for_autocomplete():
    bot = object.__new__(OliBot)
    bot._command_matches = ["/model"]
    bot._suggestion_index = 0
    bot._response_active = lambda: True
    interrupted: list[str] = []
    bot.action_interrupt = lambda: interrupted.append("interrupt")
    accepted: list[str] = []
    bot._accept_command_suggestion = lambda cmd: accepted.append(cmd)
    bot.query_one = lambda selector, cls=None: _Suggestions()

    event = _KeyEvent("tab")
    bot.on_key(event)
    assert interrupted == []
    assert accepted == ["/model"]
    assert event.stopped and event.default_prevented


class _CopyHost(App):
    BINDINGS = [b for b in OliBot.BINDINGS if b[0] == "ctrl+c"]

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def compose(self) -> ComposeResult:
        yield Input(id="chat-input")

    def action_copy_last_message(self) -> None:
        self.calls.append("copy")


async def test_ctrl_c_binding_copies_last_message_with_input_focused():
    app = _CopyHost()
    async with app.run_test() as pilot:
        app.query_one("#chat-input").focus()
        await pilot.press("ctrl+c")
        assert app.calls == ["copy"]
