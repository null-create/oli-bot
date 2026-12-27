"""Regression tests for AppConfig / SettingsManager precedence."""

import json

from oli_bot.config import AppConfig
from oli_bot.chat import OliBot
from oli_bot.models import HostConfig
from oli_bot.backends.upstream_manager import UpstreamManager
from oli_bot.settings import SettingsManager


def test_appconfig_reads_env_var(monkeypatch):
    monkeypatch.setenv("OLI_MAX_TOKENS", "1234")
    monkeypatch.setenv("OLI_TEMPERATURE", "0.42")
    c = AppConfig()
    assert c.max_tokens == 1234
    assert c.temperature == 0.42


def test_appconfig_truncation_env_aliases(monkeypatch):
    # Documented public env vars — must keep working after the migration
    monkeypatch.setenv("OLI_TRUNCATION_SMALL", "999")
    monkeypatch.setenv("OLI_TRUNCATION_LARGE", "111222")
    c = AppConfig()
    assert c.truncation_max_chars_small == 999
    assert c.truncation_max_chars_large == 111222


def test_appconfig_reads_agents_yaml_env(monkeypatch):
    monkeypatch.setenv("OLI_AGENTS_YAML", "/custom/agents.yaml")
    c = AppConfig()
    assert c.agents_yaml == "/custom/agents.yaml"


def test_appconfig_reads_agents_yaml_from_dotenv(tmp_path):
    (tmp_path / ".env").write_text('OLI_AGENTS_YAML="/from/dotenv/agents.yaml"\n')
    c = AppConfig(_env_file=tmp_path / ".env")
    assert c.agents_yaml == "/from/dotenv/agents.yaml"


def test_appconfig_falls_back_to_defaults():
    # _env_file=None bypasses .env loading so we assert pristine defaults
    # even when the repo has a populated .env for local development.
    c = AppConfig(_env_file=None)
    assert c.backend == "ollama"
    assert c.max_tool_iterations == 25
    assert c.offline_mode is True
    assert c.use_oauth is False


def test_use_oauth_env_coercion(tmp_path, monkeypatch):
    monkeypatch.setenv("OLI_USE_OAUTH", "true")
    mgr = SettingsManager(config_dir=tmp_path)
    cfg = mgr.to_appconfig(mgr.load())
    assert cfg.use_oauth is True


def test_use_oauth_settings_round_trip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    cfg = AppConfig(_env_file=None, use_oauth=True)
    settings = mgr.from_appconfig(cfg)
    assert settings["model_params"]["use_oauth"] is True
    assert mgr.to_appconfig(settings).use_oauth is True


def test_settings_load_does_not_mutate_shared_defaults(tmp_path):
    from oli_bot.settings import DEFAULT_SETTINGS

    manager = SettingsManager(config_dir=tmp_path)
    loaded = manager.load()
    loaded["api_server"]["host"] = "0.0.0.0"
    loaded["openai"]["optional_headers"]["X-Test"] = "changed"

    assert DEFAULT_SETTINGS["api_server"]["host"] == "127.0.0.1"
    assert "X-Test" not in DEFAULT_SETTINGS["openai"]["optional_headers"]


