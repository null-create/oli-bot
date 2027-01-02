"""Tests for ConfigScreen model input rendering and save round-trip."""

from textual.app import App
from textual.widgets import Input, Label

from oli_bot.screens import ConfigScreen
from oli_bot.screens.config_screen import CONFIG_FIELDS, FIELD_NAMES
from oli_bot.settings import SETTINGS_FLAT_MAP


def test_config_fields_cover_every_setting():
    """Every flat setting must have a control in the /config screen."""
    assert set(CONFIG_FIELDS) == set(SETTINGS_FLAT_MAP)


async def test_config_screen_labels_every_text_input_with_its_field_name():
    """Prefilled inputs show their config field name above the text entry."""
    app = _HostApp(_settings())
    async with app.run_test() as pilot:
        screen = app.screen
        inputs = list(screen.query(Input))
        assert inputs
        for widget in inputs:
            selector = f"#{widget.id}"
            assert selector in FIELD_NAMES
            siblings = list(widget.parent.children)
            index = siblings.index(widget)
            assert index > 0
            label = siblings[index - 1]
            assert isinstance(label, Label)
            assert str(label.render()) == FIELD_NAMES[selector]


def _settings() -> dict:
    return {
        "backend": "ollama",
        "openai": {"large_model": "openai-lg", "small_model": "openai-sm"},
        "ollama": {"large_model": "ollama-lg", "small_model": "ollama-sm"},
        "huggingface": {"large_model": "hf-lg", "small_model": "hf-sm"},
        "transformers": {
            "model": "tr-lg",
            "small_model": "tr-sm",
            "device": "auto",
            "dtype": "auto",
        },
        "model_params": {},
        "workspace": {},
        "session": {},
    }


class _HostApp(App):
    def __init__(self, settings: dict):
        super().__init__()
        self._settings = settings
        self.result = None

    def compose(self):
        return []

    def on_mount(self):
        self.push_screen(
            ConfigScreen(self._settings),
            callback=lambda result: setattr(self, "result", result),
        )


async def test_config_screen_populates_backend_model_fields():
    settings = _settings()
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        assert screen.query_one("#cfg-ollama-large-model").value == "ollama-lg"
        assert screen.query_one("#cfg-ollama-small-model").value == "ollama-sm"
        assert screen.query_one("#cfg-openai-large-model").value == "openai-lg"
        assert screen.query_one("#cfg-hf-large-model").value == "hf-lg"
        assert screen.query_one("#cfg-tr-model").value == "tr-lg"
        assert screen.query_one("#cfg-tr-small-model").value == "tr-sm"


async def test_config_screen_save_keeps_transformers_small_model():
    app = _HostApp(_settings())
    async with app.run_test() as pilot:
        screen = app.screen
        screen._save()
        await pilot.pause()
        result = app.result
        assert result["transformers"]["model"] == "tr-lg"
        assert result["transformers"]["small_model"] == "tr-sm"
        assert result["ollama"]["large_model"] == "ollama-lg"
        assert result["ollama"]["small_model"] == "ollama-sm"


async def test_config_screen_voice_section_round_trip():
    settings = _settings()
    settings["voice"] = {
        "whisper_model": "small",
        "piper_model": "/models/custom.onnx",
        "sample_rate": 16000,
        "frame_duration_ms": 20,
        "vad_aggressiveness": 3,
        "silence_timeout_ms": 1200,
        "max_record_seconds": 30,
    }
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        assert screen.query_one("#cfg-voice-whisper-model").value == "small"
        assert screen.query_one("#cfg-voice-piper-model").value == "/models/custom.onnx"
        assert screen.query_one("#cfg-voice-frame-duration-ms").value == "20"
        assert screen.query_one("#cfg-voice-vad-aggressiveness").value == "3"
        assert screen.query_one("#cfg-voice-silence-timeout-ms").value == "1200"
        assert screen.query_one("#cfg-voice-max-record-seconds").value == "30"
        screen._save()
        await pilot.pause()
        voice = app.result["voice"]
        assert voice["whisper_model"] == "small"
        assert voice["piper_model"] == "/models/custom.onnx"
        assert voice["sample_rate"] == 16000
        assert voice["frame_duration_ms"] == 20
        assert voice["vad_aggressiveness"] == 3
        assert voice["silence_timeout_ms"] == 1200
        assert voice["max_record_seconds"] == 30


