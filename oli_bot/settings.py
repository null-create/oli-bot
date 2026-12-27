"""Settings management — load/save/merge settings.json with env var fallback."""

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .config import AppConfig

logger = logging.getLogger(__name__)

DEFAULT_SETTINGS: Dict[str, Any] = {
    "backend": "ollama",
    "openai": {
        "api_key": "",
        "base_url": "https://api.openai.com/v1",
        "large_model": "gpt-5",
        "small_model": "gpt-5-mini",
        "vision_style": "openai",
        "optional_headers": {},
        "responses_enabled": False,
    },
    "ollama": {
        "base_url": "http://localhost:11434",
        "large_model": "",
        "small_model": "",
        "context_window": 8192,
    },
    "huggingface": {
        "base_url": "https://api-inference.huggingface.co",
        "api_key": "",
        "large_model": "",
        "small_model": "",
        "remote": False,
    },
    "transformers": {
        "model": "",
        "small_model": "",
        "device": "auto",
        "dtype": "auto",
        "is_multi_model": False,
    },
    "model_params": {
        "max_tokens": 2048,
        "temperature": 0.7,
        "max_retries": 3,
        "retry_delay": 1.0,
        "request_timeout": 30.0,
        "max_messages": 100,
        "max_tool_iterations": 25,
        "stream_timeout": 300.0,
        "first_chunk_timeout": 600.0,
        "model_filters": "",
        "truncation_max_chars_small": 4000,
        "truncation_max_chars_large": 100000,
        "max_write_chars": 100000,
        "dry_run": False,
        "offline_mode": True,
        "use_oauth": False,
        "use_agent_pool": False,
        "agent_pool_size": 5,
        "agents_yaml": "",
    },
    "egress": {
        "trusted_hosts": "",
        "redactors": "secrets,pii,paths",
        "max_chars": 4000,
        "scan_max_chars": 2000000,
        "audit_enabled": True,
    },
    "logging": {
        "log_level": "INFO",
        "log_file": "logs/backend.ndjson",
    },
    "api_server": {
        "host": "127.0.0.1",
        "port": 9734,
        "profile": "default",
        "mode": "agent",
        # WebSocket permission policy: "prompt" asks the UI, "auto" keeps the
        # legacy auto-approve behaviour. REST endpoints always auto-approve.
        "permission_mode": "prompt",
        "permission_timeout": 120.0,
        # Extra browser origins allowed to call the API, on top of same-origin
        # loopback requests. Comma-separated, e.g. "https://ui.example.com".
        "allowed_origins": "",
    },
    "paths": {
        "profiles_dir": "profiles",
        "logs_dir": "logs",
    },
    "workspace": {
        "max_workspaces": 20,
    },
    "session": {
        "auto_save": True,
        "resume_prompt": True,
        "default_profile": "default",
    },
    "voice": {
        "whisper_model": "base",
        "piper_model": "en_US-lessac-medium.onnx",
        "sample_rate": 16000,
        "frame_duration_ms": 30,
        "vad_aggressiveness": 2,
        "silence_timeout_ms": 800,
        "max_record_seconds": 15,
    },
}

