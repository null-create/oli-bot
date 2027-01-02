from __future__ import annotations

import json

from textual.app import ComposeResult
from textual.containers import Container, Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, RadioButton, RadioSet

# Flat setting key -> widget selector. Kept in lockstep with
# ``oli_bot.settings.SETTINGS_FLAT_MAP`` by a unit test so a new setting
# cannot ship without a control.
CONFIG_FIELDS: dict[str, str] = {
    "backend": "#config-backend",
    "openai_api_key": "#cfg-openai-api-key",
    "openai_base_url": "#cfg-openai-base-url",
    "openai_model": "#cfg-openai-large-model",
    "openai_small_model": "#cfg-openai-small-model",
    "openai_vision_style": "#cfg-openai-vision-style",
    "openai_optional_headers": "#cfg-openai-optional-headers",
    "openai_responses_enabled": "#cfg-openai-responses",
    "ollama_base_url": "#cfg-ollama-base-url",
    "ollama_model": "#cfg-ollama-large-model",
    "ollama_small_model": "#cfg-ollama-small-model",
    "ollama_context_window": "#cfg-ollama-ctx-size",
    "huggingface_base_url": "#cfg-hf-base-url",
    "huggingface_api_key": "#cfg-hf-api-key",
    "huggingface_model": "#cfg-hf-large-model",
    "huggingface_small_model": "#cfg-hf-small-model",
    "huggingface_remote": "#cfg-hf-remote",
    "transformers_model": "#cfg-tr-model",
    "transformers_small_model": "#cfg-tr-small-model",
    "transformers_device": "#cfg-tr-device",
    "transformers_dtype": "#cfg-tr-dtype",
    "transformers_is_multi_model": "#cfg-tr-is-multi-model",
    "voice_whisper_model": "#cfg-voice-whisper-model",
    "voice_piper_model": "#cfg-voice-piper-model",
    "voice_sample_rate": "#cfg-voice-sample-rate",
    "voice_frame_duration_ms": "#cfg-voice-frame-duration-ms",
    "voice_vad_aggressiveness": "#cfg-voice-vad-aggressiveness",
    "voice_silence_timeout_ms": "#cfg-voice-silence-timeout-ms",
    "voice_max_record_seconds": "#cfg-voice-max-record-seconds",
    "max_tokens": "#cfg-max-tokens",
    "temperature": "#cfg-temperature",
    "max_retries": "#cfg-max-retries",
    "retry_delay": "#cfg-retry-delay",
    "request_timeout": "#cfg-request-timeout",
    "max_messages": "#cfg-max-messages",
    "max_tool_iterations": "#cfg-max-tool-iterations",
    "stream_timeout": "#cfg-stream-timeout",
    "first_chunk_timeout": "#cfg-first-chunk-timeout",
    "model_filters": "#cfg-model-filters",
    "truncation_max_chars_small": "#cfg-truncation-small",
    "truncation_max_chars_large": "#cfg-truncation-large",
    "max_write_chars": "#cfg-max-write-chars",
    "dry_run": "#cfg-dry-run",
    "offline_mode": "#cfg-offline-mode",
    "use_oauth": "#cfg-use-oauth",
    "use_agent_pool": "#cfg-use-agent-pool",
    "agent_pool_size": "#cfg-agent-pool-size",
    "agents_yaml": "#cfg-agents-yaml",
    "log_level": "#cfg-log-level",
    "log_file": "#cfg-log-file",
    "profiles_dir": "#cfg-profiles-dir",
    "logs_dir": "#cfg-logs-dir",
    "default_profile": "#cfg-default-profile",
    "session_auto_save": "#cfg-auto-save",
    "session_resume_prompt": "#cfg-resume-prompt",
    "workspace_max_workspaces": "#cfg-max-workspaces",
    "api_host": "#cfg-api-host",
    "api_port": "#cfg-api-port",
    "api_profile": "#cfg-api-profile",
    "api_mode": "#cfg-api-mode",
    "api_allowed_origins": "#cfg-api-allowed-origins",
    "api_permission_mode": "#cfg-api-permission-mode",
    "api_permission_timeout": "#cfg-api-permission-timeout",
    "egress_trusted_hosts": "#cfg-egress-trusted-hosts",
    "egress_redactors": "#cfg-egress-redactors",
    "egress_max_chars": "#cfg-egress-max-chars",
    "egress_scan_max_chars": "#cfg-egress-scan-max-chars",
    "egress_audit_enabled": "#cfg-egress-audit-enabled",
}

