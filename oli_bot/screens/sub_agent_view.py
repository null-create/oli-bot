from __future__ import annotations

import logging
from collections import deque

from rich.console import Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.text import Text as RichText
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Collapsible, Label, Static

from ..models import (
    AssistantResponse,
    Error,
    StreamChunk,
    SubAgentRun,
    ThinkingChunk,
    ToolCallExecuting,
    ToolCallResult,
)
from .tool_calls import _escape_markup

logger = logging.getLogger(__name__)


def _at_bottom(scroll: VerticalScroll) -> bool:
    try:
        return scroll.scroll_offset.y >= scroll.max_scroll_y - 2
    except (AttributeError, TypeError, ValueError):
        return True


class SubAgentViewScreen(ModalScreen[None]):
    """Live safe-projection view reconstructed from client sub-agent frames.

    ``SubAgentRun.events`` is populated by the app's frame reducer, never by a
    local dispatch handler. Text and thinking Markdown is flushed at most once
    per 75 ms tick, and scrolling follows only when already at the bottom.
    """

    CSS = """
    #subagent-view-container {
        align: center middle;
        width: 90%;
        height: 90%;
        border: round $primary;
        background: $surface;
    }
    #subagent-view-title {
        padding: 1;
        text-style: bold;
        content-align: center middle;
    }
    #subagent-view-scroll {
        height: 1fr;
        padding: 0 1;
        overflow-y: auto;
    }
    #subagent-tools { height: auto; }
    #subagent-view-footer {
        height: 3;
        align: center middle;
        padding: 0 1;
    }
    Button { margin: 0 1; min-width: 12; }
    .subagent-hint { color: $text-muted; content-align: center middle; }
    """

    BINDINGS = [("escape", "back", "Back to root")]

    def __init__(self, run: SubAgentRun):
        super().__init__()
        self._run = run
        self._cursor = 0
        self._response_text = ""
        self._think_text = ""
        self._think_widget: Collapsible | None = None
        self._think_inner: Static | None = None
        self._response_widget: Static | None = None
        self._tools_container: Vertical | None = None
        self._tool_widgets: dict[str, deque[Static]] = {}
        self._timer = None
        self._response_dirty = False
        self._think_dirty = False
        self._finalized = False

    def compose(self) -> ComposeResult:
        agent_name = _escape_markup(self._run.agent_name)
        status = _escape_markup(self._run.status)
        with Container(id="subagent-view-container"):
            yield Label(
                f"[bold]{agent_name}[/bold] — {status}",
                id="subagent-view-title",
            )
            with VerticalScroll(id="subagent-view-scroll"):
                yield Static(
                    f"[dim]Task ·[/dim] {_escape_markup(self._run.task)}",
                    classes="subagent-message",
                )
                if getattr(self._run, "egress", "unrestricted") != "unrestricted":
                    policy = _escape_markup(self._run.egress)
                    yield Static(
                        f"[dim]Safe client view — egress policy '{policy}'. "
                        "Raw sub-agent output is not sent to this client.[/dim]",
                        classes="subagent-message",
                    )
                yield Static(classes="subagent-response", id="subagent-response")
                with Vertical(id="subagent-tools"):
                    pass
            with Horizontal(id="subagent-view-footer"):
                yield Button("Back to root", variant="primary", id="subagent-back")
                yield Label("← Esc to return", classes="subagent-hint")

    def on_mount(self) -> None:
        self._response_widget = self.query_one("#subagent-response", Static)
        self._tools_container = self.query_one("#subagent-tools", Vertical)
        self.query_one("#subagent-back", Button).focus()
        self._timer = self.set_interval(0.075, self._tick)
        self._tick()

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _tick(self) -> None:
        events = self._run.events
        while self._cursor < len(events):
            event = events[self._cursor]
            self._cursor += 1
            self._handle_event(event)
        self.flush()
        if self._run.status != "running":
            self._finalize()

    def _handle_event(self, event) -> None:
        if isinstance(event, ThinkingChunk):
            self._think_text += event.text
            self._think_dirty = True
        elif isinstance(event, StreamChunk):
            self._response_text += event.text
            self._response_dirty = True
        elif isinstance(event, AssistantResponse):
            self._response_text = event.content
            self._response_dirty = True
        elif isinstance(event, ToolCallExecuting):
            self._add_tool_call(event)
        elif isinstance(event, ToolCallResult):
            self._add_tool_result(event)
        elif isinstance(event, Error):
            self._response_text += f"\n\n{event.message}"
            self._response_dirty = True

    def flush(self) -> None:
        if self._think_dirty:
            self._render_thinking()
            self._think_dirty = False
        if self._response_dirty:
            self._render_response()
            self._response_dirty = False

    def _finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        # Restricted reducers leave raw_full_text empty; only the safe frame
        # projection is ever selected here.
        safe_text = getattr(self._run, "raw_full_text", "") or self._run.full_text
        if safe_text and safe_text != self._response_text:
            self._response_text = safe_text
            self._render_response()
        status_color = "green" if self._run.status == "done" else "red"
        self.query_one("#subagent-view-title", Label).update(
            f"[bold]{_escape_markup(self._run.agent_name)}[/bold] — "
            f"[{status_color}]{_escape_markup(self._run.status)}[/{status_color}]"
        )

    def _render_thinking(self) -> None:
        scroll = self.query_one("#subagent-view-scroll", VerticalScroll)
        stick = _at_bottom(scroll)
        if self._think_widget is None:
            self._think_inner = Static(classes="subagent-message")
            self._think_widget = Collapsible(
                self._think_inner,
                title="💭 Thinking...",
                collapsed=False,
            )
            scroll.mount(self._think_widget, before="#subagent-response")
        try:
            try:
                rendered = Markdown(self._think_text)
            except Exception:
                rendered = RichText(self._think_text)
            if self._think_inner is not None:
                self._think_inner.update(rendered)
        except Exception:
            logger.warning("Failed to update sub-agent thinking panel", exc_info=True)
        self._scroll_end(scroll, stick)

    def _render_response(self) -> None:
        if self._response_widget is None or not self._response_text:
            return
        scroll = self.query_one("#subagent-view-scroll", VerticalScroll)
        stick = _at_bottom(scroll)
        try:
            try:
                rendered = Markdown(self._response_text)
            except Exception:
                rendered = RichText(self._response_text)
            header = RichText.from_markup("[bold green]● Assistant[/bold green]")
            self._response_widget.update(Group(header, Padding(rendered, (0, 0, 0, 2))))
        except Exception:
            logger.warning("Failed to update sub-agent response panel", exc_info=True)
        self._scroll_end(scroll, stick)

    def _add_tool_call(self, event: ToolCallExecuting) -> None:
        scroll = self.query_one("#subagent-view-scroll", VerticalScroll)
        stick = _at_bottom(scroll)
        name = _escape_markup(event.name)
        if event.parameters:
            params = ", ".join(
                f"{_escape_markup(key)}={_escape_markup(value)}"
                for key, value in event.parameters.items()
            )
            base = f"[bold]{name}[/bold]  [dim]· {params}[/dim]"
        else:
            base = f"[bold]{name}[/bold]"
        content = f"[dim]◐[/dim] {base}"
        widget = Static(content, classes="subagent-message")
        widget.plain_text = f"◐ {event.name}"
        widget._tool_base = base
        if self._tools_container is not None:
            self._tools_container.mount(widget)
        self._tool_widgets.setdefault(event.name, deque()).append(widget)
        self._scroll_end(scroll, stick)

    def _add_tool_result(self, event: ToolCallResult) -> None:
        pending = self._tool_widgets.get(event.name)
        if not pending:
            return
        scroll = self.query_one("#subagent-view-scroll", VerticalScroll)
        stick = _at_bottom(scroll)
        widget = pending.popleft()
        is_error = str(event.result).lstrip().startswith("Error")
        icon = "[red]✗[/red]" if is_error else "[green]✓[/green]"
        base = getattr(
            widget, "_tool_base", f"[bold]{_escape_markup(event.name)}[/bold]"
        )
        updated = f"{icon} {base}"
        widget.update(updated)
        widget.plain_text = f"{'✗' if is_error else '✓'} {event.name}"
        self._scroll_end(scroll, stick)

    def _scroll_end(self, scroll: VerticalScroll, was_at_bottom: bool) -> None:
        if not was_at_bottom:
            return
        try:
            scroll.scroll_end(animate=False)
        except Exception:
            logger.debug("Failed to scroll sub-agent view", exc_info=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "subagent-back":
            self.dismiss(None)

    def action_back(self) -> None:
        self.dismiss(None)


__all__ = ["SubAgentViewScreen"]