# Single source of truth for the flat -> nested settings.json mapping shared by
# the browser UI's ``/v1/config`` routes and the TUI ``/config`` screen.
# ``(group, key)`` with an empty group denotes a top-level setting.
SETTINGS_FLAT_MAP: dict[str, tuple[str, str]] = {
    "backend": ("", "backend"),
    "openai_api_key": ("openai", "api_key"),
    "openai_base_url": ("openai", "base_url"),
    "openai_model": ("openai", "large_model"),
    "openai_small_model": ("openai", "small_model"),
    "openai_vision_style": ("openai", "vision_style"),
    "openai_optional_headers": ("openai", "optional_headers"),
    "openai_responses_enabled": ("openai", "responses_enabled"),
    "ollama_base_url": ("ollama", "base_url"),
    "ollama_model": ("ollama", "large_model"),
    "ollama_small_model": ("ollama", "small_model"),
    "ollama_context_window": ("ollama", "context_window"),
    "huggingface_base_url": ("huggingface", "base_url"),
    "huggingface_api_key": ("huggingface", "api_key"),
    "huggingface_model": ("huggingface", "large_model"),
    "huggingface_small_model": ("huggingface", "small_model"),
    "huggingface_remote": ("huggingface", "remote"),
    "transformers_model": ("transformers", "model"),
    "transformers_small_model": ("transformers", "small_model"),
    "transformers_device": ("transformers", "device"),
    "transformers_dtype": ("transformers", "dtype"),
    "transformers_is_multi_model": ("transformers", "is_multi_model"),
    "voice_whisper_model": ("voice", "whisper_model"),
    "voice_piper_model": ("voice", "piper_model"),
    "voice_sample_rate": ("voice", "sample_rate"),
    "voice_frame_duration_ms": ("voice", "frame_duration_ms"),
    "voice_vad_aggressiveness": ("voice", "vad_aggressiveness"),
    "voice_silence_timeout_ms": ("voice", "silence_timeout_ms"),
    "voice_max_record_seconds": ("voice", "max_record_seconds"),
    "max_tokens": ("model_params", "max_tokens"),
    "temperature": ("model_params", "temperature"),
    "max_retries": ("model_params", "max_retries"),
    "retry_delay": ("model_params", "retry_delay"),
    "request_timeout": ("model_params", "request_timeout"),
    "max_messages": ("model_params", "max_messages"),
    "max_tool_iterations": ("model_params", "max_tool_iterations"),
    "stream_timeout": ("model_params", "stream_timeout"),
    "first_chunk_timeout": ("model_params", "first_chunk_timeout"),
    "model_filters": ("model_params", "model_filters"),
    "truncation_max_chars_small": ("model_params", "truncation_max_chars_small"),
    "truncation_max_chars_large": ("model_params", "truncation_max_chars_large"),
    "max_write_chars": ("model_params", "max_write_chars"),
    "dry_run": ("model_params", "dry_run"),
    "offline_mode": ("model_params", "offline_mode"),
    "egress_trusted_hosts": ("egress", "trusted_hosts"),
    "egress_redactors": ("egress", "redactors"),
    "egress_max_chars": ("egress", "max_chars"),
    "egress_scan_max_chars": ("egress", "scan_max_chars"),
    "egress_audit_enabled": ("egress", "audit_enabled"),
    "use_oauth": ("model_params", "use_oauth"),
    "use_agent_pool": ("model_params", "use_agent_pool"),
    "agent_pool_size": ("model_params", "agent_pool_size"),
    "agents_yaml": ("model_params", "agents_yaml"),
    "log_level": ("logging", "log_level"),
    "log_file": ("logging", "log_file"),
    "profiles_dir": ("paths", "profiles_dir"),
    "logs_dir": ("paths", "logs_dir"),
    "default_profile": ("session", "default_profile"),
    "session_auto_save": ("session", "auto_save"),
    "session_resume_prompt": ("session", "resume_prompt"),
    "workspace_max_workspaces": ("workspace", "max_workspaces"),
    "api_host": ("api_server", "host"),
    "api_port": ("api_server", "port"),
    "api_profile": ("api_server", "profile"),
    "api_mode": ("api_server", "mode"),
    "api_allowed_origins": ("api_server", "allowed_origins"),
    "api_permission_mode": ("api_server", "permission_mode"),
    "api_permission_timeout": ("api_server", "permission_timeout"),
}

