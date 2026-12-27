"""Textual rendering for typed client frames.

This module contains no agent/runtime construction.  The app owns one client
event loop and gives each turn a :class:`TurnStream`; sub-agent frames are
reduced into the shared ``SubAgentRun`` view model by
:class:`SubAgentFrameReducer`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from rich.markdown import Markdown
from rich.text import Text as RichText
from textual.widgets import Collapsible, Static

from .client import ClientEvent
from .models import (
    AssistantResponse,
    Done,
    Error,
    StreamChunk,
    SubAgentRun,
    ThinkingChunk,
    TokenCount,
    TodoItem,
    TodoListState,
    ToolCallExecuting,
    ToolCallResult,
    Usage,
    UsageEvent,
)
from .screens.tool_calls import ToolCallsPanel

logger = logging.getLogger(__name__)

RENDER_INTERVAL = 0.075


def at_bottom(scroll: Any, tolerance: int = 2) -> bool:
    """Return whether a vertical scroll container is already near its end."""
    try:
        return scroll.scroll_offset.y >= scroll.max_scroll_y - tolerance
    except (AttributeError, TypeError, ValueError):
        # Test hosts and not-yet-laid-out widgets have no meaningful scroll
        # metrics. Preserve the traditional behavior in that case.
        return True


def scroll_if_needed(scroll: Any, was_at_bottom: bool) -> None:
    if was_at_bottom:
        scroll.scroll_end(animate=False)


def make_todo_state(todos: list[dict]) -> TodoListState:
    """Build the widget's view model directly from a client todo frame."""
    items = [
        TodoItem(
            content=str(todo.get("content", "")),
            status=str(todo.get("status", "pending")),
            priority=str(todo.get("priority", "medium")),
        )
        for todo in todos
    ]
    return TodoListState(
        items=items,
        total_count=len(items),
        pending_count=sum(item.status == "pending" for item in items),
        in_progress_count=sum(item.status == "in_progress" for item in items),
        completed_count=sum(item.status == "completed" for item in items),
        cancelled_count=sum(item.status == "cancelled" for item in items),
    )


def client_event_to_model(event: ClientEvent) -> Any | None:
    """Convert an inner sub-agent frame to the detail view's event types."""
    data = event.data
    if event.type == "text_chunk":
        return StreamChunk(str(data.get("text", "")))
    if event.type == "thinking":
        return ThinkingChunk(str(data.get("text", "")))
    if event.type == "tool_call_executing":
        return ToolCallExecuting(
            str(data.get("name", "")), dict(data.get("parameters") or {})
        )
    if event.type == "tool_call_result":
        return ToolCallResult(str(data.get("name", "")), str(data.get("result", "")))
    if event.type == "assistant_response":
        return AssistantResponse(str(data.get("content", "")))
    if event.type == "error":
        return Error(str(data.get("message", "")))
    if event.type == "token_count":
        return TokenCount(
            prompt_tokens=int(data.get("prompt_tokens", 0)),
            completion_tokens=int(data.get("completion_tokens", 0)),
            total_tokens=int(data.get("total_tokens", 0)),
            estimated=bool(data.get("estimated", False)),
            phase=str(data.get("phase", "")),
        )
    if event.type == "usage":
        return UsageEvent(
            Usage(
                prompt_tokens=int(data.get("prompt_tokens", 0)),
                completion_tokens=int(data.get("completion_tokens", 0)),
                estimated=bool(data.get("estimated", False)),
            )
        )
    if event.type == "done":
        return Done(
            full_text=str(data.get("full_text", "")),
            activity=data.get("activity"),
        )
    return None


