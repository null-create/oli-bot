"""Client-frame rendering and sub-agent reduction tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from oli_bot.client import ClientEvent
from oli_bot.models import StreamChunk, SubAgentRun, ThinkingChunk, ToolCallExecuting
from oli_bot.stream import (
    SubAgentFrameReducer,
    TurnStream,
    at_bottom,
    client_event_to_model,
    make_todo_state,
)


def test_inner_frames_convert_to_detail_view_events():
    assert client_event_to_model(
        ClientEvent("text_chunk", {"text": "hello", "task_id": "t"})
    ) == StreamChunk("hello")
    assert client_event_to_model(
        ClientEvent("thinking", {"text": "why"})
    ) == ThinkingChunk("why")
    assert client_event_to_model(
        ClientEvent("tool_call_executing", {"name": "tool", "parameters": {"x": 1}})
    ) == ToolCallExecuting("tool", {"x": 1})
    assert client_event_to_model(ClientEvent("todo", {"todos": []})) is None


def test_sub_agent_frames_rebuild_run_and_safe_projection():
    reducer = SubAgentFrameReducer()
    started = reducer.handle(
        ClientEvent(
            "sub_agent_started",
            {
                "task_id": "task-1",
                "agent_name": "researcher",
                "pool_name": "default",
                "task": "investigate",
                "data_sensitivity": "restricted",
                "egress": "local-only",
            },
        )
    )
    assert isinstance(started, SubAgentRun)
    assert started.task == "investigate"
    assert started.status == "running"

    reducer.handle(
        ClientEvent("text_chunk", {"text": "safe receipt", "task_id": "task-1"})
    )
    reducer.handle(
        ClientEvent(
            "todo",
            {
                "task_id": "task-1",
                "todos": [{"content": "safe", "status": "done"}],
            },
        )
    )
    completed = reducer.handle(
        ClientEvent(
            "sub_agent_completed",
            {
                "task_id": "task-1",
                "status": "done",
                "full_text": "receipt only",
                "todos": [{"content": "safe", "status": "done"}],
                "data_sensitivity": "restricted",
                "egress": "local-only",
                "egress_withheld": True,
                "redactions": {"paths": 2},
            },
        )
    )
    assert completed is started
    assert completed.full_text == "receipt only"
    assert completed.raw_full_text == ""
    assert completed.egress_withheld is True
    assert completed.redactions == {"paths": 2}
    assert completed.events == [StreamChunk("safe receipt")]


def test_unrestricted_completion_keeps_detail_text():
    reducer = SubAgentFrameReducer()
    reducer.handle(
        ClientEvent(
            "sub_agent_started",
            {"task_id": "t", "agent_name": "a", "egress": "unrestricted"},
        )
    )
    run = reducer.handle(
        ClientEvent(
            "sub_agent_completed",
            {
                "task_id": "t",
                "status": "done",
                "full_text": "full detail",
                "egress": "unrestricted",
            },
        )
    )
    assert run.raw_full_text == "full detail"


def test_todo_frame_builds_widget_counts_without_tool_manager():
    state = make_todo_state(
        [
            {"content": "a", "status": "pending", "priority": "high"},
            {"content": "b", "status": "in_progress"},
            {"content": "c", "status": "completed"},
            {"content": "d", "status": "cancelled"},
        ]
    )
    assert state.total_count == 4
    assert state.pending_count == 1
    assert state.in_progress_count == 1
    assert state.completed_count == 1
    assert state.cancelled_count == 1


def test_at_bottom_uses_scroll_metrics_and_handles_test_hosts():
    assert at_bottom(
        SimpleNamespace(scroll_offset=SimpleNamespace(y=8), max_scroll_y=10)
    )
    assert not at_bottom(
        SimpleNamespace(scroll_offset=SimpleNamespace(y=2), max_scroll_y=10)
    )
    assert at_bottom(object())


class _Timer:
    def __init__(self, callback):
        self.callback = callback
        self.stopped = False

    def stop(self):
        self.stopped = True


class _Input:
    disabled = False


class _Log:
    def __init__(self):
        self.scroll_offset = SimpleNamespace(y=0)
        self.max_scroll_y = 0
        self.mounted = []
        self.scroll_calls = 0

    async def mount(self, widget):
        self.mounted.append(widget)

    def scroll_end(self, animate=False):
        self.scroll_calls += 1


class _App:
    def __init__(self):
        self.log = _Log()
        self.input = _Input()
        self.config = SimpleNamespace(log_level="INFO")
        self.context_tokens = 0
        self.context_estimated = False
        self.total_tokens = 0
        self.tokens_estimated = False
        self.timers = []
        self.finished = []

    def query_one(self, selector):
        return self.log if selector == "#chat-log" else self.input

    def set_interval(self, _seconds, callback):
        timer = _Timer(callback)
        self.timers.append(timer)
        return timer

    def set_timer(self, _seconds, callback):
        timer = _Timer(callback)
        self.timers.append(timer)
        return timer

    def _role_color(self, _role):
        return "green"

    def _role_icon(self, _role):
        return "●"

    def _format_timestamp(self, _timestamp):
        return ""

    def _flat(self, content, title):
        return content

    def update_header(self):
        pass

    def notify(self, *_args, **_kwargs):
        pass

    def _add_message(self, *_args, **_kwargs):
        pass

    async def _turn_finished(self, stream, event):
        self.finished.append((stream, event))


@pytest.mark.asyncio
async def test_text_chunks_batch_until_flush_and_done_flushes():
    app = _App()
    stream = TurnStream(app, 1, 0)
    await stream.start()
    await stream.handle(ClientEvent("text_chunk", {"text": "hello"}, 1))
    await stream.handle(ClientEvent("text_chunk", {"text": " world"}, 1))
    assert stream.full_response == "hello world"
    assert stream._response_dirty is True
    render_timer = stream._render_timer
    assert render_timer is not None

    stream.flush()
    assert stream._response_dirty is False
    assert render_timer.stopped is True

    await stream.handle(ClientEvent("done", {"full_text": "hello world"}, 1))
    assert stream.done is True
    assert app.input.disabled is False
    assert app.finished[0][0] is stream


@pytest.mark.asyncio
async def test_interrupted_turn_ignores_late_content_but_accepts_done():
    app = _App()
    stream = TurnStream(app, 2, 0)
    await stream.start()
    await stream.handle(ClientEvent("text_chunk", {"text": "partial"}, 2))
    stream.interrupted = True
    await stream.handle(ClientEvent("text_chunk", {"text": " late"}, 2))
    await stream.handle(ClientEvent("thinking", {"text": "late"}, 2))
    assert stream.full_response == "partial"
    assert stream.think_text == ""
    await stream.handle(
        ClientEvent("done", {"full_text": "partial", "interrupted": True}, 2)
    )
    assert stream.done is True


@pytest.mark.asyncio
async def test_tool_frames_share_one_panel():
    app = _App()
    stream = TurnStream(app, 3, 0)
    await stream.start()
    await stream.handle(
        ClientEvent(
            "tool_call_executing",
            {"name": "builtin__glob", "parameters": {"pattern": "*.py"}},
            3,
        )
    )
    await stream.handle(
        ClientEvent("tool_call_result", {"name": "builtin__glob", "result": "a.py"}, 3)
    )
    await stream.handle(
        ClientEvent(
            "tool_call_executing",
            {"name": "builtin__glob", "parameters": {"pattern": "*.txt"}},
            3,
        )
    )
    await stream.handle(
        ClientEvent("tool_call_result", {"name": "builtin__glob", "result": "b.txt"}, 3)
    )
    assert stream.tool_calls_widget.count == 2
    assert stream.tool_calls_widget.title == "(2 tool calls)"
    stream.close()