# Mapping: env var -> dot-separated path into settings dict
ENV_TO_SETTINGS: dict[str, str] = {
    "OLI_BACKEND": "backend",
    "OLI_OPENAI_API_KEY": "openai.api_key",
    "OLI_OPENAI_BASE_URL": "openai.base_url",
    "OLI_OPENAI_MODEL": "openai.large_model",
    "OLI_OPENAI_SMALL_MODEL": "openai.small_model",
    "OLI_OPENAI_VISION_STYLE": "openai.vision_style",
    "OLI_OPENAI_OPTIONAL_HEADERS": "openai.optional_headers",
    "OLI_OPENAI_RESPONSES_ENABLED": "openai.responses_enabled",
    "OLI_OLLAMA_BASE_URL": "ollama.base_url",
    "OLI_OLLAMA_MODEL": "ollama.large_model",
    "OLI_OLLAMA_SMALL_MODEL": "ollama.small_model",
    "OLI_OLLAMA_CONTEXT_WINDOW": "ollama.context_window",
    "OLI_HUGGINGFACE_BASE_URL": "huggingface.base_url",
    "OLI_HUGGINGFACE_API_KEY": "huggingface.api_key",
    "OLI_HUGGINGFACE_MODEL": "huggingface.large_model",
    "OLI_HUGGINGFACE_SMALL_MODEL": "huggingface.small_model",
    "OLI_HUGGINGFACE_REMOTE": "huggingface.remote",
    "OLI_TRANSFORMERS_MODEL": "transformers.model",
    "OLI_TRANSFORMERS_SMALL_MODEL": "transformers.small_model",
    "OLI_TRANSFORMERS_DEVICE": "transformers.device",
    "OLI_TRANSFORMERS_DTYPE": "transformers.dtype",
    "OLI_TRANSFORMERS_IS_MULTI_MODEL": "transformers.is_multi_model",
    "OLI_MAX_TOKENS": "model_params.max_tokens",
    "OLI_TEMPERATURE": "model_params.temperature",
    "OLI_MAX_RETRIES": "model_params.max_retries",
    "OLI_RETRY_DELAY": "model_params.retry_delay",
    "OLI_REQUEST_TIMEOUT": "model_params.request_timeout",
    "OLI_MAX_MESSAGES": "model_params.max_messages",
    "OLI_MAX_TOOL_ITERATIONS": "model_params.max_tool_iterations",
    "OLI_STREAM_TIMEOUT": "model_params.stream_timeout",
    "OLI_FIRST_CHUNK_TIMEOUT": "model_params.first_chunk_timeout",
    "OLI_MODEL_FILTERS": "model_params.model_filters",
    "OLI_TRUNCATION_SMALL": "model_params.truncation_max_chars_small",
    "OLI_TRUNCATION_LARGE": "model_params.truncation_max_chars_large",
    "OLI_MAX_WRITE_CHARS": "model_params.max_write_chars",
    "OLI_DRY_RUN": "model_params.dry_run",
    "OLI_OFFLINE_MODE": "model_params.offline_mode",
    "OLI_EGRESS_TRUSTED_HOSTS": "egress.trusted_hosts",
    "OLI_EGRESS_REDACTORS": "egress.redactors",
    "OLI_EGRESS_MAX_CHARS": "egress.max_chars",
    "OLI_EGRESS_SCAN_MAX_CHARS": "egress.scan_max_chars",
    "OLI_EGRESS_AUDIT_ENABLED": "egress.audit_enabled",
    "OLI_USE_OAUTH": "model_params.use_oauth",
    "OLI_USE_AGENT_POOL": "model_params.use_agent_pool",
    "OLI_AGENT_POOL_SIZE": "model_params.agent_pool_size",
    "OLI_AGENTS_YAML": "model_params.agents_yaml",
    "OLI_LOG_LEVEL": "logging.log_level",
    "OLI_LOG_FILE": "logging.log_file",
    "OLI_API_HOST": "api_server.host",
    "OLI_API_PORT": "api_server.port",
    "OLI_API_PROFILE": "api_server.profile",
    "OLI_API_MODE": "api_server.mode",
    "OLI_API_ALLOWED_ORIGINS": "api_server.allowed_origins",
    "OLI_API_PERMISSION_MODE": "api_server.permission_mode",
    "OLI_API_PERMISSION_TIMEOUT": "api_server.permission_timeout",
    "OLI_DEFAULT_PROFILE": "session.default_profile",
    "OLI_PROFILES_DIR": "paths.profiles_dir",
    "OLI_LOGS_DIR": "paths.logs_dir",
    "OLI_VOICE_WHISPER_MODEL": "voice.whisper_model",
    "OLI_VOICE_PIPER_MODEL": "voice.piper_model",
    "OLI_VOICE_SAMPLE_RATE": "voice.sample_rate",
    "OLI_VOICE_FRAME_DURATION_MS": "voice.frame_duration_ms",
    "OLI_VOICE_VAD_AGGRESSIVENESS": "voice.vad_aggressiveness",
    "OLI_VOICE_SILENCE_TIMEOUT_MS": "voice.silence_timeout_ms",
    "OLI_VOICE_MAX_RECORD_SECONDS": "voice.max_record_seconds",
}