class SubAgentFrameReducer:
    """Rebuild sub-agent run view models exclusively from client frames."""

    def __init__(self) -> None:
        self.runs: list[SubAgentRun] = []

    def clear(self) -> None:
        self.runs.clear()

    def _get(self, task_id: str, agent_name: str = "") -> SubAgentRun:
        run = next((item for item in self.runs if item.task_id == task_id), None)
        if run is None:
            run = SubAgentRun(
                task_id=task_id,
                agent_name=agent_name or "sub-agent",
                task="",
            )
            self.runs.append(run)
        elif agent_name:
            run.agent_name = agent_name
        return run

    def handle(self, event: ClientEvent) -> SubAgentRun | None:
        data = event.data
        task_id = str(data.get("task_id") or "")
        if not task_id:
            return None
        agent_name = str(data.get("agent_name") or "")
        run = self._get(task_id, agent_name)

        if event.type == "sub_agent_started":
            run.pool_name = str(data.get("pool_name") or "default")
            run.task = str(data.get("task") or "")
            run.data_sensitivity = str(data.get("data_sensitivity") or "public")
            run.egress = str(data.get("egress") or "unrestricted")
            run.task_sensitivity = run.data_sensitivity
            run.status = "running"
            run.started_at = datetime.now(timezone.utc).isoformat()
            return run
        if event.type == "sub_agent_progress":
            run.activity = str(data.get("activity") or "")
            run.status = str(data.get("status") or run.status)
            return run
        if event.type == "sub_agent_completed":
            run.status = str(data.get("status") or "done")
            run.full_text = str(data.get("full_text") or "")
            run.todos = list(data.get("todos") or [])
            run.data_sensitivity = str(data.get("data_sensitivity") or "public")
            run.egress = str(data.get("egress") or "unrestricted")
            run.egress_withheld = bool(data.get("egress_withheld", False))
            run.redactions = dict(data.get("redactions") or {})
            run.egress_text = run.full_text
            # Restricted runs intentionally expose only their safe projection.
            run.raw_full_text = run.full_text if run.egress == "unrestricted" else ""
            run.activity = "complete" if run.status == "done" else "error"
            return run
        if event.type == "todo":
            run.todos = list(data.get("todos") or [])
            run.data_sensitivity = str(data.get("data_sensitivity") or "public")
            run.egress = str(data.get("egress") or "unrestricted")
            return run

        model_event = client_event_to_model(event)
        if model_event is not None:
            run.events.append(model_event)
            if isinstance(model_event, StreamChunk):
                run.activity = "streaming"
            elif isinstance(model_event, ThinkingChunk):
                run.activity = "thinking"
            elif isinstance(model_event, ToolCallExecuting):
                run.activity = f"running {model_event.name}"
            elif isinstance(model_event, ToolCallResult):
                run.activity = f"finished {model_event.name}"
            elif isinstance(model_event, Error):
                run.activity = "error"
        return run


