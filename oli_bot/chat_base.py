"""Rich/Textual rendering helpers for the remote-client chat app."""

from __future__ import annotations

import logging
import random
from datetime import datetime
from pathlib import Path
from typing import Any

from art import text2art
from rich import box
from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.markup import escape as rich_escape
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text as RichText
from textual.app import ComposeResult

from .commands import ClientCommands
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Input, Label, ListItem, ListView, Static, Tree

from .models import Message, SubAgentRun
from .screens import TAGLINES, SubAgentViewScreen, TodoWidget
from .stream import at_bottom, make_todo_state, scroll_if_needed

logger = logging.getLogger(__name__)

MESSAGE_BOX = box.ROUNDED
PRIMARY_HEX = "#2ecc71"
MUTED_HEX = "#6b7d74"
LOGO = text2art("oli", font="tarty1").strip()
_TOOL_SUMMARY_LEN = 120

CHAT_CSS = """
$primary: #2ecc71;
$secondary: #58d68d;
$accent: #a9dfbf;
$surface: #030503;
$panel: #0a120d;
$background: #020403;
$foreground: #d7e4de;
$text: #d7e4de;
$text-muted: #6b7d74;
$boost: #0d1f14;
Screen { background: $background; color: $foreground; }
#top-bar { height: 1; background: $panel; color: $text-muted; padding: 0 2; }
#content-area { height: 1fr; }
#chat-column { width: 2fr; height: 1fr; }
#chat-log { width: 100%; height: 1fr; margin: 0 0 0 1; overflow-y: scroll; }
#right-panel { width: 1fr; height: 1fr; display: none; }
#sub-agent-tree { width: 100%; height: 1fr; margin: 0 1 0 0; overflow-y: scroll; border: solid $primary; border-title-color: $primary; border-title-style: bold; }
#todo-panel { width: 100%; height: auto; max-height: 50vh; margin: 0 1 1 0; overflow-y: auto; border: solid $primary; border-title-color: $primary; border-title-style: bold; display: none; padding: 0 0 1 0; }
#bottom-bar { dock: bottom; height: auto; }
#chat-input { margin: 1 2; background: $panel; color: $text; border: solid $primary; }
#chat-input:focus { border: solid $accent; }
#command-suggestions { display: none; height: auto; max-height: 8; margin: 0 2; background: $panel; border: solid $primary; }
#command-suggestions > ListItem.-highlight { background: $boost; color: $accent; }
#status-bar { height: 1; background: $panel; color: $text-muted; padding: 0 2; }
Button { background: $panel; color: $text; border: solid $primary; }
Button:hover { background: $boost; color: $accent; }
Button:focus { text-style: bold; border: solid $accent; }
Button.-primary { background: $primary 30%; color: $accent; border: solid $accent; }
.message { margin: 1 0; }
"""


def _collapse(text: str) -> str:
    one_line = " ".join(str(text).split())
    if len(one_line) > _TOOL_SUMMARY_LEN:
        return one_line[: _TOOL_SUMMARY_LEN - 1] + "…"
    return one_line


def _escape_markup(text: object) -> str:
    """Escape untrusted text, including unclosed tag-like tokens."""
    return str(text).replace("\\", "\\\\").replace("[", "\\[")


def _activity_thinking(messages: list[Message]) -> dict[int, list[str]]:
    """Map each user turn index to the thinking recorded in its activity blob."""
    thinking: dict[int, list[str]] = {}
    for index, msg in enumerate(messages):
        activity = msg.activity
        if not isinstance(activity, dict):
            continue
        text = activity.get("thinking")
        if not isinstance(text, str) or not text.strip():
            continue
        turn_start = index
        while turn_start > 0 and messages[turn_start].role != "user":
            turn_start -= 1
        if messages[turn_start].role == "user":
            thinking.setdefault(turn_start, []).append(text.strip())
    return thinking