# SDK-standard env names accepted as fallbacks when the OLI_-prefixed
# variant is unset. Applied BEFORE ENV_TO_SETTINGS so the OLI_ prefix
# still wins when both are set.
ENV_FALLBACKS: dict[str, str] = {
    "OPENAI_API_KEY": "openai.api_key",
    "OPENAI_BASE_URL": "openai.base_url",
    "HUGGINGFACE_API_KEY": "huggingface.api_key",
    "HF_TOKEN": "huggingface.api_key",
}


def _deep_set(d: dict, path: str, value: Any) -> None:
    """Set a value in a nested dict using a dot-separated path."""
    parts = path.split(".")
    for part in parts[:-1]:
        d = d.setdefault(part, {})
    d[parts[-1]] = value


def _deep_get(d: dict, path: str) -> Any:
    """Get a value from a nested dict using a dot-separated path."""
    parts = path.split(".")
    for part in parts:
        if isinstance(d, dict):
            d = d.get(part)
        else:
            return None
    return d


def _deep_merge(base: dict, overlay: dict) -> dict:
    """Deep-merge without sharing mutable values between settings objects."""
    import copy

    result = {}
    for key in base:
        if key in overlay:
            if isinstance(base[key], dict) and isinstance(overlay[key], dict):
                result[key] = _deep_merge(base[key], overlay[key])
            else:
                result[key] = copy.deepcopy(overlay[key])
        else:
            result[key] = copy.deepcopy(base[key])
    for key in overlay:
        if key not in result:
            result[key] = copy.deepcopy(overlay[key])
    return result


