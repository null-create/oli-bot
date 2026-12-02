"""Tests for the TUI Ctrl+I interrupt rollback logic.

The full Textual interaction is exercised manually; these tests pin the
rollback guard, the "is a response active?" check, and the key bindings, which
are the parts a mistake would silently corrupt history or override.
"""

from textual.app import App, ComposeResult
from textual.widgets import Input

from oli_bot.chat import OliBot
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


def test_rollback_removes_interrupted_turn_and_persists():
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
    assert calls == ["refresh", "save"]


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


def test_response_active_reads_worker_and_agent_flag():
    bot = object.__new__(OliBot)
    bot._response_worker = None
    bot.agent = type("_Agent", (), {"_generating": False})()
    assert bot._response_active() is False

    bot._response_worker = type("_Worker", (), {"is_finished": False})()
    assert bot._response_active() is True

    bot._response_worker = type("_Worker", (), {"is_finished": True})()
    assert bot._response_active() is False

    bot.agent._generating = True
    assert bot._response_active() is True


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