async def test_config_screen_voice_section_defaults_when_absent():
    app = _HostApp(_settings())  # no "voice" key
    async with app.run_test() as pilot:
        screen = app.screen
        assert screen.query_one("#cfg-voice-whisper-model").value == "base"
        screen._save()
        await pilot.pause()
        voice = app.result["voice"]
        assert voice["whisper_model"] == "base"
        assert voice["piper_model"] == "en_US-lessac-medium.onnx"
        assert voice["sample_rate"] == 16000
        assert voice["vad_aggressiveness"] == 2


async def test_config_screen_renders_new_sections():
    settings = _settings()
    settings["openai"]["vision_style"] = "bedrock"
    settings["huggingface"]["remote"] = True
    settings["transformers"]["is_multi_model"] = True
    settings["model_params"] = {
        "use_agent_pool": True,
        "agent_pool_size": 8,
        "use_oauth": True,
    }
    settings["model_params"]["agents_yaml"] = "/custom/agents.yaml"
    settings["logging"] = {"log_level": "DEBUG", "log_file": "logs/x.ndjson"}
    settings["api_server"] = {
        "host": "127.0.0.1",
        "port": 9001,
        "profile": "analyst",
        "mode": "ask",
    }
    settings["paths"] = {"profiles_dir": "pf", "logs_dir": "lg"}
    settings["session"] = {"auto_save": False, "resume_prompt": False}
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        await pilot.pause()
        assert screen.query_one("#cfg-use-agent-pool").value is True
        assert screen.query_one("#cfg-use-oauth").value is True
        assert screen.query_one("#cfg-agent-pool-size").value == "8"
        assert screen.query_one("#cfg-agents-yaml").value == "/custom/agents.yaml"
        assert screen.query_one("#cfg-log-file").value == "logs/x.ndjson"
        assert screen.query_one("#cfg-api-host").value == "127.0.0.1"
        assert screen.query_one("#cfg-api-port").value == "9001"
        assert screen.query_one("#cfg-api-profile").value == "analyst"
        assert screen.query_one("#cfg-api-mode").value == "ask"
        assert screen.query_one("#cfg-profiles-dir").value == "pf"
        assert screen.query_one("#cfg-logs-dir").value == "lg"
        assert screen.query_one("#cfg-auto-save").value is False
        assert screen.query_one("#cfg-resume-prompt").value is False
        assert screen.query_one("#cfg-tr-is-multi-model").value is True
        assert screen.query_one("#cfg-hf-remote").value is True
        # Vision style + log level RadioSets should be positioned correctly.
        assert screen.query_one("#cfg-openai-vision-style").pressed_index == 1
        assert screen.query_one("#cfg-log-level").pressed_index == 0