class SettingsManager:
    """Load, merge, persist application settings."""

    def __init__(self, config_dir: Optional[Path] = None):
        if config_dir is None:
            config_dir = Path.home() / ".config" / "oli"
        self._config_dir = config_dir
        self._config_dir.mkdir(parents=True, exist_ok=True)
        self._settings_path = self._config_dir / "settings.json"

    @property
    def settings_path(self) -> Path:
        return self._settings_path

    def get_defaults(self) -> Dict[str, Any]:
        return _deep_merge({}, DEFAULT_SETTINGS)

    def _load_file(self) -> Dict[str, Any]:
        if not self._settings_path.exists():
            return {}
        try:
            return json.loads(self._settings_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load settings.json: %s", e)
            return {}

    def _ensure_settings_file(self, source: Optional[AppConfig] = None) -> None:
        if self._settings_path.exists():
            return
        self.save(self.from_appconfig(source or AppConfig()))
        logger.info(
            "Created settings.json at %s from env/.env + defaults", self._settings_path
        )

    def _apply_env_overrides(self, settings: dict) -> dict:
        # Fallbacks first so OLI_-prefixed vars still win when both are set.
        for env_var, path in ENV_FALLBACKS.items():
            value = os.environ.get(env_var)
            if value is not None:
                _deep_set(
                    settings, path, _coerce(value, _deep_get(DEFAULT_SETTINGS, path))
                )
        for env_var, path in ENV_TO_SETTINGS.items():
            value = os.environ.get(env_var)
            if value is not None:
                _deep_set(
                    settings, path, _coerce(value, _deep_get(DEFAULT_SETTINGS, path))
                )
        return settings

    def load(self) -> Dict[str, Any]:
        self._ensure_settings_file()
        settings = self.get_defaults()
        settings = self._apply_env_overrides(settings)
        file_settings = self._load_file()
        settings = _deep_merge(settings, file_settings)
        return settings

    def save(self, settings: dict) -> None:
        try:
            self._settings_path.write_text(
                json.dumps(settings, indent=2), encoding="utf-8"
            )
            logger.info("Settings saved to %s", self._settings_path)
        except OSError as e:
            logger.error("Failed to save settings: %s", e)

    def to_appconfig(self, settings: dict) -> AppConfig:
        """Convert nested settings dict to a flat AppConfig.

        The ``settings`` dict passed in is already env-resolved via
        :meth:`load`, so we pass every value as an explicit kwarg to
        preserve the documented precedence: JSON file > env vars >
        declared defaults.

        Secrets (API keys) are a special case: an empty string in
        ``settings.json`` is almost never intentional, so we fall back
        to the SDK-standard env names (``OPENAI_API_KEY``,
        ``HUGGINGFACE_API_KEY`` / ``HF_TOKEN``) when the resolved value
        is empty. This prevents ``/config`` writing a blank JSON entry
        from silently overriding a real ``.env`` secret.
        """
        op = settings.get("openai", {})
        ol = settings.get("ollama", {})
        hf = settings.get("huggingface", {})
        tr = settings.get("transformers", {})
        mp = settings.get("model_params", {})
        lg = settings.get("logging", {})
        api = settings.get("api_server", {})
        paths = settings.get("paths", {})
        voice = settings.get("voice", {})
        ss = settings.get("session", {})
        openai_key = (
            op.get("api_key", "")
            or os.environ.get("OLI_OPENAI_API_KEY", "")
            or os.environ.get("OPENAI_API_KEY", "")
        )
        hf_key = (
            hf.get("api_key", "")
            or os.environ.get("OLI_HUGGINGFACE_API_KEY", "")
            or os.environ.get("HUGGINGFACE_API_KEY", "")
            or os.environ.get("HF_TOKEN", "")
        )
        hf_remote_raw = hf.get("remote")
        if hf_remote_raw is None:
            hf_remote_env = os.environ.get("OLI_HUGGINGFACE_REMOTE")
            hf_remote = (
                hf_remote_env.lower() in ("1", "true", "yes")
                if hf_remote_env is not None
                else False
            )
        else:
            hf_remote = bool(hf_remote_raw)
        eg = settings.get("egress", {})
        return AppConfig(
            _env_file=None,
            backend=settings.get("backend", "ollama"),
            openai_api_key=openai_key,
            openai_base_url=op.get("base_url", "https://api.openai.com/v1"),
            openai_model=op.get("large_model", "gpt-5"),
            openai_small_model=op.get("small_model", "gpt-5-mini"),
            openai_vision_style=op.get("vision_style", "openai"),
            openai_optional_headers=op.get("optional_headers", {}),
            openai_responses_enabled=op.get("responses_enabled", False),
            ollama_base_url=ol.get("base_url", "http://localhost:11434"),
            ollama_model=ol.get("large_model", ""),
            ollama_small_model=ol.get("small_model", ""),
            ollama_ctx_size=ol.get("context_window", 8192),
            huggingface_base_url=hf.get(
                "base_url", "https://api-inference.huggingface.co"
            ),
            huggingface_api_key=hf_key,
            huggingface_model=hf.get("large_model", ""),
            huggingface_small_model=hf.get("small_model", ""),
            huggingface_remote=hf_remote,
            transformers_model=tr.get("model", ""),
            transformers_small_model=tr.get("small_model", ""),
            transformers_device=tr.get("device", "auto"),
            transformers_dtype=tr.get("dtype", "auto"),
            transformers_is_multi_model=tr.get("is_multi_model", False),
            max_tokens=mp.get("max_tokens", 2048),
            temperature=mp.get("temperature", 0.7),
            max_retries=mp.get("max_retries", 3),
            retry_delay=mp.get("retry_delay", 1.0),
            request_timeout=mp.get("request_timeout", 30.0),
            max_messages=mp.get("max_messages", 100),
            max_tool_iterations=mp.get("max_tool_iterations", 25),
            stream_timeout=mp.get("stream_timeout", 300.0),
            first_chunk_timeout=mp.get("first_chunk_timeout", 600.0),
            model_filters=mp.get("model_filters", ""),
            truncation_max_chars_small=mp.get("truncation_max_chars_small", 4000),
            truncation_max_chars_large=mp.get("truncation_max_chars_large", 100000),
            max_write_chars=mp.get("max_write_chars", 100000),
            dry_run=mp.get("dry_run", False),
            offline_mode=mp.get("offline_mode", True),
            egress_trusted_hosts=eg.get("trusted_hosts", ""),
            egress_redactors=eg.get("redactors", "secrets,pii,paths"),
            egress_max_chars=int(eg.get("max_chars", 4000) or 4000),
            egress_scan_max_chars=int(eg.get("scan_max_chars", 2_000_000) or 2_000_000),
            egress_audit_enabled=bool(eg.get("audit_enabled", True)),
            use_oauth=mp.get("use_oauth", False),
            use_agent_pool=mp.get("use_agent_pool", False),
            agent_pool_size=mp.get("agent_pool_size", 5),
            agents_yaml=mp.get("agents_yaml", ""),
            log_level=lg.get("log_level", "INFO"),
            log_file=lg.get("log_file", "logs/backend.ndjson"),
            api_host=api.get("host", "127.0.0.1"),
            api_port=api.get("port", 9734),
            api_profile=api.get("profile", "default"),
            api_mode=api.get("mode", "agent"),
            api_allowed_origins=api.get("allowed_origins", ""),
            api_permission_mode=api.get("permission_mode", "prompt"),
            api_permission_timeout=api.get("permission_timeout", 120.0),
            default_profile=ss.get("default_profile", "default"),
            profiles_dir=paths.get("profiles_dir", "profiles"),
            logs_dir=paths.get("logs_dir", "logs"),
            voice_whisper_model=voice.get("whisper_model", "base"),
            voice_piper_model=voice.get("piper_model", "en_US-lessac-medium.onnx"),
            voice_sample_rate=voice.get("sample_rate", 16000),
            voice_frame_duration_ms=voice.get("frame_duration_ms", 30),
            voice_vad_aggressiveness=voice.get("vad_aggressiveness", 2),
            voice_silence_timeout_ms=voice.get("silence_timeout_ms", 800),
            voice_max_record_seconds=voice.get("max_record_seconds", 15),
        )

    def from_appconfig(self, config: AppConfig) -> dict:
        """Convert AppConfig back to nested settings dict."""
        settings = self.get_defaults()
        settings["backend"] = config.backend
        settings["openai"]["api_key"] = config.openai_api_key
        settings["openai"]["base_url"] = config.openai_base_url
        settings["openai"]["large_model"] = config.openai_model
        settings["openai"]["small_model"] = config.openai_small_model
        settings["openai"]["vision_style"] = config.openai_vision_style
        settings["openai"]["optional_headers"] = config.openai_optional_headers
        settings["openai"]["responses_enabled"] = config.openai_responses_enabled
        settings["ollama"]["base_url"] = config.ollama_base_url
        settings["ollama"]["large_model"] = config.ollama_model
        settings["ollama"]["small_model"] = config.ollama_small_model
        settings["ollama"]["context_window"] = config.ollama_ctx_size
        settings["huggingface"]["base_url"] = config.huggingface_base_url
        settings["huggingface"]["api_key"] = config.huggingface_api_key
        settings["huggingface"]["large_model"] = config.huggingface_model
        settings["huggingface"]["small_model"] = config.huggingface_small_model
        settings["huggingface"]["remote"] = config.huggingface_remote
        settings["transformers"]["model"] = config.transformers_model
        settings["transformers"]["small_model"] = config.transformers_small_model
        settings["transformers"]["device"] = config.transformers_device
        settings["transformers"]["dtype"] = config.transformers_dtype
        settings["transformers"]["is_multi_model"] = config.transformers_is_multi_model
        settings["model_params"]["use_agent_pool"] = config.use_agent_pool
        settings["model_params"]["agent_pool_size"] = config.agent_pool_size
        settings["model_params"]["agents_yaml"] = config.agents_yaml
        settings["model_params"]["max_tokens"] = config.max_tokens
        settings["model_params"]["temperature"] = config.temperature
        settings["model_params"]["max_retries"] = config.max_retries
        settings["model_params"]["retry_delay"] = config.retry_delay
        settings["model_params"]["request_timeout"] = config.request_timeout
        settings["model_params"]["max_messages"] = config.max_messages
        settings["model_params"]["max_tool_iterations"] = config.max_tool_iterations
        settings["model_params"]["stream_timeout"] = config.stream_timeout
        settings["model_params"]["first_chunk_timeout"] = config.first_chunk_timeout
        settings["model_params"]["model_filters"] = config.model_filters
        settings["model_params"][
            "truncation_max_chars_small"
        ] = config.truncation_max_chars_small
        settings["model_params"][
            "truncation_max_chars_large"
        ] = config.truncation_max_chars_large
        settings["model_params"]["max_write_chars"] = config.max_write_chars
        settings["model_params"]["dry_run"] = config.dry_run
        settings["model_params"]["offline_mode"] = config.offline_mode
        settings["model_params"]["use_oauth"] = config.use_oauth
        settings.setdefault("egress", {})
        settings["egress"]["trusted_hosts"] = config.egress_trusted_hosts
        settings["egress"]["redactors"] = config.egress_redactors
        settings["egress"]["max_chars"] = config.egress_max_chars
        settings["egress"]["scan_max_chars"] = config.egress_scan_max_chars
        settings["egress"]["audit_enabled"] = config.egress_audit_enabled
        settings["logging"]["log_level"] = config.log_level
        settings["logging"]["log_file"] = config.log_file
        settings["api_server"]["host"] = config.api_host
        settings["api_server"]["port"] = config.api_port
        settings["api_server"]["profile"] = config.api_profile
        settings["api_server"]["mode"] = config.api_mode
        settings["api_server"]["allowed_origins"] = config.api_allowed_origins
        settings["api_server"]["permission_mode"] = config.api_permission_mode
        settings["api_server"]["permission_timeout"] = config.api_permission_timeout
        settings["session"]["default_profile"] = config.default_profile
        settings["paths"]["profiles_dir"] = config.profiles_dir
        settings["paths"]["logs_dir"] = config.logs_dir
        settings["voice"]["whisper_model"] = config.voice_whisper_model
        settings["voice"]["piper_model"] = config.voice_piper_model
        settings["voice"]["sample_rate"] = config.voice_sample_rate
        settings["voice"]["frame_duration_ms"] = config.voice_frame_duration_ms
        settings["voice"]["vad_aggressiveness"] = config.voice_vad_aggressiveness
        settings["voice"]["silence_timeout_ms"] = config.voice_silence_timeout_ms
        settings["voice"]["max_record_seconds"] = config.voice_max_record_seconds
        return settings


def _coerce(value: str, type_hint: Any) -> Any:
    """Coerce a string env var to match the type of the default value."""
    if isinstance(type_hint, bool):
        return value.lower() in ("1", "true", "yes")
    if isinstance(type_hint, int):
        return int(value)
    if isinstance(type_hint, float):
        return float(value)
    return value
