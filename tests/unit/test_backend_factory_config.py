"""The backend factory must honour the effective settings-resolved config."""

from oli_bot.backends import create_model_backend
from oli_bot.config import AppConfig


def test_factory_uses_passed_config_for_openai(tmp_path):
    cfg = AppConfig(
        _env_file=None,
        backend="openai",
        openai_api_key="sk-from-settings",
        openai_base_url="https://settings.example.com/v1",
        openai_model="settings-model",
        openai_vision_style="bedrock",
        openai_responses_enabled=True,
        openai_optional_headers={"X-Test": "yes"},
    )
    backend = create_model_backend("", "openai", config=cfg)

    assert backend.api_key == "sk-from-settings"
    assert backend.base_url == "https://settings.example.com/v1"
    assert backend.model == "settings-model"
    assert backend.vision_style == "bedrock"
    assert backend.responses_enabled is True
    assert backend.client.default_headers["X-Test"] == "yes"


def test_factory_uses_passed_config_for_ollama_ctx_size():
    cfg = AppConfig(_env_file=None, backend="ollama", ollama_ctx_size=32768)
    backend = create_model_backend("", "ollama", config=cfg)
    assert backend.n_ctx == 32768
