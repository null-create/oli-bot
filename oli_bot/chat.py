#!/usr/bin/env python3
"""oli — Textual frontend for a private ``oli-server`` subprocess."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import logging
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from rich.markdown import Markdown
from textual import events, work
from textual.worker import WorkerCancelled, WorkerFailed
from textual.events import Click
from textual.widgets import Input, Label, ListItem, ListView, Static

from .chat_base import (
    CHAT_CSS,
    LOGO,
    ChatRender,
    _escape_markup,
    _history_entries,
)
from .client import ClientError, OliClient
from .commands import ClientCommands
from .config import configs
from .logger import setup_logging
from .models import Message
from .remote import session_id_from_state
from .screens import PermissionScreen, QuestionScreen
from .server import PrivateServer, ServerError
from .service.commands import COMMANDS
from .settings import SettingsManager
from .stream import SubAgentFrameReducer, TurnStream, at_bottom, scroll_if_needed

setup_logging(log_path=configs.log_file)
logger = logging.getLogger(__name__)


class OliBot(ChatRender):
    """Textual UI owning only client state, widgets, and local voice I/O."""

    CSS = CHAT_CSS
    BINDINGS = [
        ("ctrl+q", "app.quit", "Quit"),
        ("ctrl+l", "clear_chat", "Clear"),
        ("ctrl+c", "copy_last_message", "Copy"),
    ]

    def __init__(
        self,
        model: str | None,
        base_url: str | None = None,
        profile: str = "default",
        resume_last: bool = False,
        load_session: str | None = None,
        dry_run: bool = False,
        use_pool: bool = False,
        offline: bool | None = None,
        server: PrivateServer | None = None,
    ) -> None:
        super().__init__()
        self.settings_manager = SettingsManager()
        self.settings = self.settings_manager.load()
        self.config = self.settings_manager.to_appconfig(self.settings)
        self.status: dict[str, Any] = {
            "backend": self.config.backend,
            "model": model or "",
            "profile": profile,
            "mode": "agent",
            "offline": self.config.offline_mode,
            "dry_run": dry_run,
        }
        self.workspace: dict[str, Any] = {"current": None, "workspaces": []}
        self.servers: list[dict] = []
        self.mcp_servers: list[dict] = []
        self.profiles: list[dict] = []
        self.messages: list[Message] = []
        self.total_tokens = 0
        self.tokens_estimated = False
        self.context_tokens = 0
        self.context_estimated = False
        self.current_session_id = ""
        self.model_size = "large"
        # TUI-lifetime toggle: auto-approve tool permission prompts while in agent mode.
        self.auto_approve_permissions = False

        self.server: PrivateServer | None = server
        self.client: OliClient | None = None
        self._startup = {
            "model": model,
            "url": base_url,
            "profile": profile,
            "resume_last": resume_last,
            "load_session": load_session,
            "dry_run": dry_run,
            "use_pool": use_pool,
            "offline": offline,
        }
        self._startup_complete = False
        self._closing = False
        self._client_worker = None
        self._outgoing: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._turns: dict[int, TurnStream] = {}
        self._turn_owners: dict[int, int] = {}
        self._turn_id = 0
        self._active_client_turn: int | None = None
        self._sending_turn = False
        self._interrupt_while_sending = False
        self._control_action_active = False
        self._turn_user_index: int | None = None
        self._turn_user_text = ""
        self._permission_lock = asyncio.Lock()
        self._control_waiters: dict[str, list[asyncio.Future]] = {}

        self._sub_agent_frames = SubAgentFrameReducer()
        self._sub_runs = self._sub_agent_frames.runs
        self._sub_tree_nodes: dict = {}
        self._sub_todo_nodes: dict[str, list] = {}
        self._root_todos: list[dict] = []
        self._sub_tree_timer = None
        self._command_matches: list[str] = []
        self._suggestion_index = 0

        self._verify_offline_on_mount = False
        self._voice_active = False
        self._voice_engine = None
        self._voice_stop_event: Optional[threading.Event] = None

    # -------------------------------------------------------------- client life

    async def on_mount(self) -> None:
        # Textual invokes on_mount for every class in the MRO. Let a subclass
        # replace application startup without also launching the real client.
        if type(self).on_mount is not OliBot.on_mount:
            return
        self.query_one("#todo-panel").border_title = "Tasks"
        self.query_one("#sub-agent-tree").border_title = "Active Sub-Agents"
        self.query_one("#chat-input", Input).focus()
        self.query_one("#chat-input", Input).disabled = True
        self.update_header()
        self._client_worker = self._run_client_supervisor()
        if self._verify_offline_on_mount:
            self._start_command(self._verify_offline_after_start())

    async def on_unmount(self) -> None:
        if type(self).on_unmount is not OliBot.on_unmount:
            return
        self._closing = True
        self._stop_sub_tree_timer()
        self._voice_active = False
        if self._voice_stop_event is not None:
            self._voice_stop_event.set()
        for stream in getattr(self, "_turns", {}).values():
            stream.close()
        if getattr(self, "_turns", None) is not None:
            self._turns.clear()
        worker = getattr(self, "_client_worker", None)
        if worker is not None:
            worker.cancel()
            try:
                await worker.wait()
            except (WorkerCancelled, WorkerFailed):
                logger.debug("Client worker stopped during shutdown", exc_info=True)
        client = getattr(self, "client", None)
        if client is not None:
            await client.close()
        server = getattr(self, "server", None)
        if server is not None:
            await server.stop()

    @work(exclusive=False, group="client")
    async def _run_client_supervisor(self) -> None:
        """Own one outgoing queue and one consumer of ``client.events()``."""
        while not self._closing:
            try:
                await self._client_event_loop()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Private client loop failed: %s", exc)
                self._add_message(
                    "System",
                    f"[red]Server connection error: {_escape_markup(exc)}[/red]",
                )
                self.notify(f"Server connection error: {exc}", severity="error")
                self._fail_active_turns(str(exc))
            if self._closing:
                break
            if self.client is not None:
                await self.client.close()
            self.query_one("#chat-input", Input).disabled = False
            self.notify("Server disconnected; reconnecting…", severity="warning")
            await asyncio.sleep(1.0)

    async def _control_action(self, kind: str, awaitable) -> None:
        """Send a socket control action and wait for its ordered ack frame."""
        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        self._control_waiters.setdefault(kind, []).append(waiter)
        self._control_action_active = True
        try:
            await awaitable
            await asyncio.wait_for(waiter, timeout=10)
        except Exception:
            waiter.cancel()
            raise
        finally:
            self._control_action_active = False
            waiters = self._control_waiters.get(kind, [])
            if waiter in waiters:
                waiters.remove(waiter)

    async def _start_private_client(self) -> None:
        options = self._startup
        if self.server is None:
            self.server = PrivateServer(
                model=options["model"],
                url=options["url"],
                profile=options["profile"],
                dry_run=options["dry_run"],
                offline=options["offline"],
                use_pool=options["use_pool"],
            )
        if not self.server.running:
            await self.server.start()
        self.client = self.server.client(session_id=self.current_session_id or None)

    async def _finish_client_start(self) -> None:
        assert self.client is not None
        if not self._startup_complete:
            await self._initialize_session()
            self._startup_complete = True
        else:
            if self.current_session_id:
                await self._control_action(
                    "load", self.client.load(self.current_session_id)
                )
            await self._refresh_state(include_session=bool(self.current_session_id))
        self.query_one("#chat-input", Input).disabled = False
        self.query_one("#chat-input", Input).focus()
        self.update_header()
        self._update_right_panel()

    async def _initialize_session(self) -> None:
        assert self.client is not None
        options = self._startup
        await self._refresh_state()
        if options["load_session"]:
            try:
                state = await self.client.switch_session(options["load_session"])
            except ClientError:
                logger.warning("Requested session not found; creating a new one")
                state = await self.client.create_session()
                await self._bind_new_session(state)
                return
            session_id = session_id_from_state(state)
            if not session_id:
                raise ClientError("Server did not return a session ID")
            await self._control_action("load", self.client.load(session_id))
            self._apply_session_state(state, clear_view=True)
        elif options["resume_last"]:
            try:
                state = await self.client.resume_last_session()
            except ClientError:
                state = await self.client.create_session()
                await self._bind_new_session(state)
                return
            session_id = session_id_from_state(state)
            if not session_id:
                raise ClientError("Server did not return a session ID")
            await self._control_action("load", self.client.load(session_id))
            self._apply_session_state(state, clear_view=True)
        else:
            status = await self.client.status()
            existing = str(status.get("session_id") or "")
            if existing:
                self.current_session_id = existing
                self.client.session_id = existing
                await self._control_action("load", self.client.load(existing))
                raw = await self.client.get_session(existing)
                self._apply_session_state(raw, clear_view=True)
            else:
                await self._bind_new_session(await self.client.create_session())
        await self._refresh_state()

    async def _client_event_loop(self) -> None:
        """Multiplex outgoing turns and the single client event consumer."""
        await self._start_private_client()
        assert self.client is not None
        events_iter = self.client.events().__aiter__()
        next_event = asyncio.create_task(events_iter.__anext__())
        next_outgoing = asyncio.create_task(self._outgoing.get())
        try:
            # Initialization sends acknowledged control actions. Keep pumping
            # events while it awaits them; awaiting it inline here would
            # deadlock because this same task owns the only event consumer.
            startup = asyncio.create_task(self._finish_client_start())
            deferred: list[dict[str, Any]] = []
            try:
                while not self._closing:
                    waiting = {next_event, next_outgoing}
                    if not startup.done():
                        waiting.add(startup)
                    done, _ = await asyncio.wait(
                        waiting, return_when=asyncio.FIRST_COMPLETED
                    )
                    if startup in done:
                        # Propagate initialization errors; the supervisor
                        # handles reconnect and cleanup.
                        await startup
                        for request in deferred:
                            await self._begin_turn(request)
                        deferred.clear()
                    # Register a renderer before handling any event that may
                    # have arrived while send() awaited the socket write.
                    if next_outgoing in done:
                        request = next_outgoing.result()
                        next_outgoing = asyncio.create_task(self._outgoing.get())
                        if startup.done():
                            await self._begin_turn(request)
                        else:
                            deferred.append(request)
                    if next_event in done:
                        try:
                            event = next_event.result()
                        except StopAsyncIteration:
                            if not startup.done():
                                await startup
                            break
                        next_event = asyncio.create_task(events_iter.__anext__())
                        await self._dispatch_client_event(event)
            finally:
                if not startup.done():
                    startup.cancel()
                await asyncio.gather(startup, return_exceptions=True)
        finally:
            for task in (next_event, next_outgoing):
                if not task.done():
                    task.cancel()
            await asyncio.gather(next_event, next_outgoing, return_exceptions=True)
            await events_iter.aclose()
            if not self._closing:
                self._fail_active_turns("WebSocket disconnected")

    async def _begin_turn(self, request: dict[str, Any]) -> None:
        assert self.client is not None
        owner = int(request["owner"])
        self._sending_turn = True
        self._interrupt_while_sending = False
        try:
            client_turn = await self.client.send(
                request["text"],
                session_id=self.current_session_id or None,
                attachments=request.get("attachments"),
            )
        except Exception as exc:
            self._add_message(
                "System", f"[red]Failed to send: {_escape_markup(exc)}[/red]"
            )
            self.query_one("#chat-input", Input).disabled = False
            return
        finally:
            self._sending_turn = False
        self._active_client_turn = client_turn
        self._turn_owners[client_turn] = owner
        stream = TurnStream(self, client_turn, self.total_tokens)
        self._turns[client_turn] = stream
        await stream.start()
        if self._interrupt_while_sending:
            self._interrupt_while_sending = False
            stream.interrupted = True
            stream.mark_interrupted()
            await self.client.interrupt()

    async def _dispatch_client_event(self, event) -> None:
        data = event.data
        if event.type == "session_created":
            session = data.get("session") or {}
            session_id = str(session.get("id") or "")
            if session_id:
                self.current_session_id = session_id
                if self.client is not None:
                    self.client.session_id = session_id
            return
        if data.get("task_id") or event.type.startswith("sub_agent_"):
            self._handle_sub_agent_event(event)
            return
        if event.type == "todo":
            self._on_todos_changed(list(data.get("todos") or []))
            return
        if event.type == "permission_request":
            await self._answer_permission(event)
            return
        if event.type == "question_request":
            await self._answer_question(event)
            return
        if event.type in ("cleared", "loaded"):
            kind = {"cleared": "clear", "loaded": "load"}[event.type]
            waiters = self._control_waiters.get(kind, [])
            if waiters:
                waiter = waiters.pop(0)
                if not waiter.done():
                    waiter.set_result(event.data)
            if event.type == "loaded":
                session_id = str(data.get("session_id") or "")
                if session_id:
                    self.current_session_id = session_id
                    if self.client is not None:
                        self.client.session_id = session_id
            return
        if (
            event.type == "error"
            and (self._control_action_active or event.turn_id not in self._turns)
            and any(self._control_waiters.values())
        ):
            # Control failures may inherit the previous local turn ID in the
            # client demultiplexer. Wake one waiter instead of hanging.
            for waiters in self._control_waiters.values():
                if waiters:
                    waiter = waiters.pop(0)
                    if not waiter.done():
                        waiter.set_exception(ClientError(str(data.get("message", ""))))
                    break
            return
        if event.turn_id == 0:
            # Unsolicited server errors are connection/control failures, not a
            # new root turn. Do not drop them silently when no renderer exists.
            if event.type == "error":
                self._add_message(
                    "System",
                    f"[red]{_escape_markup(data.get('message', 'Server error'))}[/red]",
                )
            return
        stream = self._turns.get(event.turn_id)
        if stream is None:
            return
        await stream.handle(event)
        if event.type == "done":
            self._turns.pop(event.turn_id, None)
            self._turn_owners.pop(event.turn_id, None)
            if self._active_client_turn == event.turn_id:
                self._active_client_turn = None

    async def _answer_permission(self, event) -> None:
        assert self.client is not None
        # "AUTO" sub-mode for AGENTS mode: auto-approve tool permissions for the
        # lifetime of the TUI session. The toggle is UI-owned and does not
        # change the server's permission policy.
        if self.auto_approve_permissions and str(self.status.get("mode")) == "agent":
            await self.client.respond_permission(
                str(event.data.get("id", "")), "session"
            )
            return
        async with self._permission_lock:
            decision = await self.push_screen_wait(
                PermissionScreen(str(event.data.get("description", "")))
            )
        await self.client.respond_permission(str(event.data.get("id", "")), decision)

    async def _answer_question(self, event) -> None:
        assert self.client is not None
        async with self._permission_lock:
            answers = await self.push_screen_wait(
                QuestionScreen(list(event.data.get("questions") or []))
            )
        await self.client.respond_question(str(event.data.get("id", "")), answers)

    async def _turn_finished(self, stream: TurnStream, event) -> None:
        """Reload authoritative session state after the server's post-done save."""
        if self.current_session_id and self.client is not None:
            try:
                raw = await self.client.get_session(self.current_session_id)
                self._apply_session_state(raw, clear_view=False)
                await self._refresh_state()
            except ClientError as exc:
                logger.warning("Failed to refresh completed turn: %s", exc)
        self.query_one("#chat-input", Input).disabled = False
        self.query_one("#chat-input", Input).focus()

    def _fail_active_turns(self, message: str) -> None:
        for waiters in self._control_waiters.values():
            while waiters:
                waiter = waiters.pop(0)
                if not waiter.done():
                    waiter.set_exception(ClientError(message))
        self._sending_turn = False
        for stream in self._turns.values():
            stream.interrupted = True
            stream.mark_interrupted()
            stream.close()
        self._turns.clear()
        self._turn_owners.clear()
        self._active_client_turn = None
        if self.is_mounted:
            chat_input = self.query_one("#chat-input", Input)
            chat_input.disabled = False
            if self._turn_user_text and not chat_input.value:
                chat_input.value = self._turn_user_text
            chat_input.focus()

    # -------------------------------------------------------------- input / keys

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._hide_command_suggestions()
        text = event.value.strip()
        if not text:
            return
        self.query_one("#chat-input").value = ""
        self._remove_welcome()
        if text.startswith("/"):
            self._handle_command(text)
        else:
            self._handle_user_message(text)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "chat-input":
            return
        text = event.value
        matches = (
            [command for command in COMMANDS if command.startswith(text.lower())]
            if text.startswith("/") and not any(c.isspace() for c in text)
            else []
        )
        self._update_command_suggestions(matches)

    def on_input_blurred(self, event: Input.Blurred) -> None:
        if event.input.id == "chat-input":
            self._hide_command_suggestions()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "command-suggestions":
            return
        index = event.list_view.index
        if index is not None and 0 <= index < len(self._command_matches):
            self._accept_command_suggestion(self._command_matches[index])

    def on_key(self, event: events.Key) -> None:
        if (
            not self._command_matches
            and self._response_active()
            and event.key in ("ctrl+i", "tab")
        ):
            self.action_interrupt()
            event.stop()
            event.prevent_default()
            return
        if not self._command_matches:
            return
        suggestions = self.query_one("#command-suggestions", ListView)
        if event.key == "down":
            self._suggestion_index = (self._suggestion_index + 1) % len(
                self._command_matches
            )
            suggestions.index = self._suggestion_index
            event.stop()
            event.prevent_default()
        elif event.key == "up":
            self._suggestion_index = (self._suggestion_index - 1) % len(
                self._command_matches
            )
            suggestions.index = self._suggestion_index
            event.stop()
            event.prevent_default()
        elif event.key == "tab":
            self._accept_command_suggestion(
                self._command_matches[self._suggestion_index]
            )
            event.stop()
            event.prevent_default()
        elif event.key == "escape":
            self._hide_command_suggestions()
            event.stop()
            event.prevent_default()

    def _update_command_suggestions(self, matches: list[str]) -> None:
        if not matches:
            self._hide_command_suggestions()
            return
        self._command_matches = matches
        self._suggestion_index = 0
        suggestions = self.query_one("#command-suggestions", ListView)
        suggestions.clear()
        for command in matches:
            suggestions.append(ListItem(Label(command)))
        suggestions.index = 0
        suggestions.styles.display = "block"

    def _hide_command_suggestions(self) -> None:
        self._command_matches = []
        self._suggestion_index = 0
        suggestions = self.query_one("#command-suggestions", ListView)
        suggestions.clear()
        suggestions.styles.display = "none"

    def _accept_command_suggestion(self, command: str) -> None:
        chat_input = self.query_one("#chat-input", Input)
        chat_input.value = f"{command} "
        chat_input.cursor_position = len(chat_input.value)
        self._hide_command_suggestions()
        chat_input.focus()

    def on_click(self, event: Click) -> None:
        if event.button != 2:
            return
        widget = event.widget
        if widget and "message" in widget.classes:
            clean = self._copyable_text(widget)
            if clean:
                self.copy_to_clipboard(clean)
                self.notify("Copied to clipboard", timeout=2)

    # ---------------------------------------------------------------- commands

    def _start_command(self, awaitable) -> None:
        """Run a command coroutine and surface failures in the chat log."""
        if not inspect.isawaitable(awaitable):
            return

        async def runner() -> None:
            try:
                await awaitable
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Command failed: %s", exc, exc_info=True)
                self._add_message("System", f"[red]{_escape_markup(exc)}[/red]")

        self.run_worker(runner(), exclusive=False, group="commands")

    def _handle_command(self, text: str) -> None:
        parts = text.split(maxsplit=1)
        command = parts[0].lower()
        argument = parts[1] if len(parts) > 1 else ""
        if command == "/help":
            self._show_help()
        elif command == "/clear":
            self._start_command(self.clear_conversation())
        elif command == "/home":
            self._start_command(self.go_home())
        elif command == "/models":
            if argument:
                self._start_command(self._switch_model(argument))
            else:
                self._start_command(self._show_model_picker())
        elif command == "/model":
            self._start_command(self._handle_model_switch(text))
        elif command == "/config":
            self._start_command(self._handle_config())
        elif command == "/servers":
            self._handle_server_command(text)
        elif command == "/mode":
            self._start_command(self._handle_mode(text.split()))
        elif command == "/profile":
            self._handle_profile_command(text)
        elif command == "/context":
            self._handle_context()
        elif command == "/mcp":
            self._handle_mcp_command(text)
        elif command == "/sessions":
            self._handle_sessions_command(text)
        elif command == "/offline":
            self._start_command(self._handle_offline())
        elif command == "/dry-run":
            self._start_command(self._handle_dry_run())
        elif command == "/workspace":
            self._handle_workspace_command(text)
        elif command == "/voice":
            self._handle_voice()
        else:
            self._add_message(
                "System",
                f"Unknown command: [bold]{_escape_markup(command)}[/bold]. Type /help for commands.",
            )

    def _show_help(self) -> None:
        self._add_message(
            "System",
            "Available commands:\n"
            "  /models [name] · /model large|small|add|remove|list|set-large|set-small\n"
            "  /config · /context · /mode [ask|agent|chat|plan]\n"
            "  /servers add|list|remove|default|switch|<name> use-model\n"
            "  /mcp add|list|edit|remove · /profile list|load|create\n"
            "  /sessions [new|list|switch|delete|rename|purge]\n"
            "  /workspace list|set|unset · /offline · /dry-run\n"
            "  /clear · /home · /voice · /help\n"
            "  Ctrl+Q quit · Ctrl+I interrupt · Ctrl+L clear · Ctrl+C copy",
        )

    def _handle_sessions_command(self, text: str) -> None:
        parts = text.split(maxsplit=2)
        sub = parts[1].lower() if len(parts) > 1 else ""
        argument = parts[2] if len(parts) > 2 else ""
        if not sub or sub == "list":
            self._start_command(self._show_sessions_screen())
        elif sub == "new":
            self._start_command(self._sessions_new())
        elif sub == "switch" and argument:
            self._start_command(self._sessions_switch(argument))
        elif sub == "delete" and argument:
            self._start_command(self._sessions_delete(argument))
        elif sub == "rename" and argument:
            target, _, name = argument.partition(" ")
            if name:
                self._start_command(self._sessions_rename(target, name))
            else:
                self._sessions_usage()
        elif sub == "purge":
            self._start_command(self._sessions_purge(argument.strip() or None))
        else:
            self._sessions_usage()

    def _sessions_usage(self) -> None:
        self._add_message(
            "System",
            "Usage: /sessions [new|list|switch <id>|delete <id>|rename <id> <name>|purge [server]]",
        )

    def _handle_workspace_command(self, text: str) -> None:
        parts = text.split(maxsplit=2)
        sub = parts[1].lower() if len(parts) > 1 else ""
        argument = parts[2] if len(parts) > 2 else ""
        if sub == "list":
            self._start_command(self._workspace_list())
        elif sub == "set" and argument:
            self._start_command(self._workspace_set(argument))
        elif sub == "unset":
            self._start_command(self._workspace_unset())
        else:
            self._add_message("System", "Usage: /workspace list|set <path>|unset")

    def _handle_profile_command(self, text: str) -> None:
        parts = text.split(maxsplit=2)
        sub = parts[1].lower() if len(parts) > 1 else ""
        argument = parts[2] if len(parts) > 2 else ""
        if sub == "list":
            self._start_command(self._profile_list())
        elif sub == "load" and argument:
            self._start_command(self._profile_load(argument))
        elif sub == "create" and argument:
            self._start_command(self._profile_create(argument))
        else:
            self._add_message(
                "System", "Usage: /profile list|load <name>|create <name>"
            )

    def _handle_mcp_command(self, text: str) -> None:
        parts = text.split(maxsplit=2)
        sub = parts[1].lower() if len(parts) > 1 else ""
        argument = parts[2] if len(parts) > 2 else ""
        if sub == "add":
            self._start_command(self._mcp_add())
        elif sub == "list":
            self._start_command(self._mcp_list())
        elif sub == "edit" and argument:
            self._start_command(self._mcp_edit(argument))
        elif sub == "remove" and argument:
            self._start_command(self._mcp_remove(argument))
        else:
            self._add_message(
                "System", "Usage: /mcp add|list|edit <name>|remove <name>"
            )

    def _handle_server_command(self, text: str) -> None:
        parts = text.split(maxsplit=2)
        sub = parts[1].lower() if len(parts) > 1 else ""
        argument = parts[2].strip() if len(parts) > 2 else ""
        if sub == "add" and argument:
            name, _, url = argument.partition(" ")
            url = url.strip()
            if name and url:
                self._start_command(self._server_add(name, url))
            else:
                self._add_message("System", "Usage: /servers add <name> <url>")
        elif sub == "list":
            self._start_command(self._server_list())
        elif sub == "remove" and argument:
            self._start_command(self._server_remove(argument))
        elif sub == "default" and argument:
            self._start_command(self._server_default(argument))
        elif sub == "switch" and argument:
            self._start_command(self._server_switch(argument))
        elif argument:
            action, _, model = argument.partition(" ")
            model = model.strip()
            if action == "use-model" and model:
                self._start_command(self._server_set_default_model(sub, model))
            else:
                self._server_usage()
        else:
            self._server_usage()

    def _server_usage(self) -> None:
        self._add_message(
            "System",
            "Usage: /servers add <name> <url>|list|remove <name>|default <name>|switch <name>|<name> use-model <model>",
        )

    # ------------------------------------------------------------- turn control

    def _handle_user_message(self, text: str) -> None:
        if not self._startup_complete or self.client is None:
            self.notify("Server is still starting", severity="warning")
            return
        if self._response_active():
            self.notify("Interrupt the current response first", severity="warning")
            return
        timestamp = datetime.now(timezone.utc).isoformat()
        self._turn_id += 1
        self._turn_user_index = len(self.messages)
        self._turn_user_text = text
        self.messages.append(Message(role="user", content=text, timestamp=timestamp))
        chat_log = self.query_one("#chat-log")
        title = f"[{self._role_color('You')}]{self._role_icon('You')} You[/{self._role_color('You')}]"
        formatted = self._format_timestamp(timestamp)
        if formatted:
            title += f" [dim]· {formatted}[/dim]"
        static = Static(self._flat(Markdown(text), title), classes="message")
        static.plain_text = text
        chat_log.mount(static)
        chat_log.scroll_end(animate=False)
        self.query_one("#chat-input", Input).disabled = True
        self._outgoing.put_nowait({"owner": self._turn_id, "text": text})

    def _response_active(self) -> bool:
        return bool(
            getattr(self, "_active_client_turn", None) is not None
            or getattr(self, "_sending_turn", False)
            or getattr(self, "_turns", None)
            or (
                getattr(self, "_outgoing", None) is not None
                and not self._outgoing.empty()
            )
        )

    def _rollback_interrupted_turn(self, turn_id: int) -> bool:
        """Remove only the matching local prompt; the server rolls back its own."""
        if self._turn_id != turn_id:
            return False
        index = self._turn_user_index
        if (
            index is None
            or not 0 <= index < len(self.messages)
            or self.messages[index].role != "user"
            or self.messages[index].content != self._turn_user_text
        ):
            return False
        del self.messages[index:]
        return True

    def action_interrupt(self) -> None:
        if not self._response_active():
            self.notify("No response to interrupt", severity="warning", timeout=2)
            return
        turn_id = self._turn_id
        user_text = self._turn_user_text
        client_turn = self._active_client_turn
        if client_turn is not None:
            stream = self._turns.get(client_turn)
            if stream is not None:
                stream.interrupted = True
                stream.mark_interrupted()
        screen = self.screen
        if isinstance(screen, PermissionScreen):
            screen.dismiss("deny")
        elif isinstance(screen, QuestionScreen):
            screen.dismiss(None)
        if self.client is not None:
            if self._sending_turn or self._active_client_turn is None:
                self._interrupt_while_sending = True
            else:
                self._start_command(self.client.interrupt())
        self._rollback_interrupted_turn(turn_id)
        if user_text:
            chat_input = self.query_one("#chat-input", Input)
            chat_input.value = user_text
            chat_input.disabled = False
            chat_input.focus()
        self.notify("Interrupted — prompt restored", timeout=2)

    def action_clear_chat(self) -> None:
        self._start_command(self.clear_conversation())

    def action_go_home(self) -> None:
        self._start_command(self.go_home())

    def action_copy_last_message(self) -> None:
        for widget in reversed(list(self.query(".message"))):
            clean = self._copyable_text(widget)
            if clean:
                self.copy_to_clipboard(clean)
                self.notify("Copied to clipboard", timeout=2)
                return
        self.notify("No message to copy", severity="warning", timeout=2)

    # -------------------------------------------------------------------- voice

    def _handle_voice(self) -> None:
        if self._voice_active:
            self._voice_active = False
            if self._voice_stop_event is not None:
                self._voice_stop_event.set()
            self.update_header()
            self._add_message("System", "🎙 Voice mode [bold]disabled[/bold].")
            return
        if self._voice_engine is None:
            from .voice import VoiceEngine

            self._voice_engine = VoiceEngine(
                whisper_model_size=self.config.voice_whisper_model,
                piper_model_path=self.config.voice_piper_model,
                sample_rate=self.config.voice_sample_rate,
                frame_duration_ms=self.config.voice_frame_duration_ms,
                vad_aggressiveness=self.config.voice_vad_aggressiveness,
                silence_timeout_ms=self.config.voice_silence_timeout_ms,
                max_record_seconds=self.config.voice_max_record_seconds,
            )
        self._voice_active = True
        self._voice_stop_event = threading.Event()
        self.update_header()
        self._add_message(
            "System", "🎙 Voice mode [bold]enabled[/bold]. Re-enter /voice to exit."
        )
        self._run_voice_loop()

    @work(exclusive=False, group="voice")
    async def _run_voice_loop(self) -> None:
        engine = self._voice_engine
        chat_log = self.query_one("#chat-log")
        try:
            await asyncio.to_thread(engine.load)
        except RuntimeError as exc:
            self._voice_active = False
            self.update_header()
            self._add_message(
                "System", f"[red]Voice mode error: {_escape_markup(exc)}[/red]"
            )
            return
        while self._voice_active:
            stick = at_bottom(chat_log)
            listening = Static("🎙 [bold]Listening…[/bold]", classes="message")
            await chat_log.mount(listening)
            scroll_if_needed(chat_log, stick)
            try:
                audio_path = await asyncio.to_thread(
                    engine.record, self._voice_stop_event
                )
            except Exception as exc:
                listening.remove()
                self._add_message(
                    "System", f"[red]Recording error: {_escape_markup(exc)}[/red]"
                )
                await asyncio.sleep(1)
                continue
            listening.remove()
            if not self._voice_active:
                break
            if audio_path is None:
                continue
            try:
                text = await asyncio.to_thread(engine.transcribe, audio_path)
            except Exception as exc:
                self._add_message(
                    "System", f"[red]Transcription error: {_escape_markup(exc)}[/red]"
                )
                continue
            finally:
                import os

                try:
                    os.remove(audio_path)
                except OSError:
                    logger.debug(
                        "Failed to remove temporary voice recording", exc_info=True
                    )
            if not text or not self._voice_active:
                continue
            self._handle_user_message(text)
            await asyncio.sleep(0.3)
            while self._response_active() and self._voice_active:
                await asyncio.sleep(0.2)
            if not self._voice_active:
                break
            last_assistant = next(
                (m.content for m in reversed(self.messages) if m.role == "assistant"),
                None,
            )
            if last_assistant:
                try:
                    await asyncio.to_thread(engine.speak, last_assistant)
                except Exception as exc:
                    self._add_message(
                        "System", f"[red]TTS error: {_escape_markup(exc)}[/red]"
                    )

    async def _verify_offline_after_start(self) -> None:
        while not self._startup_complete and not self._closing:
            await asyncio.sleep(0.1)
        if self._startup_complete:
            await self._verify_offline()