async def test_config_screen_save_round_trips_new_sections():
    settings = _settings()
    settings["openai"]["vision_style"] = "bedrock"
    settings["huggingface"]["remote"] = True
    settings["transformers"]["is_multi_model"] = True
    settings["model_params"] = {
        "use_agent_pool": True,
        "agent_pool_size": 7,
        "use_oauth": True,
    }
    settings["model_params"]["agents_yaml"] = "/custom/agents.yaml"
    settings["logging"] = {"log_level": "WARNING", "log_file": "logs/z.ndjson"}
    settings["api_server"] = {
        "host": "10.0.0.1",
        "port": 8123,
        "profile": "bug-hunter",
        "mode": "plan",
    }
    settings["paths"] = {"profiles_dir": "P", "logs_dir": "L"}
    settings["session"] = {"auto_save": False, "resume_prompt": False}
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        await pilot.pause()
        screen._save()
        await pilot.pause()
        result = app.result
        assert result["openai"]["vision_style"] == "bedrock"
        assert result["huggingface"]["remote"] is True
        assert result["transformers"]["is_multi_model"] is True
        assert result["model_params"]["use_agent_pool"] is True
        assert result["model_params"]["use_oauth"] is True
        assert result["model_params"]["agent_pool_size"] == 7
        assert result["model_params"]["agents_yaml"] == "/custom/agents.yaml"
        assert result["logging"]["log_level"] == "WARNING"
        assert result["logging"]["log_file"] == "logs/z.ndjson"
        assert result["api_server"]["host"] == "10.0.0.1"
        assert result["api_server"]["port"] == 8123
        assert result["api_server"]["profile"] == "bug-hunter"
        assert result["api_server"]["mode"] == "plan"
        assert result["paths"]["profiles_dir"] == "P"
        assert result["paths"]["logs_dir"] == "L"
        assert result["session"]["auto_save"] is False
        assert result["session"]["resume_prompt"] is False


async def test_config_screen_round_trips_openai_responses_and_timeouts():
    settings = _settings()
    settings["openai"]["responses_enabled"] = True
    settings["model_params"] = {
        "stream_timeout": 111.0,
        "first_chunk_timeout": 222.0,
    }
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        assert screen.query_one("#cfg-openai-responses").value is True
        assert screen.query_one("#cfg-stream-timeout").value == "111.0"
        assert screen.query_one("#cfg-first-chunk-timeout").value == "222.0"
        screen._save()
        await pilot.pause()
        result = app.result
        assert result["openai"]["responses_enabled"] is True
        assert result["model_params"]["stream_timeout"] == 111.0
        assert result["model_params"]["first_chunk_timeout"] == 222.0


async def test_config_screen_round_trips_api_permission_settings():
    settings = _settings()
    settings["api_server"] = {
        "permission_mode": "auto",
        "permission_timeout": 15.0,
    }
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        assert screen.query_one("#cfg-api-permission-mode").value == "auto"
        assert screen.query_one("#cfg-api-permission-timeout").value == "15.0"
        screen._save()
        await pilot.pause()
        api = app.result["api_server"]
        assert api["permission_mode"] == "auto"
        assert api["permission_timeout"] == 15.0


async def test_config_screen_preserves_unknown_settings():
    settings = _settings()
    settings["future_section"] = {"enabled": True}
    settings["model_params"]["future_param"] = 42
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        screen._save()
        await pilot.pause()
        result = app.result
        assert result["future_section"] == {"enabled": True}
        assert result["model_params"]["future_param"] == 42


async def test_config_screen_egress_section_round_trip_and_preserves_unknown():
    settings = _settings()
    settings["egress"] = {
        "trusted_hosts": "gpu-box,http://10.0.0.5:11434",
        "redactors": "secrets,pii,entropy",
        "max_chars": 1234,
        "scan_max_chars": 5678,
        "audit_enabled": False,
        "future_key": "keep-me",
    }
    app = _HostApp(settings)
    async with app.run_test() as pilot:
        screen = app.screen
        await pilot.pause()
        assert (
            screen.query_one("#cfg-egress-trusted-hosts").value
            == "gpu-box,http://10.0.0.5:11434"
        )
        assert screen.query_one("#cfg-egress-redactors").value == "secrets,pii,entropy"
        assert screen.query_one("#cfg-egress-max-chars").value == "1234"
        assert screen.query_one("#cfg-egress-scan-max-chars").value == "5678"
        assert screen.query_one("#cfg-egress-audit-enabled").value is False
        screen._save()
        await pilot.pause()
        egress = app.result["egress"]
        assert egress["trusted_hosts"] == "gpu-box,http://10.0.0.5:11434"
        assert egress["redactors"] == "secrets,pii,entropy"
        assert egress["max_chars"] == 1234
        assert egress["scan_max_chars"] == 5678
        assert egress["audit_enabled"] is False
        assert egress["future_key"] == "keep-me"