def test_settings_manager_defaults_have_25_iterations(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    defaults = mgr.get_defaults()
    assert defaults["model_params"]["max_tool_iterations"] == 25


def test_settings_manager_file_overrides_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OLI_MAX_TOKENS", "9999")
    (tmp_path / "settings.json").write_text('{"model_params": {"max_tokens": 2048}}')
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.load()
    cfg = mgr.to_appconfig(settings)
    # File > env, so max_tokens should be 2048 (from JSON), not 9999 (env)
    assert cfg.max_tokens == 2048


def test_settings_manager_env_overrides_defaults_when_no_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OLI_MAX_TOKENS", "1500")
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.load()
    cfg = mgr.to_appconfig(settings)
    assert cfg.max_tokens == 1500


def test_settings_manager_creates_file_when_missing(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    assert not mgr.settings_path.exists()
    mgr.load()
    assert mgr.settings_path.exists()


def test_settings_manager_created_file_reflects_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OLI_MAX_TOKENS", "1500")
    mgr = SettingsManager(config_dir=tmp_path)
    mgr.load()
    assert (
        json.loads(mgr.settings_path.read_text(encoding="utf-8"))["model_params"][
            "max_tokens"
        ]
        == 1500
    )


def test_voice_settings_round_trip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    cfg = AppConfig(
        _env_file=None,
        voice_whisper_model="small",
        voice_piper_model="/models/custom.onnx",
        voice_vad_aggressiveness=3,
        voice_silence_timeout_ms=1200,
        voice_max_record_seconds=30,
    )
    settings = mgr.from_appconfig(cfg)
    assert settings["voice"]["whisper_model"] == "small"
    assert settings["voice"]["vad_aggressiveness"] == 3
    back = mgr.to_appconfig(settings)
    assert back.voice_whisper_model == "small"
    assert back.voice_piper_model == "/models/custom.onnx"
    assert back.voice_vad_aggressiveness == 3
    assert back.voice_silence_timeout_ms == 1200
    assert back.voice_max_record_seconds == 30


def test_voice_env_coercion(tmp_path, monkeypatch):
    monkeypatch.setenv("OLI_VOICE_MAX_RECORD_SECONDS", "30")
    monkeypatch.setenv("OLI_VOICE_VAD_AGGRESSIVENESS", "1")
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.load()
    cfg = mgr.to_appconfig(settings)
    assert cfg.voice_max_record_seconds == 30
    assert cfg.voice_vad_aggressiveness == 1


def test_egress_settings_round_trip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    cfg = AppConfig(
        _env_file=None,
        egress_trusted_hosts="gpu-box,http://10.0.0.5:11434",
        egress_redactors="secrets,pii,entropy",
        egress_max_chars=1234,
        egress_scan_max_chars=5678,
        egress_audit_enabled=False,
    )
    settings = mgr.from_appconfig(cfg)
    assert settings["egress"] == {
        "trusted_hosts": "gpu-box,http://10.0.0.5:11434",
        "redactors": "secrets,pii,entropy",
        "max_chars": 1234,
        "scan_max_chars": 5678,
        "audit_enabled": False,
    }
    back = mgr.to_appconfig(settings)
    assert back.egress_trusted_hosts == cfg.egress_trusted_hosts
    assert back.egress_redactors == cfg.egress_redactors
    assert back.egress_max_chars == 1234
    assert back.egress_scan_max_chars == 5678
    assert back.egress_audit_enabled is False


def test_egress_env_coercion(tmp_path, monkeypatch):
    monkeypatch.setenv("OLI_EGRESS_TRUSTED_HOSTS", "gpu-box")
    monkeypatch.setenv("OLI_EGRESS_REDACTORS", "secrets,paths")
    monkeypatch.setenv("OLI_EGRESS_MAX_CHARS", "999")
    monkeypatch.setenv("OLI_EGRESS_SCAN_MAX_CHARS", "888")
    monkeypatch.setenv("OLI_EGRESS_AUDIT_ENABLED", "false")
    mgr = SettingsManager(config_dir=tmp_path)
    cfg = mgr.to_appconfig(mgr.load())
    assert cfg.egress_trusted_hosts == "gpu-box"
    assert cfg.egress_redactors == "secrets,paths"
    assert cfg.egress_max_chars == 999
    assert cfg.egress_scan_max_chars == 888
    assert cfg.egress_audit_enabled is False


def test_egress_defaults(monkeypatch):
    for name in (
        "OLI_EGRESS_TRUSTED_HOSTS",
        "OLI_EGRESS_REDACTORS",
        "OLI_EGRESS_MAX_CHARS",
        "OLI_EGRESS_SCAN_MAX_CHARS",
        "OLI_EGRESS_AUDIT_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = AppConfig(_env_file=None)
    assert cfg.egress_trusted_hosts == ""
    assert cfg.egress_redactors == "secrets,pii,paths"
    assert cfg.egress_max_chars == 4000
    assert cfg.egress_scan_max_chars == 2_000_000
    assert cfg.egress_audit_enabled is True


def test_settings_manager_created_file_uses_source_defaults(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    source = AppConfig(
        _env_file=None,
        backend="openai",
        openai_model="gpt-test",
        max_tokens=777,
    )
    mgr._ensure_settings_file(source=source)
    saved = json.loads(mgr.settings_path.read_text(encoding="utf-8"))
    assert saved["backend"] == "openai"
    assert saved["openai"]["large_model"] == "gpt-test"
    assert saved["model_params"]["max_tokens"] == 777
    assert saved["openai"]["base_url"] == "https://api.openai.com/v1"


def test_settings_manager_does_not_overwrite_existing_file(tmp_path):
    (tmp_path / "settings.json").write_text('{"backend": "ollama"}')
    mgr = SettingsManager(config_dir=tmp_path)
    mgr.load()
    saved = json.loads(mgr.settings_path.read_text(encoding="utf-8"))
    assert saved == {"backend": "ollama"}


def test_transformers_small_model_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["transformers"]["model"] = "zai-org/GLM-4.6V-Flash"
    settings["transformers"]["small_model"] = "acme/tiny"
    settings["transformers"]["is_multi_model"] = True
    cfg = mgr.to_appconfig(settings)
    assert cfg.transformers_model == "zai-org/GLM-4.6V-Flash"
    assert cfg.transformers_small_model == "acme/tiny"
    assert cfg.transformers_is_multi_model is True
    back = mgr.from_appconfig(cfg)
    assert back["transformers"]["model"] == "zai-org/GLM-4.6V-Flash"
    assert back["transformers"]["small_model"] == "acme/tiny"
    assert back["transformers"]["is_multi_model"] is True


def test_max_write_chars_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["model_params"]["max_write_chars"] = 12345
    cfg = mgr.to_appconfig(settings)
    assert cfg.max_write_chars == 12345
    back = mgr.from_appconfig(cfg)
    assert back["model_params"]["max_write_chars"] == 12345


def test_to_appconfig_defaults_match_default_settings(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    defaults = mgr.get_defaults()
    cfg = mgr.to_appconfig(defaults)
    assert cfg.openai_model == defaults["openai"]["large_model"]
    assert cfg.openai_small_model == defaults["openai"]["small_model"]
    assert cfg.huggingface_model == defaults["huggingface"]["large_model"]
    assert cfg.huggingface_small_model == defaults["huggingface"]["small_model"]
    assert cfg.ollama_model == defaults["ollama"]["large_model"]


def test_huggingface_remote_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["huggingface"]["remote"] = True
    cfg = mgr.to_appconfig(settings)
    assert cfg.huggingface_remote is True
    back = mgr.from_appconfig(cfg)
    assert back["huggingface"]["remote"] is True


def test_huggingface_remote_env_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("OLI_HUGGINGFACE_REMOTE", "true")
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.load()
    cfg = mgr.to_appconfig(settings)
    assert cfg.huggingface_remote is True


def test_agent_pool_size_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["model_params"]["use_agent_pool"] = True
    settings["model_params"]["agent_pool_size"] = 12
    cfg = mgr.to_appconfig(settings)
    assert cfg.use_agent_pool is True
    assert cfg.agent_pool_size == 12
    back = mgr.from_appconfig(cfg)
    assert back["model_params"]["use_agent_pool"] is True
    assert back["model_params"]["agent_pool_size"] == 12


def test_agents_yaml_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["model_params"]["agents_yaml"] = "/custom/agents.yaml"
    cfg = mgr.to_appconfig(settings)
    assert cfg.agents_yaml == "/custom/agents.yaml"
    back = mgr.from_appconfig(cfg)
    assert back["model_params"]["agents_yaml"] == "/custom/agents.yaml"


def test_logging_section_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["logging"]["log_level"] = "DEBUG"
    settings["logging"]["log_file"] = "custom/path.ndjson"
    cfg = mgr.to_appconfig(settings)
    assert cfg.log_level == "DEBUG"
    assert cfg.log_file == "custom/path.ndjson"
    back = mgr.from_appconfig(cfg)
    assert back["logging"]["log_level"] == "DEBUG"
    assert back["logging"]["log_file"] == "custom/path.ndjson"


def test_api_server_section_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["api_server"]["host"] = "127.0.0.1"
    settings["api_server"]["port"] = 9001
    settings["api_server"]["profile"] = "analyst"
    settings["api_server"]["mode"] = "ask"
    cfg = mgr.to_appconfig(settings)
    assert cfg.api_host == "127.0.0.1"
    assert cfg.api_port == 9001
    assert cfg.api_profile == "analyst"
    assert cfg.api_mode == "ask"
    back = mgr.from_appconfig(cfg)
    assert back["api_server"]["host"] == "127.0.0.1"
    assert back["api_server"]["port"] == 9001
    assert back["api_server"]["profile"] == "analyst"
    assert back["api_server"]["mode"] == "ask"


def test_paths_section_roundtrip(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["paths"]["profiles_dir"] = "custom_profiles"
    settings["paths"]["logs_dir"] = "custom_logs"
    cfg = mgr.to_appconfig(settings)
    assert cfg.profiles_dir == "custom_profiles"
    assert cfg.logs_dir == "custom_logs"
    back = mgr.from_appconfig(cfg)
    assert back["paths"]["profiles_dir"] == "custom_profiles"
    assert back["paths"]["logs_dir"] == "custom_logs"


def test_env_to_settings_covers_all_appconfig_fields(tmp_path):
    """Drift guard: every AppConfig field must be reachable via DEFAULT_SETTINGS."""
    mgr = SettingsManager(config_dir=tmp_path)
    defaults = mgr.get_defaults()
    cfg = mgr.to_appconfig(defaults)
    # Round-trip through from_appconfig — every field must land somewhere.
    dumped = mgr.from_appconfig(cfg)
    reloaded = mgr.to_appconfig(dumped)
    for field_name in AppConfig.model_fields:
        assert getattr(reloaded, field_name) == getattr(
            cfg, field_name
        ), f"Field {field_name} does not survive from_appconfig/to_appconfig round-trip"


def test_runtime_settings_sync_covers_all_appconfig_fields(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    cfg = AppConfig(
        _env_file=None,
        backend="openai",
        openai_api_key="openai-key",
        openai_base_url="https://openai.example/v1",
        openai_model="openai-large",
        openai_small_model="openai-small",
        openai_vision_style="bedrock",
        openai_optional_headers={"X-Test": "yes"},
        ollama_base_url="http://ollama.example:11434",
        ollama_model="ollama-large",
        ollama_small_model="ollama-small",
        huggingface_base_url="https://hf.example",
        huggingface_api_key="hf-key",
        huggingface_model="hf-large",
        huggingface_small_model="hf-small",
        huggingface_remote=True,
        transformers_model="tr-large",
        transformers_small_model="tr-small",
        transformers_device="cpu",
        transformers_dtype="float32",
        transformers_is_multi_model=True,
        use_agent_pool=True,
        agent_pool_size=11,
        max_tokens=3333,
        temperature=0.33,
        max_retries=9,
        retry_delay=2.5,
        request_timeout=61.0,
        max_messages=44,
        max_tool_iterations=12,
        stream_timeout=123.0,
        model_filters=":cloud",
        profiles_dir="custom-profiles",
        logs_dir="custom-logs",
        truncation_max_chars_small=222,
        truncation_max_chars_large=22222,
        dry_run=True,
        offline_mode=False,
        log_level="DEBUG",
        log_file="logs/custom.ndjson",
        api_host="127.0.0.1",
        api_port=9999,
        api_profile="analyst",
        api_mode="ask",
    )
    server_manager = UpstreamManager(config_path=str(tmp_path / "hosts.json"))
    server_manager.servers.append(
        HostConfig(name="test", url="http://localhost:11434", active=True)
    )

    bot = object.__new__(OliBot)
    bot.settings_manager = mgr
    bot.config = cfg
    bot.settings = mgr.get_defaults()
    bot.settings["workspace"]["max_workspaces"] = 37
    bot.settings["session"]["auto_save"] = False
    bot.settings["session"]["resume_prompt"] = False
    bot.upstream_manager = server_manager

    bot._sync_settings_from_runtime()

    reloaded = mgr.to_appconfig(bot.settings)
    for field_name in AppConfig.model_fields:
        assert getattr(reloaded, field_name) == getattr(
            cfg, field_name
        ), f"Field {field_name} was omitted by OliBot._sync_settings_from_runtime"
    assert bot.settings["workspace"] == {"max_workspaces": 37}
    assert bot.settings["session"] == {
        "auto_save": False,
        "resume_prompt": False,
        "default_profile": "default",
    }
