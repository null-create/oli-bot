"""UI-independent command operations and shared-state serialization."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..agent import Agent, sanitize_tool_history
from ..backends.upstream_manager import UpstreamManager
from ..config import AppConfig
from ..models import HostConfig, MCPServerConfig, Message
from ..sessions import (
    SCOPE_WORKSPACE_SENSITIVE,
    ConversationStore,
    WorkspaceManager,
    _message_to_dict,
    is_sensitive_path,
)
from ..settings import SettingsManager, _deep_merge
from .runtime import ServiceRuntime
from .turns import create_conversation, load_conversation, save_conversation

logger = logging.getLogger(__name__)


class OperationError(ValueError):
    """A command operation failed for a client-correctable reason."""


class StateBusy(OperationError):
    """A non-blocking mutation was requested during an active turn."""


class OperationNotFound(OperationError):
    """The requested server, session, model, or profile does not exist."""


class ServiceOperations:
    """Server-side equivalents of the TUI's slash commands.

    Mutations acquire the same lock as ``TurnRunner``. Callers that cannot
    wait (notably a WebSocket receive loop) use ``blocking=False`` and receive
    ``StateBusy`` instead of blocking interrupt/disconnect handling.
    """

    def __init__(
        self,
        runtime: ServiceRuntime | None = None,
        *,
        agent: Agent | None = None,
        config: AppConfig | None = None,
        lock: asyncio.Lock | None = None,
        store: ConversationStore | None = None,
        workspace_manager: WorkspaceManager | None = None,
        upstream_manager: UpstreamManager | None = None,
        settings_manager: SettingsManager | None = None,
    ) -> None:
        self.runtime = runtime
        self.agent = runtime.agent if runtime is not None else agent
        if self.agent is None:
            raise ValueError("ServiceOperations requires a runtime or agent")
        self.config = (
            runtime.config if runtime is not None else config or self.agent.config
        )
        self.lock = lock or (
            runtime.turn_lock if runtime is not None else asyncio.Lock()
        )
        self.store = store or (runtime.store if runtime is not None else None)
        self.workspace_manager = workspace_manager or (
            runtime.workspace_manager if runtime is not None else None
        )
        self._upstream_manager = upstream_manager or (
            runtime.upstream_manager if runtime is not None else None
        )
        self._settings_manager = settings_manager
        self._model_size = (
            runtime.model_size
            if runtime is not None
            else getattr(self.agent, "_operations_model_size", "large")
        )
        self.agent._operations_model_size = self._model_size
        if not hasattr(self.agent, "_session"):
            from ..sessions import Session

            self.agent._session = Session(workspace=None)
        self.messages: list[Message] = []
        self.current_session_id = ""
        self.total_tokens = 0
        self.tokens_estimated = False
        # Connection-scoped REST facades load their selected session only after
        # acquiring the mutation lock, avoiding stale read-before-lock snapshots.
        self._load_session_on_access = False

    def _require_store(self) -> ConversationStore:
        if self.store is None:
            raise OperationError("Session storage is not configured")
        return self.store

    def _require_workspaces(self) -> WorkspaceManager:
        if self.workspace_manager is None:
            raise OperationError("Workspace storage is not configured")
        return self.workspace_manager

    @property
    def settings_manager(self) -> SettingsManager:
        if self._settings_manager is None:
            self._settings_manager = SettingsManager()
        return self._settings_manager

    @property
    def upstream_manager(self) -> UpstreamManager:
        if self._upstream_manager is None:
            self._upstream_manager = UpstreamManager(config_path=None)
        return self._upstream_manager

    def _save_current_session(self) -> None:
        if not self.current_session_id:
            return
        self.current_session_id = save_conversation(
            self._require_store(),
            self.agent,
            self.server_name,
            self.current_session_id,
            self.messages,
            self.total_tokens,
            self.tokens_estimated,
        )

    def for_conversation(
        self,
        messages: list[Message],
        session_id: str = "",
        total_tokens: int = 0,
        tokens_estimated: bool = False,
    ) -> "ServiceOperations":
        """Return a connection-scoped facade sharing runtime and lock state."""
        operations = copy.copy(self)
        operations.messages = messages
        operations.current_session_id = session_id
        operations.total_tokens = total_tokens
        operations.tokens_estimated = tokens_estimated
        operations._load_session_on_access = False
        return operations

    def for_session_reference(self, session_id: str) -> "ServiceOperations":
        """Return a lazy facade for one client's selected persisted session."""
        from ..sessions import _validate_session_id

        operations = copy.copy(self)
        operations.current_session_id = _validate_session_id(session_id)
        operations.messages = []
        operations.total_tokens = 0
        operations.tokens_estimated = False
        operations._load_session_on_access = True
        return operations

    def for_saved_conversation(self, session_id: str) -> "ServiceOperations":
        """Load a persisted conversation for an explicitly scoped operation."""
        from ..sessions import _message_from_dict, _validate_session_id

        session_id = _validate_session_id(session_id)
        data = self._require_store().load_session(self.server_name, session_id)
        if data is None:
            raise OperationNotFound("Session not found")
        messages = [_message_from_dict(message) for message in data.get("messages", [])]
        return self.for_conversation(
            messages,
            session_id,
            int(data.get("total_tokens") or 0),
            bool(data.get("total_tokens_estimated")),
        )

    @property
    def server_name(self) -> str:
        if self.runtime is not None:
            return self.runtime.server_name
        active = self.upstream_manager.get_active()
        return active.name if active else "default"

    @property
    def model_size(self) -> str:
        if self.runtime is not None:
            return self.runtime.model_size
        return getattr(self.agent, "_operations_model_size", self._model_size)

    def _load_selected_session(self) -> None:
        if not self._load_session_on_access:
            return
        loaded = load_conversation(
            self._require_store(),
            self.agent,
            self.current_session_id,
            self.server_name,
        )
        self.current_session_id, messages, self.total_tokens, self.tokens_estimated = (
            loaded
        )
        self.messages[:] = messages
        # Consume the lazy load. In particular, switch_server must not try to
        # load the old session ID again after changing server namespaces.
        self._load_session_on_access = False

    async def mutate(
        self, operation: Callable[[], Any], *, blocking: bool = True
    ) -> Any:
        if blocking:
            async with self.lock:
                self._load_selected_session()
                return await self._invoke(operation)
        if self.lock.locked() or self.agent.generating:
            raise StateBusy("Cannot change shared state while a turn is running")
        # Lock.acquire() completes without suspending when unlocked. Re-check
        # after acquisition so a turn cannot slip in before the mutation.
        await self.lock.acquire()
        try:
            if self.agent.generating:
                raise StateBusy("Cannot change shared state while a turn is running")
            self._load_selected_session()
            return await self._invoke(operation)
        finally:
            self.lock.release()

    async def _invoke(self, operation: Callable[[], Any]) -> Any:
        result = operation()
        if hasattr(result, "__await__"):
            result = await result
        return result

    def status(self, messages: list[Message] | None = None) -> dict[str, Any]:
        if messages is None:
            self._load_selected_session()
        history = self.messages if messages is None else messages
        active = self.upstream_manager.get_active()
        profile = self.agent.profile_data
        manifest = profile.manifest if profile is not None else None
        try:
            app_version = version("oli-bot")
        except PackageNotFoundError:
            app_version = "0.1.0"
        if self.runtime is not None:
            large = self.runtime.get_large_model()
            small = self.runtime.get_small_model()
        else:
            large = self._configured_model("large")
            small = self._configured_model("small")
        try:
            context_tokens, context_estimated = self.agent.count_context_tokens(history)
        except Exception:
            logger.warning("Failed to count context tokens", exc_info=True)
            context_tokens, context_estimated = 0, True
        workspace = getattr(self.agent._session, "workspace", None)
        return {
            "backend": self.config.backend,
            "base_url": getattr(self.agent.backend, "base_url", None),
            "server": active.name if active else self.server_name,
            "server_url": active.url if active else None,
            "model": self.agent.backend.model,
            "tier": self.model_size,
            "large_model": large,
            "small_model": small,
            "mode": self.agent.mode,
            "profile": self.agent.profile_name,
            "profile_version": manifest.version if manifest else "",
            "version": app_version,
            "workspace": str(workspace) if workspace else None,
            "workspace_sensitive": bool(workspace and is_sensitive_path(workspace)),
            "offline": bool(self.config.offline_mode),
            "dry_run": bool(self.config.dry_run),
            "context_tokens": context_tokens,
            "context_estimated": context_estimated,
            "total_tokens": self.total_tokens,
            "total_tokens_estimated": self.tokens_estimated,
            "session_id": self.current_session_id,
            "turn_running": self.lock.locked() or self.agent.generating,
        }

    def _configured_model(self, tier: str) -> str:
        backend = self.config.backend
        if backend == "openai":
            return (
                self.config.openai_model
                if tier == "large"
                else self.config.openai_small_model
            )
        if backend == "huggingface":
            return (
                self.config.huggingface_model
                if tier == "large"
                else self.config.huggingface_small_model
            )
        if backend == "transformers":
            return (
                self.config.transformers_model
                if tier == "large"
                else self.config.transformers_small_model
                or self.config.transformers_model
            )
        active = self.upstream_manager.get_active()
        if active is not None:
            configured = active.large_model if tier == "large" else active.small_model
            if configured:
                return configured
        return (
            self.config.ollama_model
            if tier == "large"
            else self.config.ollama_small_model
        )

    def set_mode(
        self, mode: str, messages: list[Message] | None = None
    ) -> dict[str, Any]:
        history = self.messages if messages is None else messages
        before = len(history)
        cleaned = sanitize_tool_history(history)
        history[:] = cleaned
        self.agent.set_mode(mode)
        if self.current_session_id:
            self._save_current_session()
        return {"mode": self.agent.mode, "messages_sanitized": before - len(history)}

    async def list_available_models(self) -> list[str]:
        backend = self.config.backend
        try:
            if backend == "ollama":
                response = await self.agent.backend.client.list()
                names = [model.model for model in response.models if model.model]
            elif backend == "openai":
                names = [
                    model.id async for model in self.agent.backend.client.models.list()
                ]
            else:
                raise OperationError(
                    "Model listing is not supported for this backend; use the model registry"
                )
        except OperationError:
            raise
        except Exception as exc:
            raise OperationError(f"Error listing models: {exc}") from exc
        excluded = [
            item.strip()
            for item in self.config.model_filters.split(",")
            if item.strip()
        ]
        return [
            name
            for name in names
            if not any(exclusion in name for exclusion in excluded)
        ]

    def set_model(self, model: str) -> dict[str, Any]:
        name = model.strip()
        if not name:
            raise OperationError("Model is required")
        self.agent.backend.model = name
        if self.runtime is not None:
            self.runtime.backend.model = name
        return self.status()

    def set_model_tier(self, tier: str) -> dict[str, Any]:
        if tier not in ("large", "small"):
            raise OperationError("Tier must be 'large' or 'small'")
        if self.runtime is not None:
            model = self.runtime.get_model(tier)
        else:
            model = self._configured_model(tier)
        if not model:
            raise OperationError(f"No {tier} model configured")
        self._model_size = tier
        self.agent._operations_model_size = tier
        if self.runtime is not None:
            self.runtime.set_model_tier(tier)
        self.agent.backend.model = model
        return self.status()

    def set_tier_model(self, tier: str, model: str) -> dict[str, Any]:
        name = model.strip()
        if tier not in ("large", "small") or not name:
            raise OperationError("A tier and model are required")
        active = self.upstream_manager.get_active()
        if active is None:
            raise OperationError("No active server")
        if tier == "large":
            self.upstream_manager.set_large_model(active.name, name)
        else:
            self.upstream_manager.set_small_model(active.name, name)
        self._persist_model_settings(
            large=name if tier == "large" else "", small=name if tier == "small" else ""
        )
        return self.set_model_tier(tier)

    def _persist_model_settings(self, *, large: str = "", small: str = "") -> None:
        settings = self.settings_manager.load()
        backend = self.config.backend
        section = settings.setdefault(backend, {})
        if backend == "transformers":
            if large:
                section["model"] = large
                self.config.transformers_model = large
            if small:
                section["small_model"] = small
                self.config.transformers_small_model = small
        else:
            if large:
                section["large_model"] = large
            if small:
                section["small_model"] = small
            if backend == "openai":
                if large:
                    self.config.openai_model = large
                if small:
                    self.config.openai_small_model = small
            elif backend == "huggingface":
                if large:
                    self.config.huggingface_model = large
                if small:
                    self.config.huggingface_small_model = small
            elif backend == "ollama":
                if large:
                    self.config.ollama_model = large
                if small:
                    self.config.ollama_small_model = small
        self.settings_manager.save(settings)

    def _sync_config(self) -> None:
        self.agent.config = self.config
        self.agent.mcp_manager._offline_mode = self.config.offline_mode
        self.agent.mcp_manager.use_oauth = self.config.use_oauth
        gate = getattr(self.agent.mcp_manager, "_gate", None)
        if gate is not None:
            gate._config = self.config
        tools = getattr(self.agent.mcp_manager, "_builtin_tools", None)
        if tools is not None:
            tools._config = self.config

    def set_offline(self, enabled: bool | None = None) -> dict[str, Any]:
        self.config.offline_mode = (
            not self.config.offline_mode if enabled is None else bool(enabled)
        )
        self._sync_config()
        return self.status()

    def set_dry_run(self, enabled: bool | None = None) -> dict[str, Any]:
        self.config.dry_run = (
            not self.config.dry_run if enabled is None else bool(enabled)
        )
        self._sync_config()
        return self.status()

    def list_servers(self) -> list[dict[str, Any]]:
        return [
            dataclasses.asdict(server)
            for server in self.upstream_manager.list_servers()
        ]

    async def add_server(self, name: str, url: str) -> list[dict[str, Any]]:
        name, url = name.strip(), url.strip()
        if not name or not url.startswith(("http://", "https://")):
            raise OperationError("A name and an http(s) URL are required")
        backend = self.config.backend
        if backend == "ollama":
            ok, error = await UpstreamManager.validate_ollama_url(url)
        elif backend == "openai":
            ok, error = await UpstreamManager.validate_openai_url(url)
        else:
            raise OperationError(
                f"Adding servers is not supported for backend '{backend}'"
            )
        if not ok:
            raise OperationError(f"Failed to connect to {url}: {error}")
        will_be_first = not self.upstream_manager.list_servers()
        if will_be_first:
            self._save_current_session()
        first = self.upstream_manager.add_server(name, url)
        if first:
            self.agent.backend.set_base_url(url)
            self.new_session(save_current=False)
        return self.list_servers()

    def remove_server(self, name: str) -> list[dict[str, Any]]:
        target = next(
            (
                server
                for server in self.upstream_manager.list_servers()
                if server.name == name
            ),
            None,
        )
        if target is None:
            raise OperationNotFound(f"Server '{name}' not found")
        # Save before the active host changes so history stays in the old
        # server's session namespace.
        if target.active:
            self._save_current_session()
        removed = self.upstream_manager.remove_server(name)
        if removed.active:
            active = self.upstream_manager.get_active()
            if active is not None:
                self._activate_server(active)
            self.new_session(save_current=False)
        return self.list_servers()

    def switch_server(self, name: str) -> dict[str, Any]:
        target = next(
            (
                server
                for server in self.upstream_manager.list_servers()
                if server.name == name
            ),
            None,
        )
        if target is None:
            raise OperationNotFound(f"Server '{name}' not found")
        self._save_current_session()
        active = self.upstream_manager.switch_server(name)
        self._activate_server(active)
        self.new_session(save_current=False)
        return {"server": dataclasses.asdict(active), "status": self.status()}

    def _activate_server(self, active: HostConfig) -> None:
        # The caller has already switched UpstreamManager. Apply that active
        # host to the existing backend without switching the upstream twice.
        self.agent.backend.set_base_url(active.url)
        model = active.large_model or active.default_model
        if model:
            self.agent.backend.model = model
        if self.runtime is not None:
            self.runtime.backend.model = self.agent.backend.model

    def set_default_server(self, name: str) -> dict[str, Any]:
        return self.switch_server(name)

    def set_server_model(self, name: str, model: str) -> list[dict[str, Any]]:
        if not model.strip():
            raise OperationError("Model is required")
        self.upstream_manager.set_default_model(name, model)
        active = self.upstream_manager.get_active()
        if active is not None and active.name == name:
            self.agent.backend.model = model
        if self.config.backend == "ollama":
            self._persist_model_settings(large=model)
        if self.runtime is not None:
            self.runtime.backend.model = self.agent.backend.model
        return self.list_servers()

    def list_models(self) -> dict[str, Any]:
        active = self.upstream_manager.get_active()
        if active is None:
            raise OperationError("No active server")
        return {
            "server": active.name,
            "models": self.upstream_manager.list_models(active.name),
            "large_model": active.large_model,
            "small_model": active.small_model,
            "default_model": active.default_model,
        }

    def add_model(
        self, name: str, actual: str | None = None, tier: str | None = None
    ) -> dict[str, Any]:
        active = self.upstream_manager.get_active()
        if active is None:
            raise OperationError("No active server")
        if not name.strip():
            raise OperationError("Model name is required")
        if tier not in (None, "large", "small", "default"):
            raise OperationError("Tier must be large, small, or default")
        self.upstream_manager.add_model(active.name, name, actual or name, tier)
        return self.list_models()

    def remove_model(self, name: str) -> dict[str, Any]:
        active = self.upstream_manager.get_active()
        if active is None:
            raise OperationError("No active server")
        removed = self.upstream_manager.remove_model(active.name, name)
        return {**self.list_models(), "removed": removed}

    def effective_settings(self) -> dict[str, Any]:
        """Overlay live runtime values without discarding unknown settings."""
        settings = self.settings_manager.load()
        effective = _deep_merge(
            settings, self.settings_manager.from_appconfig(self.config)
        )
        for key in ("workspace", "session"):
            if key in settings:
                effective[key] = copy.deepcopy(settings[key])
        backend = self.config.backend
        section = effective.setdefault(backend, {})
        large = self.status()["large_model"]
        small = self.status()["small_model"]
        if backend == "transformers":
            if large:
                section["model"] = large
            section["small_model"] = small
        else:
            section["large_model"] = large
            section["small_model"] = small
        return effective

    def update_config(self, settings: dict[str, Any]) -> dict[str, Any]:
        config = self.settings_manager.to_appconfig(settings)
        if self.runtime is not None:
            self.runtime.reconfigure(config)
        self.config = config
        self.agent.config = config
        self.settings_manager.save(settings)
        if self.runtime is None:
            # Lightweight embedders get live scalar settings. Full backend
            # reconstruction requires the normal ServiceRuntime.
            self._sync_config()
        return self.status()

    def allow_mcp_server(self, profile_name: str, server_name: str) -> dict[str, Any]:
        """Allow an MCP tool pattern in a profile and reload it when active."""
        if not profile_name or profile_name == "none":
            raise OperationError("No active profile to update")
        pattern = f"{server_name}__*"
        before = self.agent.profile_manager.load_profile(profile_name)
        already_allowed = before.permission_enforcer.check_tool(
            f"{server_name}__example"
        )
        self.agent.profile_manager.allow_mcp_server(profile_name, server_name)
        after = self.agent.profile_manager.load_profile(profile_name)
        if profile_name == self.agent.profile_name:
            self.agent.load_profile(profile_name)
        return {
            "profile": profile_name,
            "pattern": pattern,
            "allowed": True,
            "already_allowed": already_allowed,
            "blocked_by_deny": not after.permission_enforcer.check_tool(
                f"{server_name}__example"
            ),
        }

    def list_profiles(self) -> list[dict[str, Any]]:
        result = []
        for name in self.agent.list_profiles():
            try:
                data = (
                    self.agent.profile_data
                    if name == self.agent.profile_name and self.agent.profile_data
                    else self.agent.profile_manager.load_profile(name)
                )
                manifest = data.manifest
                result.append(
                    {
                        "name": name,
                        "active": name == self.agent.profile_name,
                        "description": manifest.description,
                        "version": manifest.version,
                        "default_model_tier": manifest.default_model_tier,
                        "allow_tools": list(manifest.permissions.allow_tools),
                        "deny_tools": list(manifest.permissions.deny_tools),
                    }
                )
            except ValueError as exc:
                result.append(
                    {
                        "name": name,
                        "active": name == self.agent.profile_name,
                        "description": f"unavailable: {exc}",
                        "version": "",
                        "default_model_tier": "",
                        "allow_tools": [],
                        "deny_tools": [],
                    }
                )
        return result

    def load_profile(self, name: str) -> dict[str, Any]:
        self._save_current_session()
        self.agent.load_profile(name)
        self.messages[:] = [Message(role="system", content=self.agent.system_prompt)]
        self.total_tokens = 0
        self.tokens_estimated = False
        if self.current_session_id:
            self._save_current_session()
        else:
            self.current_session_id = create_conversation(
                self._require_store(), self.agent, self.server_name
            )
        settings = self.settings_manager.load()
        settings.setdefault("api_server", {})["profile"] = name
        self.settings_manager.save(settings)
        self.config.api_profile = name
        self.agent.config = self.config
        return self.status()

    async def create_profile(self, name: str) -> dict[str, Any]:
        if not re.match(r"^[a-zA-Z0-9_-]+$", name):
            raise OperationError(
                "Profile names may contain letters, numbers, hyphens, and underscores"
            )
        if self.agent.profile_exists(name):
            raise OperationError(f"Profile '{name}' already exists")
        if not self.agent.backend.model:
            raise OperationError("No model selected")
        default_data = None
        try:
            default_data = self.agent.profile_manager.load_profile("default")
        except ValueError:
            logger.debug("Failed to load default profile for reference")
        prompt = (
            "Create an AGENTS.md file that will serve as the system prompt for an AI agent.\n\n"
            "The agent has access to these tools:\n"
            "- **read_file**, **write_file**, **edit_file** — file operations\n"
            "- **glob**, **list_directory** — file search\n"
            "- **run_command** — shell commands\n"
            "- **websearch**, **fetch** — web access\n"
            "- **arxiv** — arXiv paper search, metadata, full-text parsing, and PDF download\n"
            "- **think** — internal reasoning scratchpad\n\n"
            f'The profile name is "{name}". '
            "Create a system prompt tailored to an agent specialized for this purpose.\n\n"
            "Use this structure:\n"
            '1. A single opening line: "You are an AI assistant specialized in..."\n'
            "2. A section listing relevant tools\n"
            "3. Behavioral guidelines specific to the role\n"
        )
        if default_data:
            prompt += f"\nHere is the default profile as a reference:\n\n```\n{default_data.system_prompt}\n```\n"
        prompt += "\nOutput only the AGENTS.md content, no extra commentary."
        response = await self.agent.backend.generate(
            model=None, messages=[Message(role="user", content=prompt)]
        )
        if response.finish_reason == "error":
            raise OperationError(f"Failed to generate profile: {response.error}")
        content = response.content.strip()
        if not content:
            raise OperationError("Model returned empty content")
        content = re.sub(r"^```(?:markdown)?\n", "", content)
        content = re.sub(r"\n```$", "", content).strip()
        self.agent.create_profile(name, content)
        return {"name": name, "content": content, "active": False}

    def _match_session_id(self, target: str) -> str:
        from ..sessions import _validate_session_id

        target = target.strip()
        store = self._require_store()
        try:
            exact = _validate_session_id(target)
        except ValueError:
            exact = None
        if (
            exact is not None
            and store.load_session(self.server_name, exact) is not None
        ):
            return exact
        matches = [
            session["id"]
            for session in self._require_store().list_sessions(self.server_name)
            if session["id"].startswith(target)
        ]
        if not matches:
            if exact is not None:
                return exact
            raise OperationNotFound(f"No session matching '{target}'")
        if len(matches) > 1:
            raise OperationError(f"Multiple sessions match '{target}'")
        return matches[0]

    def rename_session(self, session_id: str, name: str) -> dict[str, Any]:
        session_id = self._match_session_id(session_id)
        if not name.strip():
            raise OperationError("Name is required")
        store = self._require_store()
        if not store.rename_session(self.server_name, session_id, name):
            raise OperationNotFound("Session not found")
        return store.load_session(self.server_name, session_id) or {}

    def delete_session(self, session_id: str) -> dict[str, Any]:
        session_id = self._match_session_id(session_id)
        store = self._require_store()
        if not store.delete_session(self.server_name, session_id):
            raise OperationNotFound("Session not found")
        replacement_id = ""
        if session_id == self.current_session_id:
            replacement_id = self.new_session(save_current=False)["session_id"]
        return {"deleted": session_id, "session_id": replacement_id}

    def new_session(self, *, save_current: bool = True) -> dict[str, Any]:
        if save_current:
            self._save_current_session()
        self.current_session_id = create_conversation(
            self._require_store(), self.agent, self.server_name
        )
        self.messages[:] = (
            [Message(role="system", content=self.agent.system_prompt)]
            if self.agent.system_prompt
            else []
        )
        self.total_tokens = 0
        self.tokens_estimated = False
        return self.session_state()

    def session_state(self) -> dict[str, Any]:
        store = self._require_store()
        data = (
            store.load_session(self.server_name, self.current_session_id)
            if self.current_session_id
            else None
        )
        return {
            "session_id": self.current_session_id,
            "session": data,
            "messages": [_message_to_dict(message) for message in self.messages],
            "total_tokens": self.total_tokens,
            "total_tokens_estimated": self.tokens_estimated,
        }

    def resume_last_session(self) -> dict[str, Any]:
        session_id = self._require_store().get_last_session(self.server_name)
        if session_id is None:
            raise OperationNotFound("No saved session to resume")
        return self.switch_session(session_id)

    def switch_session(self, session_id: str) -> dict[str, Any]:
        store = self._require_store()
        session_id = self._match_session_id(session_id)
        if store.load_session(self.server_name, session_id) is None:
            raise OperationNotFound("Session not found")
        self._save_current_session()
        loaded = load_conversation(store, self.agent, session_id, self.server_name)
        self.current_session_id, messages, self.total_tokens, self.tokens_estimated = (
            loaded
        )
        self.messages[:] = messages
        return self.session_state()

    def clear_session(self) -> dict[str, Any]:
        self.messages[:] = (
            [Message(role="system", content=self.agent.system_prompt)]
            if self.agent.system_prompt
            else []
        )
        self.total_tokens = 0
        self.tokens_estimated = False
        if self.current_session_id:
            self.current_session_id = save_conversation(
                self._require_store(),
                self.agent,
                self.server_name,
                self.current_session_id,
                self.messages,
                0,
                False,
                [],
            )
        return self.session_state()

    def purge_sessions(self, server: str | None = None) -> dict[str, Any]:
        store = self._require_store()
        count = (
            store.purge_server_sessions(server)
            if server
            else store.purge_all_sessions()
        )
        state = self.new_session(save_current=False)
        return {"deleted": count, **state}

    def workspace_state(self) -> dict[str, Any]:
        current = getattr(self.agent._session, "workspace", None)
        return {
            "current": str(current) if current else None,
            "sensitive": bool(current and is_sensitive_path(current)),
            "workspaces": [
                str(path) for path in self._require_workspaces().list_workspaces()
            ],
        }

    async def set_workspace(
        self,
        path: str,
        permission: str | None = None,
        confirm: Callable[[str], Awaitable[str]] | None = None,
    ) -> dict[str, Any]:
        if not path.strip():
            raise OperationError("Path is required")
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise OperationError(f"Not a valid directory: {resolved}")
        session = self.agent._session
        sensitive = is_sensitive_path(resolved)
        grant = False
        if sensitive and SCOPE_WORKSPACE_SENSITIVE not in session._session_grants:
            if confirm is not None:
                decision = await confirm(
                    f"Set workspace to potentially sensitive path: {resolved}"
                )
            else:
                decision = permission or "deny"
            if decision not in ("once", "session"):
                raise OperationError(
                    f"Workspace set denied for sensitive path: {resolved}"
                )
            grant = decision == "session"
        session.workspace = resolved
        session._session_grants.clear()
        if grant:
            session._session_grants.add(SCOPE_WORKSPACE_SENSITIVE)
        self._require_workspaces().add_workspace(resolved)
        return self.workspace_state()

    def unset_workspace(self) -> dict[str, Any]:
        self.agent._session.workspace = None
        self.agent._session._session_grants.clear()
        return self.workspace_state()

    def list_mcp(self) -> list[dict[str, Any]]:
        return [
            dataclasses.asdict(config)
            for config in self.agent.mcp_manager.list_servers()
        ]

    def add_mcp(self, config: MCPServerConfig) -> list[dict[str, Any]]:
        self.agent.mcp_manager.add_server(
            name=config.name,
            command=config.command,
            args=config.args,
            env=config.env,
            transport=config.transport,
            url=config.url,
            api_token=config.api_token,
        )
        return self.list_mcp()

    def update_mcp(self, name: str, config: MCPServerConfig) -> list[dict[str, Any]]:
        self.agent.mcp_manager.update_server(
            name=name,
            command=config.command,
            args=config.args,
            env=config.env,
            transport=config.transport,
            url=config.url,
            api_token=config.api_token,
        )
        return self.list_mcp()

    def remove_mcp(self, name: str) -> list[dict[str, Any]]:
        self.agent.mcp_manager.remove_server(name)
        return self.list_mcp()

    def verify_offline(self) -> dict[str, Any]:
        warnings = []
        if not self.config.offline_mode:
            warnings.append("Offline mode is disabled")
        for name, config in self.agent.mcp_manager.servers.items():
            if config.transport == "http":
                warnings.append(
                    f"MCP server '{name}' uses HTTP transport: {config.url}"
                )
        web_tools = ["websearch", "fetch", "search_wikipedia", "search_github", "arxiv"]
        enabled = [
            name
            for name in web_tools
            if name in self.agent.mcp_manager._builtin_tools._tools
        ]
        if enabled and not self.config.offline_mode:
            warnings.append(f"Web tools available: {', '.join(enabled)}")
        return {
            "ok": not warnings,
            "offline": self.config.offline_mode,
            "warnings": warnings,
        }