class TurnStream:
    """Render one client turn, batching Markdown work at ~75 ms intervals."""

    SPINNER_CHARS = ("o o", "- o", "- -", "o -")
    ICON_SUCCESS = "\\[^_^]"
    ICON_ERROR = "\\[x_x]"
    ICON_EMPTY = "\\[-_-]"

    def __init__(self, app: Any, turn_id: int, prior_total_tokens: int) -> None:
        self.app = app
        self.turn_id = turn_id
        self.prior_total_tokens = prior_total_tokens
        self.chat_log = app.query_one("#chat-log")
        self.input_widget = app.query_one("#chat-input")
        self.msg_widget: Static | None = None
        self.full_response = ""
        self.assistant_ts: str | None = None
        self.think_widget: Collapsible | None = None
        self.think_inner: Static | None = None
        self.think_text = ""
        self.tool_calls_widget: ToolCallsPanel | None = None
        self.had_error = False
        self.interrupted = False
        self.done = False
        self._assistant_response_shown = False
        self._response_dirty = False
        self._think_dirty = False
        self._render_timer = None
        self._spinner_widget: Static | None = None
        self._spinner_timer = None
        self._spinner_index = 0

    async def start(self) -> None:
        self.input_widget.disabled = True
        await self._start_spinner()

    async def _start_spinner(self) -> None:
        if self._spinner_timer is not None or self.done:
            return
        stick = at_bottom(self.chat_log)
        widget = Static(f"[dim]\\[{self.SPINNER_CHARS[0]}][/dim]", classes="message")
        await self.chat_log.mount(widget)
        scroll_if_needed(self.chat_log, stick)

        def spin() -> None:
            self._spinner_index = (self._spinner_index + 1) % len(self.SPINNER_CHARS)
            try:
                widget.update(
                    f"[dim]\\[{self.SPINNER_CHARS[self._spinner_index]}][/dim]"
                )
            except Exception:
                logger.debug("Spinner update failed", exc_info=True)

        self._spinner_widget = widget
        self._spinner_timer = self.app.set_interval(0.3, spin)

    def _stop_spinner(self) -> None:
        if self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None
        if self._spinner_widget is not None:
            try:
                self._spinner_widget.remove()
            except Exception:
                logger.debug("Spinner remove failed", exc_info=True)
            self._spinner_widget = None

    def _schedule_render(self) -> None:
        if self._render_timer is None and not self.done:
            self._render_timer = self.app.set_timer(RENDER_INTERVAL, self.flush)

    def flush(self) -> None:
        """Flush pending Markdown once; also called synchronously on done."""
        if self._render_timer is not None:
            self._render_timer.stop()
            self._render_timer = None
        stick = at_bottom(self.chat_log)
        if self._think_dirty:
            self._render_thinking()
            self._think_dirty = False
        if self._response_dirty:
            self._render_response()
            self._response_dirty = False
        scroll_if_needed(self.chat_log, stick)

    def _render_thinking(self) -> None:
        if self.think_inner is None:
            return
        try:
            try:
                rendered = Markdown(self.think_text)
            except Exception:
                rendered = RichText(self.think_text)
            self.think_inner.update(rendered)
        except Exception:
            logger.warning("Failed to update thinking panel", exc_info=True)

    def _response_title(self, interrupted: bool = False) -> str:
        color = self.app._role_color("Assistant")
        suffix = " (interrupted)" if interrupted else ""
        title = (
            f"[{color}]{self.app._role_icon('Assistant')} Assistant "
            f"{self.ICON_SUCCESS}{suffix}[/{color}]"
        )
        timestamp = self.app._format_timestamp(self.assistant_ts)
        if timestamp:
            title += f" [dim]· {timestamp}[/dim]"
        return title

    def _render_response(self) -> None:
        if self.msg_widget is None:
            return
        try:
            try:
                rendered = Markdown(self.full_response)
            except Exception:
                rendered = RichText(self.full_response)
            self.msg_widget.update(
                self.app._flat(rendered, self._response_title(self.interrupted))
            )
            self.msg_widget.plain_text = self.full_response
        except Exception:
            logger.warning("Failed to update streaming response", exc_info=True)

    async def _mount(self, widget: Any) -> None:
        stick = at_bottom(self.chat_log)
        await self.chat_log.mount(widget)
        scroll_if_needed(self.chat_log, stick)

    async def handle(self, event: ClientEvent) -> None:
        if self.done:
            return
        if self.interrupted and event.type not in ("interrupted", "done"):
            return

        if event.type == "text_chunk":
            self._stop_spinner()
            self._assistant_response_shown = False
            if self.think_widget is not None:
                self.think_widget.title = "💭 Thinking"
                self.think_widget.collapsed = True
            if self.msg_widget is None:
                self.msg_widget = Static(classes="message")
                self.msg_widget.plain_text = ""
                self.assistant_ts = datetime.now(timezone.utc).isoformat()
                await self._mount(self.msg_widget)
            self.full_response += str(event.data.get("text", ""))
            self.msg_widget.plain_text = self.full_response
            self._response_dirty = True
            self._schedule_render()
            return

        if event.type == "thinking":
            self._stop_spinner()
            if self.think_widget is None:
                self.think_inner = Static(classes="message")
                self.think_widget = Collapsible(
                    self.think_inner,
                    title="💭 Thinking...",
                    collapsed=True,
                    classes="message",
                )
                await self._mount(self.think_widget)
            self.think_text += str(event.data.get("text", ""))
            self._think_dirty = True
            self._schedule_render()
            return

        if event.type == "tool_call_executing":
            self._stop_spinner()
            self.flush()
            if self.tool_calls_widget is None:
                self.tool_calls_widget = ToolCallsPanel()
                await self._mount(self.tool_calls_widget)
            self.tool_calls_widget.begin_tool_call(
                str(event.data.get("name", "")),
                dict(event.data.get("parameters") or {}),
            )
            stick = at_bottom(self.chat_log)
            scroll_if_needed(self.chat_log, stick)
            return

        if event.type == "tool_call_result":
            if self.tool_calls_widget is not None:
                self.tool_calls_widget.finish_tool_call(
                    str(event.data.get("name", "")),
                    str(event.data.get("result", "")),
                    debug=(self.app.config.log_level == "DEBUG"),
                )
            await self._start_spinner()
            return

        if event.type == "assistant_response":
            self._stop_spinner()
            content = str(event.data.get("content") or "")
            # This frame marks a completed text+tool round. Keep its widget
            # and text: the next round must append fresh widgets rather than
            # clearing content that was already streamed into this one.
            if content and content != self.full_response:
                self.full_response = content
                self._response_dirty = True
            self.flush()
            if self.think_widget is not None:
                self.think_widget.title = "💭 Thinking"
                self.think_widget.collapsed = True
            self.msg_widget = None
            self.full_response = ""
            self.assistant_ts = None
            self.think_widget = None
            self.think_inner = None
            self.think_text = ""
            self.tool_calls_widget = None
            self.had_error = False
            self._assistant_response_shown = False
            return

        if event.type == "error":
            self._stop_spinner()
            self.had_error = True
            message = str(event.data.get("message", ""))
            self.app.notify(message, severity="error")
            self.flush()
            if self.msg_widget is None:
                self.msg_widget = Static(classes="message")
                await self._mount(self.msg_widget)
            title = (
                f"[red]{self.app._role_icon('Assistant')} Assistant "
                f"{self.ICON_ERROR}[/red]"
            )
            timestamp = self.app._format_timestamp(self.assistant_ts)
            if timestamp:
                title += f" [dim]· {timestamp}[/dim]"
            self.msg_widget.update(
                self.app._flat(RichText(message, style="red"), title)
            )
            return

        if event.type == "token_count":
            self.app.context_tokens = int(event.data.get("total_tokens", 0))
            self.app.context_estimated = bool(event.data.get("estimated", False))
            self.app.update_header()
            return

        if event.type == "usage":
            current = int(event.data.get("prompt_tokens", 0)) + int(
                event.data.get("completion_tokens", 0)
            )
            self.app.total_tokens = self.prior_total_tokens + current
            self.app.tokens_estimated = bool(event.data.get("estimated", False))
            self.app.update_header()
            return

        if event.type == "interrupted":
            self.interrupted = True
            partial = str(event.data.get("full_text") or "")
            if partial:
                self.full_response = partial
            self.mark_interrupted()
            return

        if event.type == "done":
            self.done = True
            interrupted = self.interrupted or bool(event.data.get("interrupted", False))
            self.interrupted = interrupted
            self.flush()
            self._stop_spinner()
            full_text = str(event.data.get("full_text") or "")
            if full_text and full_text != self.full_response:
                self.full_response = full_text
                self._response_dirty = True
            if self.think_widget is not None:
                self.think_widget.title = (
                    "💭 Thinking (interrupted)" if interrupted else "💭 Thinking"
                )
                self.think_widget.collapsed = True
            self.flush()
            if interrupted:
                self.mark_interrupted()
            elif (
                self.msg_widget is None
                and full_text
                and not self._assistant_response_shown
            ):
                self.msg_widget = Static(classes="message")
                self.assistant_ts = datetime.now(timezone.utc).isoformat()
                await self._mount(self.msg_widget)
                self._response_dirty = True
                self.flush()
            elif (
                not full_text
                and not self.had_error
                and not self._assistant_response_shown
            ):
                if self.msg_widget is None:
                    self.msg_widget = Static(classes="message")
                    await self._mount(self.msg_widget)
                title = (
                    f"[yellow]{self.app._role_icon('Assistant')} Assistant "
                    f"{self.ICON_EMPTY}[/yellow]"
                )
                self.msg_widget.update(
                    self.app._flat(
                        RichText(
                            "The model returned no answer and reported no error. "
                            "Try again, switch models, or check the log for details.",
                            style="red",
                        ),
                        title,
                    )
                )
            self.input_widget.disabled = False
            await self.app._turn_finished(self, event)

    def mark_interrupted(self) -> None:
        self.interrupted = True
        self._stop_spinner()
        self.flush()
        if self.think_widget is not None:
            self.think_widget.title = "💭 Thinking (interrupted)"
            self.think_widget.collapsed = True
        if self.msg_widget is not None:
            body = Markdown(
                (self.full_response + "\n\n*— interrupted —*")
                if self.full_response
                else "*— interrupted —*"
            )
            self.msg_widget.update(
                self.app._flat(body, self._response_title(interrupted=True))
            )
            self.msg_widget.plain_text = self.full_response
        if self.tool_calls_widget is not None:
            self.tool_calls_widget.mark_interrupted()

    def close(self) -> None:
        self.done = True
        if self._render_timer is not None:
            self._render_timer.stop()
            self._render_timer = None
        self._stop_spinner()


__all__ = [
    "RENDER_INTERVAL",
    "SubAgentFrameReducer",
    "TurnStream",
    "at_bottom",
    "client_event_to_model",
    "make_todo_state",
    "scroll_if_needed",
]
