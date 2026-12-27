"""Tests for the compact tool-call group shown in the chat log."""

from textual.app import App, ComposeResult
from textual.containers import VerticalScroll

from oli_bot.chat import OliBot
from oli_bot.screens.tool_calls import ToolCallsPanel


class _PanelHost(App):
    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="chat-log")


async def test_tool_calls_group_collapses_and_counts_entries():
    app = _PanelHost()
    async with app.run_test() as pilot:
        panel = ToolCallsPanel()
        await app.query_one("#chat-log").mount(panel)
        await pilot.pause()
        assert panel.collapsed is True
        assert panel.count == 0

        panel.begin_tool_call("builtin__glob", {"pattern": "*.py"})
        assert panel.title == "(1 tool call, 1 running)"
        assert panel.count == 1

        panel.finish_tool_call("builtin__glob", "a.py")
        assert panel.title == "(1 tool call)"
        details = "\n".join(line.content for line in app.query(".tool-calls-details"))
        assert "✓" in details
        assert "builtin__glob" in details

        panel.begin_tool_call("builtin__read_file", {"file_path": "a.py"})
        panel.finish_tool_call("builtin__read_file", "Error: boom")
        assert panel.title == "(2 tool calls)"
        details = "\n".join(line.content for line in app.query(".tool-calls-details"))
        assert "✗" in details
        assert "Error: boom" not in details  # result bodies stay hidden unless DEBUG


def test_tool_results_match_oldest_pending_call_with_same_name():
    panel = ToolCallsPanel()
    first = panel.begin_tool_call("builtin__glob", {"pattern": "a"})
    second = panel.begin_tool_call("builtin__glob", {"pattern": "b"})

    finished = panel.finish_tool_call("builtin__glob", "ok")
    assert finished is first
    assert first["status"] == "done"
    assert second["status"] == "running"


def test_mark_interrupted_updates_running_entries_only():
    panel = ToolCallsPanel()
    running = panel.begin_tool_call("tool_a", {})
    done = panel.begin_tool_call("tool_b", {})
    panel.finish_tool_call("tool_b", "ok")
    panel.mark_interrupted()
    assert running["status"] == "interrupted"
    assert done["status"] == "done"
    assert "interrupted" in panel.title


def test_tool_call_markup_escapes_untrusted_unclosed_tags():
    """Regression: rich.markup.escape misses unclosed tag-like tokens (no ']'),
    so truncated args/results like ``[foo='u…`` could break Rich parsing."""
    from rich.markup import render

    panel = ToolCallsPanel()
    panel.begin_tool_call("builtin__run_command", {"command": "x=[foo='u"})
    panel.finish_tool_call(
        "builtin__run_command",
        "Error: bad [link='unterminated",
        debug=True,
    )
    # Must parse as Rich markup without raising MarkupError.
    render(panel._render_details())
    details = panel._render_details()
    assert "builtin__run_command" in details
    assert "unterminated" in details


class _FakeAgent:
    mode = "agent"
    generating = False

    def __init__(self, events):
        self._events = events

    async def process(self, *args, **kwargs):
        for event in self._events:
            yield event


class _FakeMCP:
    async def get_available_tools(self):
        return []

    def pop_warnings(self):
        return []

    async def disconnect_all(self):
        pass


class _ResponseHost(OliBot):
    """Minimal OliBot host for client-turn rendering wiring tests."""

    def __init__(self, events):
        from types import SimpleNamespace

        from textual.app import App
        from oli_bot.models import Message

        App.__init__(self)
        self.config = SimpleNamespace(
            offline_mode=False,
            dry_run=False,
            log_level="INFO",
            max_messages=100,
        )
        self.backend = SimpleNamespace(model="test-model")
        self.mcp_manager = _FakeMCP()
        self.agent = _FakeAgent(events)
        self.messages = [Message(role="system", content="sys")]
        self.total_tokens = 0
        self.tokens_estimated = False
        self.context_tokens = 0
        self.context_estimated = False
        self._turn_id = 1
        self._interrupt_requested = None
        self._response_worker = None
        self._builtin_tools = SimpleNamespace(
            set_todo_callback=lambda _cb: None,
            set_sub_todo_callback=lambda _cb: None,
            set_question_callback=lambda _cb: None,
        )
        self.agent_pool = None
        self._cwd_sensitive = False
        self._verify_offline_on_mount = False
        self._sub_tree_timer = None
        self._voice_active = False
        self._voice_stop_event = None
        self.current_session_id = ""
        self.client = None
        self.server = None
        self._client_worker = None
        self._turns = {}

    async def on_mount(self) -> None:
        pass

    def compose(self) -> ComposeResult:
        from textual.containers import VerticalScroll
        from textual.widgets import Input, ListView, Static

        from oli_bot.screens import TodoWidget

        yield Static(id="top-bar")
        with VerticalScroll(id="chat-log"):
            pass
        yield Input(id="chat-input")
        yield ListView(id="command-suggestions")
        yield Static(id="status-bar")
        yield TodoWidget(id="todo-panel")

    def update_header(self):
        pass

    def _refresh_context_tokens(self, render=True):
        pass

    def _save_session(self):
        pass

    def _role_color(self, _role):
        return "green"

    def _role_icon(self, _role):
        return "●"

    def _flat(self, content, _title):
        return content

    def _format_timestamp(self, _timestamp):
        return ""

    def update_header(self):
        pass

    def notify(self, *_args, **_kwargs):
        pass

    async def _turn_finished(self, _stream, _event):
        pass


async def test_client_turn_stream_groups_multiple_tool_calls():
    from oli_bot.client import ClientEvent
    from oli_bot.stream import TurnStream

    app = _ResponseHost([])
    async with app.run_test() as pilot:
        stream = TurnStream(app, 1, 0)
        await stream.start()
        for event in [
            ClientEvent("text_chunk", {"text": "thinking out loud"}, 1),
            ClientEvent("assistant_response", {"content": "thinking out loud"}, 1),
            ClientEvent(
                "tool_call_executing",
                {"name": "builtin__glob", "parameters": {"pattern": "*.py"}},
                1,
            ),
            ClientEvent(
                "tool_call_result", {"name": "builtin__glob", "result": "a.py"}, 1
            ),
            ClientEvent(
                "tool_call_executing",
                {"name": "builtin__glob", "parameters": {"pattern": "*.txt"}},
                1,
            ),
            ClientEvent(
                "tool_call_result", {"name": "builtin__glob", "result": "b.txt"}, 1
            ),
            ClientEvent("done", {"full_text": "thinking out loud", "activity": {}}, 1),
        ]:
            await stream.handle(event)
        await pilot.pause()
        panels = list(app.query(ToolCallsPanel))
        assert len(panels) == 1
        assert panels[0].count == 2
        assert panels[0].title == "(2 tool calls)"
        for widget in app.query("Static.message"):
            assert "builtin__glob" not in str(widget.content)