def _history_entries(
    messages: list[Message],
) -> list[tuple[str, str, RenderableType, str | None]]:
    """Collapse persisted messages into safe scrollback entries."""
    entries: list[tuple[str, str, RenderableType, str | None]] = []
    pending: list[dict] = []
    thinking_by_turn = _activity_thinking(messages)

    def flush() -> None:
        for item in pending:
            plain = f"{item['name']} {item['args']}".strip()
            body = (
                f"[dim]◐[/dim] [bold]{rich_escape(item['name'])}[/bold]"
                f"  [dim]· {rich_escape(_collapse(item['args']))}[/dim]"
                if item["args"]
                else f"[dim]◐[/dim] [bold]{rich_escape(item['name'])}[/bold]"
            )
            entries.append(("Tool Call", plain, body, item["ts"]))
        pending.clear()

    for index, msg in enumerate(messages):
        if msg.role == "system":
            continue
        if msg.role == "tool":
            result_text = str(msg.content or "")
            failed = result_text.lstrip().startswith("Error")
            match = next(
                (p for p in pending if p["id"] and p["id"] == msg.tool_call_id),
                None,
            )
            if match is not None:
                name, args = match["name"], match["args"]
            else:
                name, args = str(msg.name or "tool"), ""
            icon = "[red]✗[/red]" if failed else "[green]✓[/green]"
            plain = name
            if args:
                plain = f"{name} {args}"
                body = (
                    f"{icon} [bold]{_escape_markup(name)}[/bold]"
                    f"  [dim]· {_escape_markup(_collapse(args))}[/dim]"
                )
            else:
                body = f"{icon} [bold]{_escape_markup(name)}[/bold]"
            if failed:
                reason = _collapse(result_text)
                plain = f"{plain}\n{reason}"
                body += f"  [red]{_escape_markup(reason)}[/red]"
            entries.append(("Tool Result", plain, body, msg.timestamp))
            if match is not None:
                pending.remove(match)
            continue

        flush()
        if msg.role == "user":
            content = str(msg.content or "")
            entries.append(("You", content, Markdown(content), msg.timestamp))
            for thought in thinking_by_turn.get(index, []):
                entries.append(
                    ("Thinking", thought, RichText(thought, style="dim"), msg.timestamp)
                )
        elif msg.role == "assistant":
            content = str(msg.content or "")
            if content.strip():
                entries.append(("Assistant", content, Markdown(content), msg.timestamp))
            for tool_call in msg.tool_calls or []:
                if not isinstance(tool_call, dict):
                    logger.warning("Skipping non-dict tool_call: %r", tool_call)
                    continue
                function = tool_call.get("function") or {}
                pending.append(
                    {
                        "id": str(tool_call.get("id") or ""),
                        "name": str(function.get("name") or "unknown"),
                        "args": str(function.get("arguments") or ""),
                        "ts": msg.timestamp,
                    }
                )
    flush()
    return entries


