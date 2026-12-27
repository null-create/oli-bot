"""Construction and mutable runtime state shared by the TUI and API."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from ..agent import Agent, AgentPool, register_dispatch_tool
from ..backends import ModelBackend, create_model_backend
from ..backends.upstream_manager import UpstreamManager
from ..config import AppConfig
from ..mcp_client import MCPClientManager
from ..sessions import ConversationStore, Session, WorkspaceManager, is_sensitive_path
from ..tools.manager import BuiltinToolManager
from .dispatch import make_dispatch_handler

logger = logging.getLogger(__name__)


def select_model(config: AppConfig, backend: ModelBackend) -> None:
    """Fill in the active model if the factory defaulted to empty."""
    if backend.model and str(backend.model):
        return
    if config.backend == "openai":
        backend.model = config.openai_model
    elif config.backend == "huggingface":
        backend.model = config.huggingface_model
    elif config.backend == "transformers":
        backend.model = config.transformers_model
    else:
        backend.model = config.ollama_model
    backend.model = str(backend.model) or None


class ServiceRuntime:
    """The single agent harness used by one in-process frontend."""

    def __init__(
        self,
        config: AppConfig,
        *,
        mode: str = "agent",
        profile: str = "default",
        base_url: str | None = None,
        model: str | None = None,
        upstream_manager: UpstreamManager | None = None,
        store: ConversationStore | None = None,
        workspace_manager: WorkspaceManager | None = None,
        dry_run: bool = False,
        use_pool: bool = False,
    ) -> None:
        self.config = config
        if dry_run:
            self.config.dry_run = True
        if use_pool:
            self.config.use_agent_pool = True
        self.model_size = "large"
        self.upstream_manager = upstream_manager or UpstreamManager()
        configured_url = base_url or self.config.ollama_base_url
        self.upstream_manager.seed_default(configured_url)
        active = self.upstream_manager.get_active()
        # An explicit URL is a CLI-style override.  With no override, retain
        # the active host from hosts.json; otherwise seed from settings.
        effective_url = (
            configured_url if base_url is not None or active is None else active.url
        )

        cli_model = model
        if (
            cli_model is None
            and active
            and active.default_model
            and self.config.backend == "ollama"
        ):
            cli_model = active.default_model
        if cli_model is not None:
            self.config.openai_model = cli_model
            self.config.ollama_model = cli_model
            self.config.huggingface_model = cli_model
            self.config.transformers_model = cli_model

        self.backend = create_model_backend(
            effective_url, self.config.backend.lower(), cli_model, config=self.config
        )
        if not self.backend.model:
            self.backend.model = self.get_large_model() or None
        select_model(self.config, self.backend)

        cwd = Path.cwd()
        self.cwd_sensitive = is_sensitive_path(cwd)
        self.session = Session(workspace=None if self.cwd_sensitive else cwd)
        self._builtin_tools = BuiltinToolManager(
            session=self.session,
            backend=self.backend,
            config=self.config,
        )
        self._builtin_tools.model_tier = self.model_size
        self.mcp_manager = MCPClientManager(
            config=self.config,
            builtin_tools=self._builtin_tools,
            offline_mode=self.config.offline_mode,
            session=self.session,
        )
        self.agent = Agent(
            role="root",
            backend=self.backend,
            mcp_manager=self.mcp_manager,
            profile_name=profile,
            config=self.config,
        )
        self.agent.set_mode(mode)
        self.agent._session = self.session
        self.permission_lock = asyncio.Lock()
        self.turn_lock = asyncio.Lock()
        self.agent._turn_lock = self.turn_lock
        self.agent_pool: AgentPool | None = None
        self.agent_pool_empty = False
        self.dispatch_on_runs = None
        self.dispatch_on_finish = None
        self.dispatch_confirm: Optional[Callable[[str], Any]] = None
        self.dispatch_session_id: Optional[Callable[[], str]] = None
        if self.config.use_agent_pool:
            try:
                self.agent_pool = AgentPool(self.mcp_manager, config=self.config)
                self.register_dispatch_tool()
                if not self.agent_pool.has_agents():
                    self.agent_pool_empty = True
                    logger.error(
                        "Agent pooling enabled but no sub-agents loaded. Checked "
                        "$OLI_AGENTS_YAML, the package dir, the repo root, and "
                        "~/.config/oli for agents.yaml. The 'dispatch' tool will "
                        "not be available."
                    )
            except Exception as exc:
                logger.error("Failed to build agent pool: %s", exc)
                self.agent_pool = None
                self.agent_pool_empty = True

        self.store = store or ConversationStore()
        self.workspace_manager = workspace_manager or WorkspaceManager()

    @property
    def server_name(self) -> str:
        active = self.upstream_manager.get_active()
        return active.name if active else "default"

    def get_large_model(self) -> str:
        if self.config.backend == "openai":
            return self.config.openai_model
        if self.config.backend == "huggingface":
            return self.config.huggingface_model
        if self.config.backend == "transformers":
            return self.config.transformers_model
        active = self.upstream_manager.get_active()
        if active and active.large_model:
            return active.large_model
        return self.config.ollama_model

    def get_small_model(self) -> str:
        if self.config.backend == "openai":
            return self.config.openai_small_model
        if self.config.backend == "huggingface":
            return self.config.huggingface_small_model
        if self.config.backend == "transformers":
            return (
                self.config.transformers_small_model or self.config.transformers_model
            )
        active = self.upstream_manager.get_active()
        if active and active.small_model:
            return active.small_model
        return self.config.ollama_small_model

    def get_model(self, tier: str | None = None) -> str:
        selected = tier or self.model_size
        return self.get_large_model() if selected == "large" else self.get_small_model()

    def set_model_tier(self, tier: str) -> str:
        if tier not in ("large", "small"):
            raise ValueError(f"Invalid model tier: {tier}")
        self.model_size = tier
        self._builtin_tools.model_tier = tier
        model = self.get_model(tier)
        if model:
            self.backend.model = model
        return model

    def switch_server(self, name: str):
        active = self.upstream_manager.switch_server(name)
        self.backend.set_base_url(active.url)
        model = active.large_model or active.default_model
        if model:
            self.backend.model = model
        return active

    def reconfigure(self, config: AppConfig) -> None:
        """Apply settings and rebuild the backend without duplicating harness state."""
        self.config = config
        self.agent.config = config
        self._builtin_tools._config = config
        self.mcp_manager._offline_mode = config.offline_mode
        self.mcp_manager.use_oauth = config.use_oauth
        if hasattr(self.mcp_manager, "_gate"):
            self.mcp_manager._gate._config = config
        self.rebuild_backend()

    def rebuild_backend(self) -> None:
        active = self.upstream_manager.get_active()
        url = active.url if active else self.config.ollama_base_url
        backend_type = self.config.backend.lower()
        if backend_type == "openai":
            url = self.config.openai_base_url
        elif backend_type == "huggingface":
            url = self.config.huggingface_base_url
        self.backend = create_model_backend(
            url,
            backend_type,
            model=(
                self.config.transformers_model
                if backend_type == "transformers"
                else None
            ),
            config=self.config,
        )
        self.agent.backend = self.backend
        self._builtin_tools._backend = self.backend
        model = self.get_model()
        if model:
            self.backend.model = model

    def register_dispatch_tool(
        self,
        *,
        on_runs=None,
        on_finish=None,
        confirm_callback=None,
        session_id=None,
    ) -> None:
        if self.agent_pool is None:
            return
        register_dispatch_tool(
            self._builtin_tools,
            self.agent_pool,
            make_dispatch_handler(
                self.agent,
                self.agent_pool,
                confirm_callback=confirm_callback or self.dispatch_confirm,
                session_id=session_id or self.dispatch_session_id,
                on_runs=on_runs or self.dispatch_on_runs,
                on_finish=on_finish or self.dispatch_on_finish,
            ),
        )

    async def confirm(self, description: str) -> str:
        return "session"


def create_runtime(config: AppConfig, **kwargs) -> ServiceRuntime:
    return ServiceRuntime(config, **kwargs)


def _build_agent(config: AppConfig, mode: str, profile: str) -> Agent:
    """Compatibility helper returning only the agent from a shared runtime."""
    return create_runtime(
        config, mode=mode, profile=profile, base_url=config.ollama_base_url
    ).agent
