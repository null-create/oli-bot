from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from ..config import configs

if TYPE_CHECKING:
    from ..config import AppConfig

from .base import ModelBackend
from .huggingface import HuggingFaceBackend
from .ollama import OllamaBackend
from .openai import OpenAIBackend
from .transformers import TransformersBackend


def create_model_backend(
    url: str,
    backend_type: str,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    config: Optional["AppConfig"] = None,
) -> ModelBackend:
    """Factory function to create the appropriate model backend.

    The ``url`` argument is only meaningful for the Ollama backend, which
    supports multi-server URL switching. For OpenAI and HuggingFace, the
    base URL is taken from ``config`` so that a stale Ollama server URL
    can't accidentally be sent to a hosted API (which would produce a
    404 like ``POST http://localhost:11434/chat/completions``).

    ``api_key`` and ``base_url`` are optional per-agent overrides (e.g. from
    ``agents.yaml``) that take precedence over the effective ``AppConfig``
    values when provided. Callers should pass the settings-resolved config
    so ``settings.json`` values win over env/defaults; the module-global
    ``configs`` singleton is only a fallback for legacy callers.
    """
    cfg = config or configs

    if backend_type == "openai":
        return OpenAIBackend(
            api_key=api_key or cfg.openai_api_key,
            base_url=base_url or cfg.openai_base_url,
            model=model or cfg.openai_model,
            vision_style=cfg.openai_vision_style,
            responses_enabled=cfg.openai_responses_enabled,
            optional_headers=cfg.openai_optional_headers,
        )

    elif backend_type == "ollama":
        return OllamaBackend(
            base_url=base_url or url or cfg.ollama_base_url,
            ctx_size=cfg.ollama_ctx_size,
            model=model or cfg.ollama_model,
        )

    elif backend_type == "huggingface":
        return HuggingFaceBackend(
            model=model or cfg.huggingface_model,
            api_key=api_key or cfg.huggingface_api_key,
            base_url=base_url or cfg.huggingface_base_url,
        )

    elif backend_type == "transformers":
        return TransformersBackend(
            model=model or cfg.transformers_model,
            device=cfg.transformers_device,
            dtype=cfg.transformers_dtype,
            is_multi_model=cfg.transformers_is_multi_model,
        )

    else:
        raise ValueError(f"Unknown model backend: {backend_type}")


__all__ = ["create_model_backend"]