class ChatRender(ClientCommands):
    """Rendering methods bound to plain remote state on ``OliBot``."""

    ROLE_COLORS = {
        "You": "blue",
        "Assistant": "green",
        "System": "yellow",
        "Tool Call": "magenta",
        "Tool Result": "cyan",
        "Thinking": "magenta",
    }
    ROLE_ICONS = {
        "You": "❯",
        "Assistant": "●",
        "System": "▪",
        "Tool Call": "◆",
        "Tool Result": "↩",
        "Thinking": "◉",
    }

    def compose(self) -> ComposeResult:
        yield Static(id="top-bar")
        with Horizontal(id="content-area"):
            with Vertical(id="chat-column"):
                with VerticalScroll(id="chat-log"):
                    yield self._render_welcome()
            with Vertical(id="right-panel"):
                yield Tree("Root", id="sub-agent-tree")
                yield TodoWidget(id="todo-panel")
        with Vertical(id="bottom-bar"):
            yield ListView(id="command-suggestions")
            yield Input(placeholder="Send a message...", id="chat-input")
            yield Static(id="status-bar")

    def _active_profile(self) -> dict:
        return next(
            (
                profile
                for profile in self.profiles
                if profile.get("name") == self.status.get("profile")
            ),
            {},
        )

    def _render_welcome_panel(self) -> Panel:
        backend = str(self.status.get("backend") or self.config.backend)
        backend_label = (
            f"[bold {PRIMARY_HEX}]{_escape_markup(backend)}[/bold {PRIMARY_HEX}]"
        )
        if backend == "ollama":
            url = self.status.get("server_url") or self.status.get("base_url") or ""
            server = self.status.get("server") or "default"
            server_row = ("Server", f"{_escape_markup(url)} ({_escape_markup(server)})")
        elif backend in ("openai", "huggingface"):
            server_row = (
                "API",
                f"[bold {PRIMARY_HEX}]{_escape_markup(self.status.get('base_url') or '')}[/bold {PRIMARY_HEX}]",
            )
        elif backend == "transformers":
            server_row = (
                "Local",
                f"[bold {PRIMARY_HEX}]{_escape_markup(self.config.transformers_device)}[/bold {PRIMARY_HEX}]",
            )
        else:
            server_row = None
        model = self.status.get("model") or "None"
        profile = self.status.get("profile") or "none"
        active_profile = self._active_profile()
        version = (
            active_profile.get("version") or self.status.get("profile_version") or ""
        )
        profile_version = f" v{_escape_markup(version)}" if version else ""
        workspace = self.workspace.get("current") or self.status.get("workspace")
        ws_label = (
            f"[bold {PRIMARY_HEX}]{_escape_markup(workspace)}[/bold {PRIMARY_HEX}]"
            if workspace
            else "[red]Not set[/red]"
        )
        tagline = rich_escape(random.choice(TAGLINES))
        left = RichText.from_markup(
            f"[bold {PRIMARY_HEX}]{LOGO}[/bold {PRIMARY_HEX}]\n\n"
            f"[dim]{tagline}[/dim]\n\n"
            "Type a message to start chatting,\n"
            f"or [bold {PRIMARY_HEX}]/help[/bold {PRIMARY_HEX}] for commands."
        )
        rows = [("Backend", backend_label)]
        if server_row is not None:
            rows.append(server_row)
        rows.extend(
            [
                (
                    "Model",
                    f"[bold {PRIMARY_HEX}]{_escape_markup(model)}[/bold {PRIMARY_HEX}] [dim]({self.model_size})[/dim]",
                ),
                (
                    "Large",
                    f"[bold {PRIMARY_HEX}]{_escape_markup(self._get_large_model() or '—')}[/bold {PRIMARY_HEX}]",
                ),
                (
                    "Small",
                    f"[bold {PRIMARY_HEX}]{_escape_markup(self._get_small_model() or '—')}[/bold {PRIMARY_HEX}]",
                ),
                (
                    "Profile",
                    f"[bold {PRIMARY_HEX}]{_escape_markup(profile)}[/bold {PRIMARY_HEX}]{profile_version}",
                ),
                ("Status", self._status_badges()),
                ("Workspace", ws_label),
                (
                    "Session",
                    f"[bold {PRIMARY_HEX}]{_escape_markup(self.current_session_id)}[/bold {PRIMARY_HEX}]",
                ),
            ]
        )
        right = Table.grid(padding=(0, 1))
        right.add_column(no_wrap=True)
        right.add_column(ratio=1, overflow="fold")
        for label, value in rows:
            right.add_row(f"[{MUTED_HEX}]{label}[/{MUTED_HEX}]", value)
        grid = Table.grid(padding=(0, 3), expand=True)
        grid.add_column(ratio=2)
        grid.add_column(ratio=3)
        grid.add_row(left, right)
        return Panel(
            grid,
            title="oli",
            title_align="left",
            border_style=PRIMARY_HEX,
            box=MESSAGE_BOX,
        )

    def _render_welcome(self) -> Static:
        return Static(self._render_welcome_panel(), id="welcome", classes="message")

    @staticmethod
    def _copyable_text(widget: Widget) -> str:
        text = getattr(widget, "plain_text", "") or ""
        if getattr(widget, "_plain_is_markup", False):
            try:
                return RichText.from_markup(text).plain
            except Exception:
                logger.debug("Failed to decode copied markup", exc_info=True)
        return text

    def _role_color(self, role: str) -> str:
        for base, color in self.ROLE_COLORS.items():
            if role == base or role.startswith(base + " "):
                return color
        return "green"

    def _role_icon(self, role: str) -> str:
        for base, icon in self.ROLE_ICONS.items():
            if role == base or role.startswith(base + " "):
                return icon
        return "●"

    def _flat(self, content, header_markup: str) -> Group:
        return Group(
            RichText.from_markup(header_markup), Padding(content, (0, 0, 0, 2))
        )

    def _status_badges(self) -> str:
        badges = [
            f"[bold {PRIMARY_HEX}]\\[{str(self.status.get('mode') or 'agent').upper()}][/bold {PRIMARY_HEX}]",
            f"[dim]\\[{str(self.model_size).upper()}][/dim]",
        ]
        if self.status.get("offline", self.config.offline_mode):
            badges.append("[bold blue]\\[OFFLINE][/bold blue]")
        if self.status.get("dry_run", self.config.dry_run):
            badges.append("[bold red]\\[DRY-RUN][/bold red]")
        if getattr(self, "_voice_active", False):
            badges.append("[bold magenta]\\[VOICE][/bold magenta]")
        return " ".join(badges)

    def update_header(self) -> None:
        if not self.is_mounted:
            return
        model = self.status.get("model") or "None"
        server = self.status.get("server")
        server_part = f" {server}" if server else ""
        hints = "[dim]^Q[/dim] quit   [dim]^I[/dim] interrupt   [dim]^L[/dim] clear   [dim]^C[/dim] copy"
        info = (
            f"{self._status_badges()}  {_escape_markup(model)} "
            f"[dim]:: {_escape_markup(self.status.get('profile') or 'none')}{_escape_markup(server_part)}[/dim]"
        )
        if self.context_tokens > 0:
            estimated = "~" if self.context_estimated else ""
            info += f"  [dim]·[/dim] ctx {estimated}{self.context_tokens:,} tok"
        status = Table.grid(expand=True)
        status.add_column(ratio=1)
        status.add_column(justify="right")
        status.add_row(hints, info)
        self.query_one("#status-bar", Static).update(status)
        workspace = (
            self.workspace.get("current")
            or self.status.get("workspace")
            or "no workspace set"
        )
        top = Table.grid(expand=True)
        top.add_column(ratio=1)
        top.add_column(justify="right")
        top.add_row(
            f"[bold {PRIMARY_HEX}]oli[/bold {PRIMARY_HEX}] [dim]· {_escape_markup(self.status.get('backend') or self.config.backend)}[/dim]",
            f"[dim]{_escape_markup(workspace)}[/dim]",
        )
        self.query_one("#top-bar", Static).update(top)

    def _handle_context(self) -> None:
        backend = self.status.get("backend") or self.config.backend
        model = self.status.get("model") or "None"
        profile = self.status.get("profile") or "none"
        workspace = (
            self.workspace.get("current") or self.status.get("workspace") or "Not set"
        )
        url = self.status.get("server_url") or self.status.get("base_url") or ""
        self._add_message(
            "System",
            f"Backend: [bold green]{_escape_markup(backend)}[/bold green]\n"
            f"Server: {_escape_markup(url)} ({_escape_markup(self._server_name())})\n"
            f"Current model: [bold green]{_escape_markup(model)}[/bold green] [dim]({self.model_size})[/dim]\n"
            f"Large: [bold green]{_escape_markup(self._get_large_model() or '—')}[/bold green]  ·  "
            f"Small: [bold green]{_escape_markup(self._get_small_model() or '—')}[/bold green]\n"
            f"Status: {self._status_badges()}\n"
            f"Profile: [bold green]{_escape_markup(profile)}[/bold green]\n"
            f"Workspace: [bold green]{_escape_markup(workspace)}[/bold green]",
        )

    def _format_timestamp(self, timestamp: str | None) -> str:
        if timestamp is None:
            return ""
        try:
            return (
                datetime.fromisoformat(timestamp).astimezone().strftime("%b %d %H:%M")
            )
        except (ValueError, TypeError):
            return ""

    def _restore_history(self) -> None:
        entries = _history_entries(self.messages)
        if not entries:
            return
        if self.query("#welcome"):
            self._remove_welcome()
        for role, plain, body, timestamp in entries:
            self._add_message(role, plain, body=body, timestamp=timestamp)

    def _add_message(
        self,
        role: str,
        text: str,
        border_style: str | None = None,
        timestamp: str | None = None,
        body: RenderableType | None = None,
    ) -> None:
        color = border_style or self._role_color(role)
        icon = self._role_icon(role)
        title = f"[{color}]{icon} {role}[/{color}]"
        formatted = self._format_timestamp(timestamp)
        if formatted:
            title += f" [dim]· {formatted}[/dim]"
        chat_log = self.query_one("#chat-log")
        stick = at_bottom(chat_log)
        static = Static(
            self._flat(text if body is None else body, title), classes="message"
        )
        static.plain_text = text
        chat_log.mount(static)
        scroll_if_needed(chat_log, stick)

    def _remove_welcome(self) -> None:
        try:
            self.query_one("#welcome").remove()
        except Exception:
            logger.debug("Failed to remove welcome widget", exc_info=True)

    def _update_right_panel(self) -> None:
        if not self.is_mounted:
            return
        try:
            has_todos = bool(self._root_todos)
            has_runs = bool(self._sub_runs)
            pool = bool(self.config.use_agent_pool)
            self.query_one("#todo-panel", TodoWidget).display = has_todos
            self.query_one("#right-panel").display = has_todos or has_runs or pool
            self.query_one("#sub-agent-tree", Tree).display = has_runs or pool
        except Exception:
            logger.debug("Failed to update right panel", exc_info=True)

    def _on_todos_changed(self, todos: list[dict]) -> None:
        self._root_todos = list(todos)
        self._restore_todos(self._root_todos)

    def _restore_todos(self, todos: list[dict] | None) -> None:
        self._root_todos = list(todos or [])
        if not self.is_mounted:
            return
        try:
            panel = self.query_one("#todo-panel", TodoWidget)
            panel.update_todos(make_todo_state(self._root_todos))
            self._update_right_panel()
        except Exception:
            logger.debug("Failed to restore todo widget", exc_info=True)

    def _clear_todo_widget(self) -> None:
        self._root_todos = []
        self._sub_todo_nodes = {}
        if self.is_mounted:
            try:
                self.query_one("#todo-panel", TodoWidget).update_todos(
                    make_todo_state([])
                )
            except Exception:
                logger.debug("Failed to clear todo widget", exc_info=True)
        self._update_right_panel()

    # ---------------------------------------------------------- sub-agent frames

    def _run_label(self, run: SubAgentRun) -> str:
        status = {
            "running": "[bold cyan]●[/bold cyan] running",
            "done": "[bold green]✓[/bold green] done",
            "error": "[bold red]✗[/bold red] error",
        }.get(run.status, _escape_markup(run.status))
        activity = _escape_markup(run.activity or "queued")
        badge = ""
        sensitivity = run.data_sensitivity or "public"
        if run.egress == "local-only":
            badge = f" [magenta][{_escape_markup(sensitivity)}/local-only][/magenta]"
        elif run.egress == "redact-on-return":
            badge = f" [yellow][{_escape_markup(sensitivity)}/redacted][/yellow]"
        elif sensitivity != "public":
            badge = f" [cyan][{_escape_markup(sensitivity)}][/cyan]"
        label = f"{_escape_markup(run.agent_name)}{badge}  {status}  [dim]({activity})[/dim]"
        if run.todos:
            done = sum(1 for todo in run.todos if todo.get("status") == "completed")
            label += f"  [dim]{done}/{len(run.todos)} tasks[/dim]"
        return label

    @staticmethod
    def _todo_node_label(todo: dict) -> str:
        status = todo.get("status", "pending")
        priority = todo.get("priority", "medium")
        content = _escape_markup(todo.get("content", ""))
        priority_dot = {
            "high": "[#ff6b6b]●[/#ff6b6b]",
            "medium": "[#ffd93d]●[/#ffd93d]",
            "low": "[#95e1d3]●[/#95e1d3]",
        }.get(priority, "·")
        icon, open_style, close_style = {
            "pending": ("○", "[#6b7d74]", "[/#6b7d74]"),
            "in_progress": ("▶", "[bold #2ecc71]", "[/bold #2ecc71]"),
            "completed": ("✓", "[dim #a9dfbf]", "[/dim #a9dfbf]"),
            "cancelled": ("✗", "[dim]", "[/dim]"),
        }.get(status, ("·", "[dim]", "[/dim]"))
        return f"{priority_dot} {icon} {open_style}{content}{close_style}"

    def _sync_sub_agent_tree(self) -> None:
        if not self.is_mounted:
            return
        try:
            tree = self.query_one("#sub-agent-tree", Tree)
            tree.root.label = "Root (you)"
            tree.root.data = None
            tree.clear()
            self._sub_tree_nodes = {}
            self._sub_todo_nodes = {}
            for run in self._sub_runs:
                node = tree.root.add(self._run_label(run), data=run)
                self._sub_tree_nodes[run.task_id] = node
                self._attach_todo_children(node, run)
            tree.root.expand()
            tree.refresh()
            self._update_right_panel()
        except Exception:
            logger.debug("Failed to sync sub-agent tree", exc_info=True)

    def _attach_todo_children(self, node, run: SubAgentRun) -> None:
        for child in self._sub_todo_nodes.get(run.task_id, []):
            try:
                child.remove()
            except Exception:
                logger.debug(
                    "Failed to remove stale sub-agent todo node", exc_info=True
                )
        children = [node.add_leaf(self._todo_node_label(todo)) for todo in run.todos]
        self._sub_todo_nodes[run.task_id] = children
        node.expand()

    def _handle_sub_agent_event(self, event) -> None:
        before = {
            run.task_id: (run.status, run.activity, len(run.todos))
            for run in self._sub_runs
        }
        run = self._sub_agent_frames.handle(event)
        if run is None:
            return
        self._sub_runs = self._sub_agent_frames.runs
        after = (run.status, run.activity, len(run.todos))
        lifecycle = event.type in (
            "sub_agent_started",
            "sub_agent_progress",
            "sub_agent_completed",
            "todo",
        )
        if lifecycle or before.get(run.task_id) != after:
            self._sync_sub_agent_tree()
        elif self._sub_tree_timer is None and self.is_mounted:
            # Detail views replay run.events themselves; the root tree only
            # needs a low-frequency activity refresh for inner stream frames.
            self._sub_tree_timer = self.set_interval(0.5, self._refresh_sub_agent_tree)

    def _refresh_sub_agent_tree(self) -> None:
        if not self.is_mounted:
            return
        try:
            tree = self.query_one("#sub-agent-tree", Tree)
            for run in self._sub_runs:
                node = self._sub_tree_nodes.get(run.task_id)
                if node is not None:
                    node.label = self._run_label(run)
            tree.refresh()
        except Exception:
            logger.debug("Failed to refresh sub-agent tree", exc_info=True)

    def _stop_sub_tree_timer(self) -> None:
        if self._sub_tree_timer is not None:
            self._sub_tree_timer.stop()
            self._sub_tree_timer = None

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        run = event.node.data
        if isinstance(run, SubAgentRun):
            self.push_screen(SubAgentViewScreen(run))


__all__ = [
    "CHAT_CSS",
    "ChatRender",
    "LOGO",
    "MESSAGE_BOX",
    "MUTED_HEX",
    "PRIMARY_HEX",
    "_collapse",
    "_escape_markup",
    "_history_entries",
]