# Backwards-compatible module-level rendering import for existing tests/users.
_history_entries = _history_entries


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="oli — Multi-Backend AI Chat TUI")
    parser.add_argument("--model", default=None, help="Model to use")
    parser.add_argument(
        "--url",
        default=None,
        help="Backend server URL (default: saved host or settings)",
    )
    parser.add_argument("--profile", default=None, help="Agent profile to load")
    resume = parser.add_mutually_exclusive_group()
    resume.add_argument(
        "--resume-last", action="store_true", help="Resume the most recent session"
    )
    resume.add_argument(
        "-s", "--load-session", default=None, help="Load a specific session UUID"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview destructive actions"
    )
    parser.add_argument("--offline", action="store_true", help="Enable offline mode")
    parser.add_argument(
        "--no-offline", action="store_true", help="Disable offline mode"
    )
    parser.add_argument(
        "--verify-offline",
        action="store_true",
        help="Verify outbound-call configuration",
    )
    parser.add_argument("--use-pool", action="store_true", help="Enable agent pooling")
    return parser


def main() -> None:
    args = _build_arg_parser().parse_args()
    profile = args.profile
    if profile is None:
        manager = SettingsManager()
        settings = manager.load()
        profile = (
            settings.get("session", {}).get("default_profile", "default") or "default"
        )
    offline = None
    if args.offline:
        offline = True
    if args.no_offline:
        offline = False
    print("starting server...", flush=True)
    server = PrivateServer(
        model=args.model,
        url=args.url,
        profile=profile,
        dry_run=args.dry_run,
        offline=offline,
        use_pool=args.use_pool,
    )

    async def _launch() -> OliBot:
        try:
            await server.start()
        except ServerError as exc:
            raise SystemExit(f"Failed to start server: {exc}") from exc
        app = OliBot(
            model=args.model,
            base_url=args.url,
            profile=profile,
            resume_last=args.resume_last,
            load_session=args.load_session,
            dry_run=args.dry_run,
            use_pool=args.use_pool,
            offline=offline,
            server=server,
        )
        app._verify_offline_on_mount = args.verify_offline
        try:
            await app.run_async()
        finally:
            await server.stop()
        return app

    app = asyncio.run(_launch())
    print(f"\n{LOGO}\n")
    print(f"Resume this session with: -s {app.current_session_id} or --resume-last")


if __name__ == "__main__":
    main()
