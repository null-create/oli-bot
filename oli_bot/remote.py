"""Conversion helpers for state returned by the private API server."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from .models import Message
from .settings import SETTINGS_FLAT_MAP


def message_from_dict(data: Mapping[str, Any]) -> Message:
    """Convert persisted/API message JSON without constructing an agent."""
    return Message(
        role=str(data["role"]),
        content=str(data.get("content", "")),
        tool_calls=data.get("tool_calls"),
        name=data.get("name"),
        timestamp=data.get("timestamp"),
        tool_call_id=data.get("tool_call_id"),
        activity=data.get("activity"),
    )


def messages_from_dicts(data: list[Mapping[str, Any]] | None) -> list[Message]:
    return [message_from_dict(message) for message in data or []]


def flat_to_nested(
    flat: Mapping[str, Any], settings: Mapping[str, Any]
) -> dict[str, Any]:
    """Overlay flat API config values on nested settings, preserving extras."""
    nested = deepcopy(dict(settings))
    for flat_key, (group, nested_key) in SETTINGS_FLAT_MAP.items():
        if flat_key not in flat:
            continue
        if group:
            nested.setdefault(group, {})[nested_key] = deepcopy(flat[flat_key])
        else:
            nested[nested_key] = deepcopy(flat[flat_key])
    return nested


def nested_to_flat(settings: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten nested settings for ``PUT /v1/config``."""
    flat: dict[str, Any] = {}
    for flat_key, (group, nested_key) in SETTINGS_FLAT_MAP.items():
        if group:
            value = settings.get(group, {}).get(nested_key)
        else:
            value = settings.get(nested_key)
        if value is not None:
            flat[flat_key] = deepcopy(value)
    return flat


def session_id_from_state(state: Mapping[str, Any]) -> str:
    """Accept raw-session and command-state response shapes."""
    session_id = state.get("session_id") or state.get("id") or ""
    if session_id:
        return str(session_id)
    session = state.get("session")
    if isinstance(session, Mapping):
        return str(session.get("id") or session.get("session_id") or "")
    return ""


def session_messages_from_state(state: Mapping[str, Any]) -> list[Message]:
    raw = state.get("messages")
    if raw is None and isinstance(state.get("session"), Mapping):
        raw = state["session"].get("messages")
    return messages_from_dicts(raw or [])


def session_todos_from_state(state: Mapping[str, Any]) -> list[dict]:
    session = state.get("session")
    if isinstance(session, Mapping):
        return list(session.get("todos") or [])
    return list(state.get("todos") or [])


__all__ = [
    "flat_to_nested",
    "message_from_dict",
    "messages_from_dicts",
    "nested_to_flat",
    "session_id_from_state",
    "session_messages_from_state",
    "session_todos_from_state",
]