# Widget selector -> flat config field name, used to label each text entry
# persistently (placeholders disappear as soon as a value is present).
FIELD_NAMES: dict[str, str] = {
    selector: name for name, selector in CONFIG_FIELDS.items()
}


class ConfigScreen(ModalScreen[dict | None]):
    """Configure model params, backend, models, workspace, and session settings."""

    CSS = """
    #config-container {
        align: center middle;
        width: 72;
        height: auto;
        max-height: 90%;
        border: round $primary;
        background: $surface;
    }

    #config-title {
        padding: 1;
        text-style: bold;
        content-align: center middle;
    }

    #config-scroll {
        height: 1fr;
        padding: 0 1;
        overflow-y: auto;
    }

    .section-title {
        text-style: bold;
        padding: 1 0 0 0;
    }

    .config-input {
        margin: 0 0 1 0;
    }

    .config-label {
        padding: 0 0 0 0;
        margin-bottom: 0;
        height: 1;
    }

    RadioSet {
        border: round #6b7d74;
    }
    RadioSet:focus {
        border: round $primary;
    }

    Input {
        border: round #6b7d74;
    }
    Input:focus {
        border: round $primary;
    }

    Checkbox {
        border: round #6b7d74;
    }

    #config-buttons {
        height: auto;
        align: center middle;
        padding: 1;
    }

    Button {
        margin: 0 1;
        min-width: 12;
    }

    Button#config-cancel {
        background: $surface;
        border: round $border;
    }

    .backend-openai #openai-section { display: block; }
    .backend-openai #ollama-section { display: none; }
    .backend-openai #huggingface-section { display: none; }
    .backend-openai #transformers-section { display: none; }
    .backend-ollama #openai-section { display: none; }
    .backend-ollama #ollama-section { display: block; }
    .backend-ollama #huggingface-section { display: none; }
    .backend-ollama #transformers-section { display: none; }
    .backend-huggingface #openai-section { display: none; }
    .backend-huggingface #ollama-section { display: none; }
    .backend-huggingface #huggingface-section { display: block; }
    .backend-huggingface #transformers-section { display: none; }
    .backend-transformers #openai-section { display: none; }
    .backend-transformers #ollama-section { display: none; }
    .backend-transformers #huggingface-section { display: none; }
    .backend-transformers #transformers-section { display: block; }
    #openai-section { display: none; height: auto; }
    #ollama-section { display: block; height: auto; }
    #huggingface-section { display: none; height: auto; }
    #transformers-section { display: none; height: auto; }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, settings: dict, *, auto_approve_permissions: bool = False):
        super().__init__()
        self._settings = settings
        # TUI-lifetime only (not persisted in settings.json).
        self.auto_approve_permissions = bool(auto_approve_permissions)

    def _labeled_input(self, **kwargs) -> ComposeResult:
        """Yield a text entry preceded by its flat config field name."""
        selector = f"#{kwargs['id']}"
        name = FIELD_NAMES.get(selector, kwargs.get("placeholder", ""))
        yield Label(name, classes="config-label")
        yield Input(**kwargs)

    def compose(self) -> ComposeResult:
        s = self._settings
        op = s.get("openai", {})
        ol = s.get("ollama", {})
        hf = s.get("huggingface", {})
        tr = s.get("transformers", {})
        mp = s.get("model_params", {})
        ws = s.get("workspace", {})
        ss = s.get("session", {})

        with Container(id="config-container") as self._form:
            yield Label("Configuration", id="config-title")
            with VerticalScroll(id="config-scroll"):
                yield Label("Backend", classes="section-title")
                yield RadioSet(
                    RadioButton("ollama", id="be-ollama"),
                    RadioButton("openai", id="be-openai"),
                    RadioButton("huggingface", id="be-huggingface"),
                    RadioButton("transformers", id="be-transformers"),
                    id="config-backend",
                )

                yield Label("", classes="section-title")
                yield Label(
                    "OpenAI", id="openai-section-title", classes="section-title"
                )
                with Container(id="openai-section"):
                    yield from self._labeled_input(
                        placeholder="API Key",
                        id="cfg-openai-api-key",
                        classes="config-input",
                        password=True,
                        value=op.get("api_key", ""),
                    )
                    yield from self._labeled_input(
                        placeholder="Base URL",
                        id="cfg-openai-base-url",
                        classes="config-input",
                        value=op.get("base_url", "https://api.openai.com/v1"),
                    )
                    yield from self._labeled_input(
                        placeholder="Large model",
                        id="cfg-openai-large-model",
                        classes="config-input",
                        value=op.get("large_model", "gpt-5"),
                    )
                    yield from self._labeled_input(
                        placeholder="Small model",
                        id="cfg-openai-small-model",
                        classes="config-input",
                        value=op.get("small_model", "gpt-5-mini"),
                    )
                    yield Label("Vision style", classes="config-label")
                    yield RadioSet(
                        RadioButton("openai", id="vs-openai"),
                        RadioButton("bedrock", id="vs-bedrock"),
                        id="cfg-openai-vision-style",
                    )
                    yield from self._labeled_input(
                        placeholder='Optional headers (JSON, e.g. {"X-Token": "..."})',
                        id="cfg-openai-optional-headers",
                        classes="config-input",
                        value=json.dumps(op.get("optional_headers", {})),
                    )
                    yield Checkbox(
                        "Use the OpenAI Responses API (/v1/responses)",
                        id="cfg-openai-responses",
                        value=bool(op.get("responses_enabled", False)),
                    )

                yield Label(
                    "Ollama", id="ollama-section-title", classes="section-title"
                )
                with Container(id="ollama-section"):
                    yield from self._labeled_input(
                        placeholder="Base URL",
                        id="cfg-ollama-base-url",
                        classes="config-input",
                        value=ol.get("base_url", "http://localhost:11434"),
                    )
                    yield from self._labeled_input(
                        placeholder="Large model",
                        id="cfg-ollama-large-model",
                        classes="config-input",
                        value=ol.get("large_model", ""),
                    )
                    yield from self._labeled_input(
                        placeholder="Small model",
                        id="cfg-ollama-small-model",
                        classes="config-input",
                        value=ol.get("small_model", ""),
                    )
                    yield from self._labeled_input(
                        placeholder="Context size (tokens)",
                        id="cfg-ollama-ctx-size",
                        classes="config-input",
                        value=str(ol.get("context_window", 8192)),
                    )

                yield Label(
                    "HuggingFace",
                    id="huggingface-section-title",
                    classes="section-title",
                )
                with Container(id="huggingface-section"):
                    yield Checkbox(
                        "Remote inference (HuggingFace Inference API)",
                        id="cfg-hf-remote",
                        value=bool(hf.get("remote", False)),
                    )
                    yield from self._labeled_input(
                        placeholder="Base URL",
                        id="cfg-hf-base-url",
                        classes="config-input",
                        value=hf.get(
                            "base_url", "https://api-inference.huggingface.co"
                        ),
                    )
                    yield from self._labeled_input(
                        placeholder="API Key",
                        id="cfg-hf-api-key",
                        classes="config-input",
                        password=True,
                        value=hf.get("api_key", ""),
                    )
                    yield from self._labeled_input(
                        placeholder="Large model",
                        id="cfg-hf-large-model",
                        classes="config-input",
                        value=hf.get("large_model", ""),
                    )
                    yield from self._labeled_input(
                        placeholder="Small model",
                        id="cfg-hf-small-model",
                        classes="config-input",
                        value=hf.get("small_model", ""),
                    )

                yield Label(
                    "Transformers",
                    id="transformers-section-title",
                    classes="section-title",
                )
                with Container(id="transformers-section"):
                    yield from self._labeled_input(
                        placeholder="Model name or path",
                        id="cfg-tr-model",
                        classes="config-input",
                        value=tr.get("model", ""),
                    )
                    yield from self._labeled_input(
                        placeholder="Small model",
                        id="cfg-tr-small-model",
                        classes="config-input",
                        value=tr.get("small_model", ""),
                    )
                    yield from self._labeled_input(
                        placeholder="Device (auto, cuda, cpu)",
                        id="cfg-tr-device",
                        classes="config-input",
                        value=tr.get("device", "auto"),
                    )
                    yield from self._labeled_input(
                        placeholder="Dtype (auto, float16, bfloat16, float32)",
                        id="cfg-tr-dtype",
                        classes="config-input",
                        value=tr.get("dtype", "auto"),
                    )
                    yield Checkbox(
                        "Multi-model (route between large/small at runtime)",
                        id="cfg-tr-is-multi-model",
                        value=bool(tr.get("is_multi_model", False)),
                    )

                yield Label("Model Parameters", classes="section-title")
                yield from self._labeled_input(
                    placeholder="Max tokens",
                    id="cfg-max-tokens",
                    classes="config-input",
                    value=str(mp.get("max_tokens", 2048)),
                )
                yield from self._labeled_input(
                    placeholder="Temperature",
                    id="cfg-temperature",
                    classes="config-input",
                    value=str(mp.get("temperature", 0.7)),
                )
                yield from self._labeled_input(
                    placeholder="Max retries",
                    id="cfg-max-retries",
                    classes="config-input",
                    value=str(mp.get("max_retries", 3)),
                )
                yield from self._labeled_input(
                    placeholder="Retry delay (seconds)",
                    id="cfg-retry-delay",
                    classes="config-input",
                    value=str(mp.get("retry_delay", 1.0)),
                )
                yield from self._labeled_input(
                    placeholder="Request timeout (seconds)",
                    id="cfg-request-timeout",
                    classes="config-input",
                    value=str(mp.get("request_timeout", 30.0)),
                )
                yield from self._labeled_input(
                    placeholder="Max messages",
                    id="cfg-max-messages",
                    classes="config-input",
                    value=str(mp.get("max_messages", 100)),
                )
                yield from self._labeled_input(
                    placeholder="Max tool iterations",
                    id="cfg-max-tool-iterations",
                    classes="config-input",
                    value=str(mp.get("max_tool_iterations", 25)),
                )
                yield from self._labeled_input(
                    placeholder="Stream timeout (seconds)",
                    id="cfg-stream-timeout",
                    classes="config-input",
                    value=str(mp.get("stream_timeout", 300.0)),
                )
                yield from self._labeled_input(
                    placeholder="First chunk timeout (seconds)",
                    id="cfg-first-chunk-timeout",
                    classes="config-input",
                    value=str(mp.get("first_chunk_timeout", 600.0)),
                )
                yield from self._labeled_input(
                    placeholder="Model filters (comma-sep, e.g. :cloud,-cloud)",
                    id="cfg-model-filters",
                    classes="config-input",
                    value=mp.get("model_filters", ""),
                )

                yield Label("Tool Result Truncation", classes="section-title")
                yield from self._labeled_input(
                    placeholder="Small model max chars",
                    id="cfg-truncation-small",
                    classes="config-input",
                    value=str(mp.get("truncation_max_chars_small", 4000)),
                )
                yield from self._labeled_input(
                    placeholder="Large model max chars",
                    id="cfg-truncation-large",
                    classes="config-input",
                    value=str(mp.get("truncation_max_chars_large", 100000)),
                )
                yield from self._labeled_input(
                    placeholder="Max write_file chars",
                    id="cfg-max-write-chars",
                    classes="config-input",
                    value=str(mp.get("max_write_chars", 100000)),
                )

                yield Label("Offline Mode", classes="section-title")
                yield Checkbox(
                    "Block network tools (web search, fetch, etc.)",
                    id="cfg-offline-mode",
                    value=bool(mp.get("offline_mode", True)),
                )

                yield Label("Dry Run", classes="section-title")
                yield Checkbox(
                    "Preview destructive actions without executing",
                    id="cfg-dry-run",
                    value=bool(mp.get("dry_run", False)),
                )

                yield Label("OAuth", classes="section-title")
                yield Checkbox(
                    "Use OAuth 2.1 for HTTP MCP servers without an API token",
                    id="cfg-use-oauth",
                    value=bool(mp.get("use_oauth", False)),
                )

                yield Label("Agent Pool", classes="section-title")
                yield Checkbox(
                    "Enable agent pool (root can dispatch to agents.yaml sub-agents)",
                    id="cfg-use-agent-pool",
                    value=bool(mp.get("use_agent_pool", False)),
                )
                yield Checkbox(
                    "AUTO-approve tool permissions in AGENTS mode (this TUI session only)",
                    id="cfg-auto-approve-permissions",
                    value=bool(self.auto_approve_permissions),
                )
                yield from self._labeled_input(
                    placeholder="Agent pool size",
                    id="cfg-agent-pool-size",
                    classes="config-input",
                    value=str(mp.get("agent_pool_size", 5)),
                )
                yield from self._labeled_input(
                    placeholder="agents.yaml path (blank = auto-locate)",
                    id="cfg-agents-yaml",
                    classes="config-input",
                    value=str(mp.get("agents_yaml", "")),
                )

                vo = s.get("voice", {})
                yield Label("Voice", classes="section-title")
                yield from self._labeled_input(
                    placeholder="Whisper model",
                    id="cfg-voice-whisper-model",
                    classes="config-input",
                    value=vo.get("whisper_model", "base"),
                )
                yield from self._labeled_input(
                    placeholder="Piper model path (.onnx)",
                    id="cfg-voice-piper-model",
                    classes="config-input",
                    value=vo.get("piper_model", "en_US-lessac-medium.onnx"),
                )
                yield from self._labeled_input(
                    placeholder="Sample rate (Hz)",
                    id="cfg-voice-sample-rate",
                    classes="config-input",
                    value=str(vo.get("sample_rate", 16000)),
                )
                yield from self._labeled_input(
                    placeholder="Frame duration ms, 10|20|30",
                    id="cfg-voice-frame-duration-ms",
                    classes="config-input",
                    value=str(vo.get("frame_duration_ms", 30)),
                )
                yield from self._labeled_input(
                    placeholder="VAD aggressiveness 0-3",
                    id="cfg-voice-vad-aggressiveness",
                    classes="config-input",
                    value=str(vo.get("vad_aggressiveness", 2)),
                )
                yield from self._labeled_input(
                    placeholder="Silence timeout ms",
                    id="cfg-voice-silence-timeout-ms",
                    classes="config-input",
                    value=str(vo.get("silence_timeout_ms", 800)),
                )
                yield from self._labeled_input(
                    placeholder="Max record seconds",
                    id="cfg-voice-max-record-seconds",
                    classes="config-input",
                    value=str(vo.get("max_record_seconds", 15)),
                )

                lg = s.get("logging", {})
                yield Label("Logging", classes="section-title")
                yield Label("Log level", classes="config-label")
                yield RadioSet(
                    RadioButton("DEBUG", id="ll-debug"),
                    RadioButton("INFO", id="ll-info"),
                    RadioButton("WARNING", id="ll-warning"),
                    RadioButton("ERROR", id="ll-error"),
                    id="cfg-log-level",
                )
                yield from self._labeled_input(
                    placeholder="Log file",
                    id="cfg-log-file",
                    classes="config-input",
                    value=lg.get("log_file", "logs/backend.ndjson"),
                )

                api = s.get("api_server", {})
                yield Label("API Server", classes="section-title")
                yield from self._labeled_input(
                    placeholder="Host",
                    id="cfg-api-host",
                    classes="config-input",
                    value=api.get("host", "127.0.0.1"),
                )
                yield from self._labeled_input(
                    placeholder="Port",
                    id="cfg-api-port",
                    classes="config-input",
                    value=str(api.get("port", 9734)),
                )
                yield from self._labeled_input(
                    placeholder="Profile",
                    id="cfg-api-profile",
                    classes="config-input",
                    value=api.get("profile", "default"),
                )
                yield from self._labeled_input(
                    placeholder="Mode",
                    id="cfg-api-mode",
                    classes="config-input",
                    value=api.get("mode", "agent"),
                )
                yield from self._labeled_input(
                    placeholder="Allowed browser origins (comma-separated, blank = loopback only)",
                    id="cfg-api-allowed-origins",
                    classes="config-input",
                    value=api.get("allowed_origins", ""),
                )
                yield from self._labeled_input(
                    placeholder="Permission prompt mode (prompt or auto)",
                    id="cfg-api-permission-mode",
                    classes="config-input",
                    value=api.get("permission_mode", "prompt"),
                )
                yield from self._labeled_input(
                    placeholder="Permission timeout seconds (0 = wait indefinitely)",
                    id="cfg-api-permission-timeout",
                    classes="config-input",
                    value=str(api.get("permission_timeout", 120.0)),
                )

                eg = s.get("egress", {})
                yield Label("Egress / Sub-Agent Routing", classes="section-title")
                yield from self._labeled_input(
                    placeholder="Trusted local hosts (default localhost,127.0.0.1,::1)",
                    id="cfg-egress-trusted-hosts",
                    classes="config-input",
                    value=eg.get("trusted_hosts", ""),
                )
                yield from self._labeled_input(
                    placeholder="Redactors (comma-separated)",
                    id="cfg-egress-redactors",
                    classes="config-input",
                    value=eg.get("redactors", "secrets,pii,paths"),
                )
                yield from self._labeled_input(
                    placeholder="Max return chars",
                    id="cfg-egress-max-chars",
                    classes="config-input",
                    value=str(eg.get("max_chars", 4000)),
                )
                yield from self._labeled_input(
                    placeholder="Scan max chars",
                    id="cfg-egress-scan-max-chars",
                    classes="config-input",
                    value=str(eg.get("scan_max_chars", 2000000)),
                )
                yield Checkbox(
                    "Enable egress audit logging (metadata only)",
                    id="cfg-egress-audit-enabled",
                    value=bool(eg.get("audit_enabled", True)),
                )

                paths = s.get("paths", {})
                yield Label("Paths", classes="section-title")
                yield from self._labeled_input(
                    placeholder="Profiles dir",
                    id="cfg-profiles-dir",
                    classes="config-input",
                    value=paths.get("profiles_dir", "profiles"),
                )
                yield from self._labeled_input(
                    placeholder="Logs dir",
                    id="cfg-logs-dir",
                    classes="config-input",
                    value=paths.get("logs_dir", "logs"),
                )

                yield Label("Session & Workspace", classes="section-title")
                yield Checkbox(
                    "Auto-save session after every response",
                    id="cfg-auto-save",
                    value=bool(ss.get("auto_save", True)),
                )
                yield Checkbox(
                    "Prompt to resume last session on startup",
                    id="cfg-resume-prompt",
                    value=bool(ss.get("resume_prompt", True)),
                )
                yield from self._labeled_input(
                    placeholder="Default profile on startup",
                    id="cfg-default-profile",
                    classes="config-input",
                    value=ss.get("default_profile", "default"),
                )
                yield from self._labeled_input(
                    placeholder="Max workspaces",
                    id="cfg-max-workspaces",
                    classes="config-input",
                    value=str(ws.get("max_workspaces", 20)),
                )

            with Horizontal(id="config-buttons"):
                yield Button("Save", variant="primary", id="config-save")
                yield Button("Cancel", id="config-cancel")

    def on_mount(self) -> None:
        rs = self.query_one("#config-backend", RadioSet)
        backend = self._settings.get("backend", "ollama")
        backend_indices = {
            "ollama": 0,
            "openai": 1,
            "huggingface": 2,
            "transformers": 3,
        }
        self._press_radio(rs, backend_indices.get(backend, 0))
        self._update_sections(backend)

        vs = self.query_one("#cfg-openai-vision-style", RadioSet)
        vision_style = self._settings.get("openai", {}).get("vision_style", "openai")
        self._press_radio(vs, 1 if vision_style == "bedrock" else 0)

        ll = self.query_one("#cfg-log-level", RadioSet)
        log_level = self._settings.get("logging", {}).get("log_level", "INFO").upper()
        self._press_radio(
            ll, {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3}.get(log_level, 1)
        )

    @staticmethod
    def _press_radio(rs: RadioSet, index: int) -> None:
        buttons = list(rs.query(RadioButton))
        if 0 <= index < len(buttons):
            buttons[index].value = True
            rs.index = index

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        if event.radio_set.id != "config-backend":
            return
        backend = event.pressed.label if event.pressed else "ollama"
        self._update_sections(backend)

    def _update_sections(self, backend: str) -> None:
        self._form.classes = f"backend-{backend}"

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "config-cancel":
            self.dismiss(None)
        elif event.button.id == "config-save":
            self._save()

    def _save(self) -> None:
        rs = self.query_one("#config-backend", RadioSet)
        backend = self._radio_label(rs, "ollama")

        vs = self.query_one("#cfg-openai-vision-style", RadioSet)
        vision_style = self._radio_label(vs, "openai")

        ll = self.query_one("#cfg-log-level", RadioSet)
        log_level = self._radio_label(ll, "INFO")
        # TUI-only toggle: not written to settings.json.
        self.auto_approve_permissions = self._bool("#cfg-auto-approve-permissions")

        settings = {
            "backend": backend,
            "openai": {
                "api_key": self._val("#cfg-openai-api-key"),
                "base_url": self._val("#cfg-openai-base-url"),
                "large_model": self._val("#cfg-openai-large-model"),
                "small_model": self._val("#cfg-openai-small-model"),
                "vision_style": vision_style,
                "optional_headers": self._json("#cfg-openai-optional-headers"),
                "responses_enabled": self._bool("#cfg-openai-responses"),
            },
            "ollama": {
                "base_url": self._val("#cfg-ollama-base-url"),
                "large_model": self._val("#cfg-ollama-large-model"),
                "small_model": self._val("#cfg-ollama-small-model"),
                "context_window": self._int("#cfg-ollama-ctx-size", 8192),
            },
            "huggingface": {
                "base_url": self._val("#cfg-hf-base-url"),
                "api_key": self._val("#cfg-hf-api-key"),
                "large_model": self._val("#cfg-hf-large-model"),
                "small_model": self._val("#cfg-hf-small-model"),
                "remote": self._bool("#cfg-hf-remote"),
            },
            "transformers": {
                "model": self._val("#cfg-tr-model"),
                "small_model": self._val("#cfg-tr-small-model"),
                "device": self._val("#cfg-tr-device"),
                "dtype": self._val("#cfg-tr-dtype"),
                "is_multi_model": self._bool("#cfg-tr-is-multi-model"),
            },
            "model_params": {
                "max_tokens": self._int("#cfg-max-tokens", 2048),
                "temperature": self._float("#cfg-temperature", 0.7),
                "max_retries": self._int("#cfg-max-retries", 3),
                "retry_delay": self._float("#cfg-retry-delay", 1.0),
                "request_timeout": self._float("#cfg-request-timeout", 30.0),
                "max_messages": self._int("#cfg-max-messages", 100),
                "max_tool_iterations": self._int("#cfg-max-tool-iterations", 25),
                "stream_timeout": self._float("#cfg-stream-timeout", 300.0),
                "first_chunk_timeout": self._float("#cfg-first-chunk-timeout", 600.0),
                "model_filters": self._val("#cfg-model-filters"),
                "truncation_max_chars_small": self._int("#cfg-truncation-small", 4000),
                "truncation_max_chars_large": self._int(
                    "#cfg-truncation-large", 100000
                ),
                "max_write_chars": self._int("#cfg-max-write-chars", 100000),
                "offline_mode": self._bool("#cfg-offline-mode"),
                "dry_run": self._bool("#cfg-dry-run"),
                "use_oauth": self._bool("#cfg-use-oauth"),
                "use_agent_pool": self._bool("#cfg-use-agent-pool"),
                "agent_pool_size": self._int("#cfg-agent-pool-size", 5),
                "agents_yaml": self._val("#cfg-agents-yaml"),
            },
            "logging": {
                "log_level": log_level,
                "log_file": self._val("#cfg-log-file"),
            },
            "api_server": {
                "host": self._val("#cfg-api-host"),
                "port": self._int("#cfg-api-port", 9734),
                "profile": self._val("#cfg-api-profile"),
                "mode": self._val("#cfg-api-mode"),
                "allowed_origins": self._val("#cfg-api-allowed-origins"),
                "permission_mode": self._val("#cfg-api-permission-mode"),
                "permission_timeout": self._float("#cfg-api-permission-timeout", 120.0),
            },
            "paths": {
                "profiles_dir": self._val("#cfg-profiles-dir"),
                "logs_dir": self._val("#cfg-logs-dir"),
            },
            "egress": {
                "trusted_hosts": self._val("#cfg-egress-trusted-hosts"),
                "redactors": self._val("#cfg-egress-redactors"),
                "max_chars": self._int("#cfg-egress-max-chars", 4000),
                "scan_max_chars": self._int("#cfg-egress-scan-max-chars", 2000000),
                "audit_enabled": self._bool("#cfg-egress-audit-enabled"),
            },
            "voice": {
                "whisper_model": self._val("#cfg-voice-whisper-model"),
                "piper_model": self._val("#cfg-voice-piper-model"),
                "sample_rate": self._int("#cfg-voice-sample-rate", 16000),
                "frame_duration_ms": self._int("#cfg-voice-frame-duration-ms", 30),
                "vad_aggressiveness": self._int("#cfg-voice-vad-aggressiveness", 2),
                "silence_timeout_ms": self._int("#cfg-voice-silence-timeout-ms", 800),
                "max_record_seconds": self._int("#cfg-voice-max-record-seconds", 15),
            },
            "workspace": {
                "max_workspaces": self._int("#cfg-max-workspaces", 20),
            },
            "session": {
                "auto_save": self._bool("#cfg-auto-save"),
                "resume_prompt": self._bool("#cfg-resume-prompt"),
                "default_profile": self._val("#cfg-default-profile"),
            },
        }
        # Preserve settings this form does not know about (e.g. a newer
        # settings.json written by another client) instead of silently
        # dropping them when the user clicks Save.
        for section, values in self._settings.items():
            if isinstance(values, dict):
                target = settings.setdefault(section, {})
                if isinstance(target, dict):
                    for key, value in values.items():
                        target.setdefault(key, value)
            else:
                settings.setdefault(section, values)
        self.dismiss(settings)

    def _val(self, selector: str) -> str:
        return self.query_one(selector, Input).value.strip()

    def _int(self, selector: str, default: int) -> int:
        try:
            return int(self._val(selector) or str(default))
        except ValueError:
            return default

    def _float(self, selector: str, default: float) -> float:
        try:
            return float(self._val(selector) or str(default))
        except ValueError:
            return default

    def _bool(self, selector: str) -> bool:
        return self.query_one(selector, Checkbox).value

    def _json(self, selector: str) -> dict:
        try:
            value = json.loads(self._val(selector) or "{}")
            if isinstance(value, dict):
                return value
            return {}
        except (json.JSONDecodeError, TypeError):
            return {}

    @staticmethod
    def _radio_label(rs: RadioSet, default: str) -> str:
        buttons = list(rs.query(RadioButton))
        idx = rs.pressed_index
        if idx is None or idx < 0 or idx >= len(buttons):
            return default
        return str(buttons[idx].label)

    def action_cancel(self) -> None:
        self.dismiss(None)


__all__ = ["ConfigScreen"]
