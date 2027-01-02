"""Typed-client command operations for the Textual frontend.

The mixin deliberately contains no Textual widget construction beyond the
existing modal screens.  ``OliBot`` supplies client/state/rendering helpers.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from textual.app import App

from .client import ClientError
from .models import HostConfig
from .remote import (
    flat_to_nested,
    nested_to_flat,
    session_id_from_state,
    session_messages_from_state,
    session_todos_from_state,
)
from .screens import (
    ConfigScreen,
    ConfirmScreen,
    MCPSetupScreen,
    ModelPicker,
    PermissionScreen,
    ServerListScreen,
    SessionListScreen,
    WorkspaceListScreen,
)
from .sessions import is_sensitive_path


def _esc(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("[", "\\[")


class ClientCommands(App):
    """Async slash-command implementations backed only by ``OliClient``."""

    async def _refresh_state(self, *, include_session: bool = False) -> None:
        client = self.client
        if client is None:
            return
        session_id = self.current_session_id or None
        status, flat, workspace, servers, mcp, profiles = await self._gather_state(
            session_id
        )
        self.status = status
        self.settings = flat_to_nested(flat, self.settings)
        self.config = self.settings_manager.to_appconfig(self.settings)
        self.workspace = workspace
        self.servers = servers
        self.mcp_servers = mcp
        self.profiles = profiles
        self.model_size = str(status.get("tier") or "large")
        self.context_tokens = int(status.get("context_tokens") or 0)
        self.context_estimated = bool(status.get("context_estimated"))
        self.total_tokens = int(status.get("total_tokens") or 0)
        self.tokens_estimated = bool(status.get("total_tokens_estimated"))
        if include_session and self.current_session_id:
            raw = await client.get_session(self.current_session_id)
            self._apply_session_state(raw, clear_view=False)
        self._update_right_panel()
        self.update_header()

    async def _gather_state(self, session_id: str | None):
        import asyncio

        return await asyncio.gather(
            self.client.status(session_id=session_id),
            self.client.get_config(),
            self.client.get_workspace(),
            self.client.list_servers(),
            self.client.list_mcp(),
            self.client.list_profiles(),
        )

    def _apply_session_state(self, state: dict, *, clear_view: bool = True) -> None:
        session_id = session_id_from_state(state)
        session_changed = bool(session_id and session_id != self.current_session_id)
        if session_id:
            self.current_session_id = session_id
            if self.client is not None:
                self.client.session_id = session_id
        self.messages = session_messages_from_state(state)
        session = (
            state.get("session") if isinstance(state.get("session"), dict) else state
        )
        self.total_tokens = int(
            state.get("total_tokens", session.get("total_tokens", 0)) or 0
        )
        self.tokens_estimated = bool(
            state.get(
                "total_tokens_estimated", session.get("total_tokens_estimated", False)
            )
        )
        self._root_todos = session_todos_from_state(state)
        if session_changed or clear_view:
            self._stop_sub_tree_timer()
            self._sub_agent_frames.clear()
            self._sub_runs = self._sub_agent_frames.runs
            self._sync_sub_agent_tree()
        if clear_view:
            self.query_one("#chat-log").remove_children()
            self._clear_todo_widget()
            self._restore_todos(self._root_todos)
            self._restore_history()
        else:
            self._restore_todos(self._root_todos)

    async def _bind_new_session(self, state: dict) -> None:
        session_id = session_id_from_state(state)
        if not session_id:
            raise ClientError("Server did not return a session ID")
        self.current_session_id = session_id
        self.client.session_id = session_id
        # Bind without clearing: REST already created the session with its
        # initial system message and usage metadata.
        await self._control_action("load", self.client.load(session_id))
        raw = await self.client.get_session(session_id)
        self._apply_session_state(raw, clear_view=True)
        await self._refresh_state()

    async def _load_session_target(self, target: str) -> None:
        state = await self.client.switch_session(target)
        session_id = session_id_from_state(state)
        if not session_id:
            raise ClientError("Server did not return a session ID")
        await self._control_action("load", self.client.load(session_id))
        self._apply_session_state(state, clear_view=True)
        await self._refresh_state()

    def _server_name(self) -> str:
        return str(self.status.get("server") or "default")

    def _refresh_context_tokens(self, render: bool = True) -> None:
        self.context_tokens = int(self.status.get("context_tokens") or 0)
        self.context_estimated = bool(self.status.get("context_estimated"))
        if render:
            self.update_header()

    # ------------------------------------------------------------------ sessions

    async def _sessions_new(self) -> None:
        if self._response_active():
            return
        await self._bind_new_session(await self.client.create_session())
        self._add_message("System", "New session created.")

    async def _match_session_id(self, prefix: str) -> str | None:
        sessions = await self.client.list_sessions()
        matches = [s["id"] for s in sessions if s["id"].startswith(prefix)]
        if not matches:
            self._add_message(
                "System", f"[red]No session matching '{_esc(prefix)}'.[/red]"
            )
            return None
        if len(matches) > 1:
            self._add_message(
                "System",
                f"[red]Multiple sessions match '{_esc(prefix)}': "
                f"{', '.join(m[:8] for m in matches)}[/red]",
            )
            return None
        return matches[0]

    async def _sessions_list(self) -> None:
        sessions = await self.client.list_sessions()
        if not sessions:
            self._add_message(
                "System",
                f"No saved sessions for server [bold]{_esc(self._server_name())}[/bold].",
            )
            return
        lines = []
        for session in sessions:
            marker = " *" if session["id"] == self.current_session_id else ""
            updated = str(session.get("updated_at", ""))[:16].replace("T", " ")
            lines.append(
                f"  {marker}[bold]{session['id'][:8]}[/bold] — "
                f"{_esc(session.get('name', ''))} "
                f"({session.get('msg_count', 0)} msgs, updated {updated})"
            )
        self._add_message(
            "System",
            f"Sessions for [bold]{_esc(self._server_name())}[/bold]:\n"
            + "\n".join(lines),
        )

    async def _show_sessions_screen(self) -> None:
        sessions = await self.client.list_sessions()
        if not sessions:
            await self._sessions_list()
            return
        result = await self.push_screen_wait(
            SessionListScreen(sessions, self.current_session_id)
        )
        if result is None:
            return
        action = result[0]
        if action == "switch" and not self._response_active():
            await self._sessions_switch(result[1])
        elif action == "delete" and not self._response_active():
            await self._sessions_delete(result[1])
        elif action == "rename":
            await self._sessions_rename(result[1], result[2])

    async def _sessions_switch(self, target: str) -> None:
        if self._response_active():
            return
        session_id = await self._match_session_id(target)
        if session_id is None:
            return
        if session_id == self.current_session_id:
            self._add_message("System", "Already in this session.")
            return
        await self._load_session_target(session_id)
        name = self.status.get("session_name") or session_id[:8]
        self._add_message("System", f"Switched to session [bold]{_esc(name)}[/bold].")

    async def _sessions_delete(self, target: str) -> None:
        if self._response_active():
            return
        session_id = await self._match_session_id(target)
        if session_id is None:
            return
        was_current = session_id == self.current_session_id
        result = await self.client.delete_session(session_id)
        self._add_message("System", f"Session [bold]{session_id[:8]}[/bold] deleted.")
        if was_current:
            new_id = str(result.get("session_id") or "")
            if not new_id:
                raise ClientError("Server did not return a replacement session ID")
            await self._bind_new_session({"session_id": new_id})
            self._add_message(
                "System", "Current session was deleted. New session created."
            )

    async def _sessions_rename(self, target: str, name: str) -> None:
        session_id = await self._match_session_id(target)
        if session_id is None:
            return
        await self.client.rename_session(session_id, name)
        self._add_message(
            "System",
            f"Session [bold]{session_id[:8]}[/bold] renamed to [bold]{_esc(name)}[/bold].",
        )

    async def _sessions_purge(self, server: str | None = None) -> None:
        if self._response_active():
            return
        if server:
            title = f"Delete ALL sessions for server '{server}'?"
            message = f"This will permanently delete every saved session for [bold]{_esc(server)}[/bold].\nThis cannot be undone."
        else:
            title = "Delete ALL sessions?"
            message = "This will permanently delete every saved session.\nThis cannot be undone."
        result = await self.push_screen_wait(ConfirmScreen(title, message))
        if result != "yes":
            self._add_message("System", "Purge cancelled.")
            return
        state = await self.client.purge_sessions(server)
        count = state.get("deleted", 0)
        await self._bind_new_session(state)
        self._add_message(
            "System",
            f"Purge complete. [bold]{count}[/bold] session(s) deleted. New session created.",
        )

    # ----------------------------------------------------------------- workspace

    async def _workspace_list(self) -> None:
        state = await self.client.get_workspace()
        self.workspace = state
        current = Path(state["current"]) if state.get("current") else None
        workspaces = [Path(path) for path in state.get("workspaces", [])]
        result = await self.push_screen_wait(WorkspaceListScreen(current, workspaces))
        if result:
            await self._do_workspace_set(str(result))

    async def _do_workspace_set(self, path_str: str) -> None:
        path = Path(path_str.strip()).expanduser().resolve()
        if not path.is_dir():
            self._add_message(
                "System", f"[red]Not a valid directory: {_esc(path)}[/red]"
            )
            return
        permission = None
        if is_sensitive_path(path):
            decision = await self.push_screen_wait(
                PermissionScreen(f"Set workspace to potentially sensitive path: {path}")
            )
            if decision == "deny":
                self._add_message(
                    "System",
                    f"Workspace set denied for sensitive path: [bold red]{_esc(path)}[/bold red]",
                )
                return
            permission = decision
        self.workspace = await self.client.set_workspace(str(path), permission)
        await self._refresh_state()
        self._add_message(
            "System", f"Workspace set to: [bold green]{_esc(path)}[/bold green]"
        )

    async def _workspace_set(self, path_str: str) -> None:
        await self._do_workspace_set(path_str)

    async def _workspace_unset(self) -> None:
        self.workspace = await self.client.unset_workspace()
        await self._refresh_state()
        self._add_message(
            "System", "Workspace cleared. Read tools will always require permission."
        )

    # ------------------------------------------------------------ mode / toggles

    async def _handle_mode(self, parts: list[str]) -> None:
        if len(parts) < 2 or parts[1].lower() not in ("ask", "agent", "chat", "plan"):
            self._add_message(
                "System",
                "Usage: [bold]/mode [ask|agent|chat|plan][/bold]\n"
                "  [bold]ask[/bold]   — read-only tools enabled\n"
                "  [bold]agent[/bold] — all tools enabled\n"
                "  [bold]chat[/bold]  — no tools, simple chat\n"
                "  [bold]plan[/bold]  — research + notebook/todowrite tools",
            )
            return
        mode = parts[1].lower()
        result = await self.client.set_mode(mode)
        if self.current_session_id:
            await self._control_action(
                "load", self.client.load(self.current_session_id)
            )
        await self._refresh_state(include_session=True)
        dropped = int(result.get("messages_sanitized", 0))
        if dropped:
            self.notify(f"Reconciled {dropped} stale tool message(s) for mode switch.")
        self._add_message("System", f"Switched to [bold]{mode}[/bold] mode.")

    async def _handle_offline(self) -> None:
        self.status = await self.client.set_offline()
        await self._refresh_state()
        status = "enabled" if self.status.get("offline") else "disabled"
        self._add_message("System", f"Offline mode [bold]{status}[/bold].")

    async def _handle_dry_run(self) -> None:
        self.status = await self.client.set_dry_run()
        await self._refresh_state()
        status = "enabled" if self.status.get("dry_run") else "disabled"
        self._add_message("System", f"Dry-run mode [bold]{status}[/bold].")

    async def _verify_offline(self) -> None:
        result = await self.client.verify_offline()
        warnings = list(result.get("warnings") or [])
        if warnings:
            msg = (
                "[bold yellow]Offline verification warnings:[/bold yellow]\n"
                + "\n".join(f"  • {_esc(warning)}" for warning in warnings)
            )
        else:
            msg = "[bold green]Offline verification passed: no outbound calls configured.[/bold green]"
        self.notify(msg, severity="warning" if warnings else "information", timeout=10)
        self._add_message("System", msg)

    # ------------------------------------------------------------------ profiles

    async def _profile_list(self) -> None:
        self.profiles = await self.client.list_profiles()
        if not self.profiles:
            self._add_message("System", "No profiles found in profiles/ directory.")
            return
        lines = [f"  [bold]{_esc(p['name'])}[/bold]" for p in self.profiles]
        self._add_message("System", "Available profiles:\n" + "\n".join(lines))

    async def _profile_load(self, name: str) -> None:
        if self._response_active():
            return
        await self.client.load_profile(name)
        # Reload the profile-cleared server history into the independent
        # socket without deleting the saved session a second time.
        if self.current_session_id:
            await self._control_action(
                "load", self.client.load(self.current_session_id)
            )
        self.messages = []
        self._root_todos = []
        self.query_one("#chat-log").remove_children()
        self._clear_todo_widget()
        await self._refresh_state()
        self._add_message("System", f"Loaded profile: [bold]{_esc(name)}[/bold]")

    async def _profile_create(self, name: str) -> None:
        if self._response_active():
            return
        if not re.match(r"^[a-zA-Z0-9_-]+$", name):
            self._add_message(
                "System",
                "[red]Invalid profile name. Use letters, numbers, hyphens, and underscores only.[/red]",
            )
            return
        self._add_message(
            "System",
            f"Generating profile [bold]{_esc(name)}[/bold] with {_esc(self.status.get('model') or 'no model')}...",
        )
        result = await self.client.create_profile(name)
        content = str(result.get("content") or "")
        self._add_message(
            "System",
            f"Profile [bold]{_esc(name)}[/bold] created. Use [bold]/profile load {_esc(name)}[/bold] to activate it.",
        )
        if content:
            self._add_message("Assistant", content, body=self._markdown(content))
        await self._refresh_state()

    # ----------------------------------------------------------------------- MCP

    async def _mcp_add(self) -> None:
        result = await self.push_screen_wait(
            MCPSetupScreen(profile_name=str(self.status.get("profile") or ""))
        )
        if result is None:
            return
        config = {
            key: value for key, value in result.items() if key != "add_to_profile"
        }
        self.mcp_servers = await self.client.add_mcp(config)
        msg = f"MCP server [bold]{_esc(result['name'])}[/bold] added."
        if result.get("add_to_profile"):
            msg += await self._apply_mcp_profile_permission(result["name"])
        self._add_message("System", msg)

    async def _mcp_edit(self, name: str) -> None:
        servers = {server["name"]: server for server in await self.client.list_mcp()}
        if name not in servers:
            self._add_message(
                "System", f"[red]MCP server '{_esc(name)}' not found.[/red]"
            )
            return
        result = await self.push_screen_wait(
            MCPSetupScreen(
                existing=servers[name],
                profile_name=str(self.status.get("profile") or ""),
            )
        )
        if result is None:
            return
        config = {
            key: value for key, value in result.items() if key != "add_to_profile"
        }
        self.mcp_servers = await self.client.update_mcp(name, config)
        msg = f"MCP server [bold]{_esc(name)}[/bold] updated."
        if result.get("add_to_profile"):
            msg += await self._apply_mcp_profile_permission(name)
        self._add_message("System", msg)

    async def _mcp_list(self) -> None:
        self.mcp_servers = await self.client.list_mcp()
        if not self.mcp_servers:
            self._add_message("System", "No MCP servers configured.")
            return
        lines = []
        for server in self.mcp_servers:
            if server.get("transport") == "http":
                lines.append(
                    f"  [bold]{_esc(server['name'])}[/bold] — [green]http[/green] {_esc(server.get('url', ''))}"
                )
            else:
                lines.append(
                    f"  [bold]{_esc(server['name'])}[/bold] — [green]stdio[/green] "
                    f"{_esc(server.get('command', ''))} {_esc(' '.join(server.get('args') or []))}"
                )
            if server.get("env"):
                lines.append(f"    env: {', '.join(server['env'].keys())}=")
        self._add_message("System", "Configured MCP servers:\n" + "\n".join(lines))

    async def _mcp_remove(self, name: str) -> None:
        self.mcp_servers = await self.client.remove_mcp(name)
        self._add_message("System", f"MCP server [bold]{_esc(name)}[/bold] removed.")

    async def _apply_mcp_profile_permission(self, server_name: str) -> str:
        profile = str(self.status.get("profile") or "")
        if not profile or profile == "none":
            return "\n[yellow]No active profile to update.[/yellow]"
        result = await self.client.allow_profile_mcp(profile, server_name)
        pattern = str(result.get("pattern") or f"{server_name}__*")
        if result.get("blocked_by_deny"):
            return f"\n[yellow]Added [bold]{_esc(pattern)}[/bold], but a deny rule still blocks it.[/yellow]"
        if not result.get("already_allowed"):
            return f"\nAdded [bold]{_esc(pattern)}[/bold] to [bold]{_esc(profile)}[/bold] profile permissions."
        return f"\n[bold]{_esc(profile)}[/bold] profile already allows [bold]{_esc(pattern)}[/bold]."

    # -------------------------------------------------------------------- servers

    async def _bind_server_session(self, result: Any) -> None:
        new_id = str((result.get("status") or {}).get("session_id") or "")
        if new_id and new_id != self.current_session_id:
            await self._bind_new_session({"session_id": new_id})
        else:
            await self._refresh_state()

    async def _server_add(self, name: str, url: str) -> None:
        name, url = name.strip(), url.strip()
        if not url.startswith(("http://", "https://")):
            self._add_message(
                "System", "[red]URL must start with http:// or https://[/red]"
            )
            return
        result = await self.client.add_server(name, url)
        self.servers = result["servers"]
        await self._bind_server_session(result)
        self._add_message(
            "System", f"Server [bold]{_esc(name)}[/bold] added ({_esc(url)})."
        )

    async def _server_list(self) -> None:
        self.servers = await self.client.list_servers()
        if not self.servers:
            self._add_message("System", "No servers configured.")
            return
        hosts = [HostConfig(**server) for server in self.servers]
        self.push_screen(ServerListScreen(hosts), self._server_list_selected)

    def _server_list_selected(self, name: Optional[str]) -> None:
        if name:
            self._start_command(self._server_switch(name))

    async def _server_remove(self, name: str) -> None:
        result = await self.client.remove_server(name)
        self.servers = result["servers"]
        await self._bind_server_session(result)
        self._add_message("System", f"Server [bold]{_esc(name)}[/bold] removed.")

    async def _server_default(self, name: str) -> None:
        result = await self.client.set_default_server(name)
        await self._bind_server_session(result)
        self._add_message("System", f"Default server set to: [bold]{_esc(name)}[/bold]")

    async def _server_set_default_model(self, name: str, model: str) -> None:
        self.servers = await self.client.set_server_model(name, model)
        await self._refresh_state()
        self._add_message(
            "System",
            f"Default model for [bold]{_esc(name)}[/bold] set to: [bold]{_esc(model)}[/bold]",
        )

    async def _server_switch(self, name: str) -> None:
        if self._response_active():
            return
        result = await self.client.switch_server(name)
        await self._bind_server_session(result)
        url = (result.get("server") or {}).get("url", "")
        self._add_message(
            "System", f"Switched to server: [bold]{_esc(name)}[/bold] ({_esc(url)})"
        )

    # --------------------------------------------------------------------- models

    async def _show_model_picker(self) -> None:
        names = await self.client.list_available_models()
        if not names:
            self._add_message("System", "No models found for this backend.")
            return
        model = await self.push_screen_wait(
            ModelPicker(names, current=str(self.status.get("model") or ""))
        )
        if model:
            await self._switch_model(model)

    async def _switch_model(self, name: str) -> None:
        self.status = await self.client.set_model(name)
        await self._refresh_state()
        self._add_message("System", f"Switched to model: [bold]{_esc(name)}[/bold]")

    def _get_large_model(self) -> str:
        return str(self.status.get("large_model") or "")

    def _get_small_model(self) -> str:
        return str(self.status.get("small_model") or "")

    async def _handle_model_switch(self, text: str) -> None:
        parts = text.split(maxsplit=2)
        sub = parts[1].lower() if len(parts) > 1 else ""
        if sub == "add" and len(parts) > 2:
            await self._model_add(parts[2])
        elif sub == "remove" and len(parts) > 2:
            await self._model_remove(parts[2])
        elif sub == "set-large" and len(parts) > 2:
            await self._model_set_large(parts[2])
        elif sub == "set-small" and len(parts) > 2:
            await self._model_set_small(parts[2])
        elif sub == "list":
            await self._model_list()
        elif sub in ("large", "small"):
            model = (
                self._get_large_model() if sub == "large" else self._get_small_model()
            )
            if not model:
                self._add_message("System", f"[red]No {sub} model configured.[/red]")
                return
            self.status = await self.client.set_model_tier(sub)
            await self._refresh_state()
            self._add_message(
                "System", f"Switched to model: [bold]{_esc(model)}[/bold]"
            )
        else:
            self._add_message(
                "System",
                "Usage:\n"
                "  /model add <name> [--large|--small|--default]\n"
                "  /model remove <name>\n"
                "  /model list\n"
                "  /model large|small\n"
                "  /model set-large|set-small <model-name>",
            )

    async def _model_set_large(self, model: str) -> None:
        self.status = await self.client.set_tier_model("large", model)
        await self._refresh_state()
        self._add_message("System", f"Switched to model: [bold]{_esc(model)}[/bold]")

    async def _model_set_small(self, model: str) -> None:
        self.status = await self.client.set_tier_model("small", model)
        await self._refresh_state()
        self._add_message("System", f"Switched to model: [bold]{_esc(model)}[/bold]")

    async def _model_add(self, args: str) -> None:
        parts = args.split()
        if not parts:
            self._add_message(
                "System",
                "Usage: [bold]/model add <name> [--large|--small|--default][/bold]",
            )
            return
        name = parts[0]
        tier = None
        if len(parts) > 1:
            flag = parts[1].lower()
            if flag not in ("--large", "--small", "--default"):
                self._add_message(
                    "System",
                    "[red]Invalid flag. Use --large, --small, or --default.[/red]",
                )
                return
            tier = flag[2:]
        await self.client.add_model(name, name, tier)
        suffix = f" as [bold]{tier}[/bold] model" if tier else ""
        self._add_message(
            "System", f"Model [bold]{_esc(name)}[/bold] registered{suffix}."
        )

    async def _model_remove(self, model_name: str) -> None:
        result = await self.client.remove_model(model_name)
        removed = result.get("removed", model_name)
        self._add_message(
            "System",
            f"Model [bold]{_esc(model_name)}[/bold] (mapped to [bold]{_esc(removed)}[/bold]) removed.",
        )

    async def _model_list(self) -> None:
        result = await self.client.list_models()
        models = result.get("models") or {}
        if not models:
            self._add_message(
                "System",
                f"No registered models for server [bold]{_esc(result.get('server', ''))}[/bold].",
            )
            return
        lines = []
        for friendly, actual in sorted(models.items()):
            tier_hint = ""
            if actual == result.get("large_model"):
                tier_hint = " [green]→ large[/green]"
            elif actual == result.get("small_model"):
                tier_hint = " [green]→ small[/green]"
            elif actual == result.get("default_model"):
                tier_hint = " [green]→ default[/green]"
            lines.append(f"  [bold]{_esc(friendly)}[/bold] = {_esc(actual)}{tier_hint}")
        self._add_message(
            "System",
            f"Registered models for [bold]{_esc(result.get('server', ''))}[/bold]:\n"
            + "\n".join(lines),
        )

    # --------------------------------------------------------------------- config

    async def _handle_config(self) -> None:
        flat = await self.client.get_config()
        self.settings = flat_to_nested(flat, self.settings)
        screen = ConfigScreen(
            self.settings,
            auto_approve_permissions=getattr(self, "auto_approve_permissions", False),
        )
        result = await self.push_screen_wait(screen)
        if result is None:
            return
        # TUI-only toggle (not persisted). Applies for the lifetime of the TUI.
        self.auto_approve_permissions = bool(
            getattr(screen, "auto_approve_permissions", False)
        )
        await self.client.update_config(nested_to_flat(result))
        self.settings = result
        self.config = self.settings_manager.to_appconfig(result)
        if not self._voice_active:
            self._voice_engine = None
        await self._refresh_state()
        auto_note = " [bold]AUTO approvals ON[/bold] (agent mode)." if self.auto_approve_permissions else ""
        self._add_message(
            "System",
            "Settings saved to [bold]~/.config/oli/settings.json[/bold]." + auto_note,
        )

    async def clear_conversation(self) -> None:
        if self._response_active():
            return
        if self.current_session_id:
            await self._control_action(
                "clear", self.client.clear(session_id=self.current_session_id)
            )
        self.messages = []
        self.total_tokens = 0
        self.tokens_estimated = False
        self.context_tokens = 0
        self.query_one("#chat-log").remove_children()
        self._clear_todo_widget()
        await self._refresh_state()
        self._add_message("System", "Conversation cleared.")

    async def go_home(self) -> None:
        if self._response_active():
            return
        # Home is a view, not /clear: preserve server history and usage so the
        # next turn continues this session instead of starting from empty state.
        chat_log = self.query_one("#chat-log")
        chat_log.remove_children()
        await chat_log.mount(self._render_welcome())

    def _markdown(self, content: str):
        from rich.markdown import Markdown

        return Markdown(content)


__all__ = ["ClientCommands"]
