"""Tests for UI-independent service operations and their management routes."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from oli_bot.agent import Agent
from oli_bot.api.app import create_app
from oli_bot.api.routers import operations as operation_routes
from oli_bot.backends.upstream_manager import UpstreamManager
from oli_bot.config import AppConfig
from oli_bot.mcp_client import MCPClientManager
from oli_bot.models import Message, ModelResponse, TextChunk, ToolCall, ToolCallChunk
from oli_bot.profiles.manager import ProfileManager
from oli_bot.service.operations import ServiceOperations, StateBusy
from oli_bot.service.runtime import ServiceRuntime
from oli_bot.sessions import ConversationStore, Session, WorkspaceManager
from oli_bot.settings import SettingsManager
from oli_bot.tools.manager import BuiltinToolManager


class _Backend:
    def __init__(self, model="large"):
        self.model = model
        self.base_url = "http://one.test"
        self.urls = []

    def set_base_url(self, url):
        self.base_url = url
        self.urls.append(url)

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        yield TextChunk("ok")

    async def generate(self, model=None, messages=None, **kwargs):
        return ModelResponse(
            content="```markdown\nYou are an AI assistant specialized in testing.\n```"
        )


def _agent(tmp_path: Path, backend=None) -> Agent:
    backend = backend or _Backend()
    config = AppConfig(
        _env_file=None,
        backend="ollama",
        ollama_model="large",
        ollama_small_model="small",
        offline_mode=True,
    )
    session = Session(workspace=None)
    tools = BuiltinToolManager(session=session, backend=backend, config=config)
    mcp = MCPClientManager(
        config=config,
        config_path=str(tmp_path / "mcp.json"),
        builtin_tools=tools,
        offline_mode=True,
        session=session,
    )
    profiles = tmp_path / "profiles"
    for name in ("default", "coder"):
        directory = profiles / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "AGENTS.md").write_text(f"You are {name}.")
    agent = Agent(
        role="root",
        backend=backend,
        mcp_manager=mcp,
        config=config,
        profile_manager=ProfileManager(str(profiles)),
        profile_name="default",
    )
    agent._session = session
    return agent


def _operations(tmp_path: Path, backend=None) -> ServiceOperations:
    agent = _agent(tmp_path, backend)
    upstream = UpstreamManager(config_path=None)
    upstream.add_server("one", "http://one.test")
    upstream.set_large_model("one", "large")
    upstream.set_small_model("one", "small")
    upstream.add_server("two", "http://two.test")
    return ServiceOperations(
        agent=agent,
        config=agent.config,
        store=ConversationStore(str(tmp_path / "sessions")),
        workspace_manager=WorkspaceManager(tmp_path / "workspaces"),
        upstream_manager=upstream,
        settings_manager=SettingsManager(tmp_path / "settings"),
    )


def test_status_contains_all_context_fields(tmp_path):
    operations = _operations(tmp_path)
    status = operations.status([Message(role="user", content="hello")])
    assert {
        "backend",
        "model",
        "tier",
        "large_model",
        "small_model",
        "mode",
        "profile",
        "version",
        "workspace",
        "offline",
        "dry_run",
        "context_tokens",
    } <= status.keys()
    assert status["large_model"] == "large"
    assert status["small_model"] == "small"
    assert status["context_tokens"] > 0


def test_mode_switch_sanitizes_history_first(tmp_path):
    operations = _operations(tmp_path)
    operations.messages.extend(
        [
            Message(role="user", content="old"),
            Message(role="tool", content="orphan", tool_call_id="missing"),
        ]
    )
    result = operations.set_mode("ask")
    assert result["mode"] == "ask"
    assert result["messages_sanitized"] == 1
    assert all(message.role != "tool" for message in operations.messages)


def test_model_tier_and_toggles_update_live_state(tmp_path):
    operations = _operations(tmp_path)
    assert operations.set_model_tier("small")["model"] == "small"
    assert operations.status()["tier"] == "small"
    assert operations.set_model("other")["model"] == "other"
    assert operations.set_tier_model("large", "new-large")["large_model"] == "new-large"
    assert operations.set_offline(False)["offline"] is False
    assert operations.agent.mcp_manager._offline_mode is False
    assert operations.agent.mcp_manager._gate._config.offline_mode is False
    assert operations.set_dry_run(True)["dry_run"] is True
    assert operations.agent.mcp_manager._gate._config.dry_run is True


@pytest.mark.asyncio
async def test_available_models_use_backend_and_filters(tmp_path):
    operations = _operations(tmp_path)
    operations.config.model_filters = "hidden"
    operations.agent.backend.client = SimpleNamespace(
        list=AsyncMock(
            return_value=SimpleNamespace(
                models=[
                    SimpleNamespace(model="visible"),
                    SimpleNamespace(model="hidden-model"),
                ]
            )
        )
    )
    assert await operations.list_available_models() == ["visible"]


def test_server_and_registry_operations_match_tui(tmp_path):
    operations = _operations(tmp_path)
    operations.set_default_server("two")
    assert operations.server_name == "two"
    assert operations.current_session_id
    first_session = operations.current_session_id
    operations.switch_server("one")
    assert (
        operations.current_session_id and operations.current_session_id != first_session
    )
    operations.set_server_model("one", "default-model")
    operations.add_model("friendly", "actual", "small")
    registry = operations.list_models()
    assert registry["models"]["friendly"] == "actual"
    assert registry["small_model"] == "actual"
    assert operations.remove_model("friendly")["removed"] == "actual"
    operations.remove_server("two")
    assert [server["name"] for server in operations.list_servers()] == ["one"]


@pytest.mark.asyncio
async def test_add_server_validates_before_persisting(tmp_path):
    operations = _operations(tmp_path)
    with patch.object(
        UpstreamManager, "validate_ollama_url", new=AsyncMock(return_value=(True, ""))
    ):
        servers = await operations.add_server("three", "http://three.test")
    assert servers[-1]["name"] == "three"
    with patch.object(
        UpstreamManager,
        "validate_ollama_url",
        new=AsyncMock(return_value=(False, "down")),
    ):
        with pytest.raises(ValueError, match="down"):
            await operations.add_server("bad", "http://bad.test")
    assert all(server["name"] != "bad" for server in operations.list_servers())


def test_remove_active_server_rebinds_session_and_preserves_history(tmp_path):
    operations = _operations(tmp_path)
    old_session = operations.new_session()["session_id"]
    operations.messages.append(Message(role="user", content="remember me"))

    servers = operations.remove_server("one")
    assert [server["name"] for server in servers] == ["two"]
    assert operations.server_name == "two"
    assert operations.agent.backend.base_url == "http://two.test"
    new_session = operations.current_session_id
    assert new_session and new_session != old_session
    assert operations.status()["session_id"] == new_session

    store = operations._require_store()
    saved = store.load_session("one", old_session)
    assert [m["content"] for m in saved["messages"] if m["role"] == "user"] == [
        "remember me"
    ]
    assert store.load_session("two", new_session) is not None
    with pytest.raises(ValueError, match="not found"):
        operations.remove_server("one")


def test_seed_default_does_not_restore_removed_last_server(tmp_path):
    path = tmp_path / "hosts.json"
    manager = UpstreamManager(config_path=str(path))
    manager.seed_default("http://one.test")
    assert [server.name for server in manager.list_servers()] == ["one.test"]

    manager.remove_server("one.test")
    assert manager.list_servers() == []

    reloaded = UpstreamManager(config_path=str(path))
    reloaded.seed_default("http://one.test")
    assert reloaded.list_servers() == []


def test_session_switch_resume_purge_and_delete(tmp_path):
    operations = _operations(tmp_path)
    first = operations.new_session()["session_id"]
    operations.messages.append(Message(role="user", content="remember"))
    second = operations.new_session()["session_id"]
    saved = operations._require_store().load_session(operations.server_name, first)
    assert [
        message["content"] for message in saved["messages"] if message["role"] == "user"
    ] == ["remember"]
    previous = operations.current_session_id
    with pytest.raises(ValueError, match="not found"):
        operations.switch_session("missing")
    assert operations.current_session_id == second
    assert operations.switch_session(first)["session_id"] == first
    assert operations.resume_last_session()["session_id"] == second
    assert operations.rename_session(first, "renamed")["name"] == "renamed"
    assert operations.delete_session(second)["deleted"] == second
    assert operations.current_session_id != second
    purged = operations.purge_sessions()
    assert purged["deleted"] >= 1
    assert (
        operations._require_store().list_sessions(operations.server_name)[0]["id"]
        == operations.current_session_id
    )
    with pytest.raises(ValueError, match="not found"):
        operations.switch_session(first)


def test_deleting_active_session_does_not_recreate_deleted_file(tmp_path):
    operations = _operations(tmp_path)
    session_id = operations.new_session()["session_id"]
    operations.messages.append(Message(role="user", content="delete me"))
    result = operations.delete_session(session_id[:8])
    assert (
        operations._require_store().load_session(operations.server_name, session_id)
        is None
    )
    assert operations.current_session_id != session_id
    assert result["session_id"] == operations.current_session_id
    replacement = operations._require_store().load_session(
        operations.server_name, result["session_id"]
    )
    assert [message["role"] for message in replacement["messages"]] == ["system"]


def test_session_prefix_must_be_unique(tmp_path):
    operations = _operations(tmp_path)
    first = operations.new_session()["session_id"]
    second = operations.new_session()["session_id"]
    prefix = first[: max(1, len(first) - 1)]
    if second.startswith(prefix):
        with pytest.raises(ValueError, match="Multiple"):
            operations.switch_session(prefix)
    assert operations.switch_session(first[:8])["session_id"] == first


def test_switch_server_saves_old_namespace_before_creating_new_session(tmp_path):
    operations = _operations(tmp_path)
    old_id = operations.new_session()["session_id"]
    operations.messages.append(Message(role="user", content="on one"))
    operations.switch_server("two")
    old = operations._require_store().load_session("one", old_id)
    assert [
        message["content"] for message in old["messages"] if message["role"] == "user"
    ] == ["on one"]
    assert operations.current_session_id
    assert (
        operations._require_store().load_session("two", operations.current_session_id)
        is not None
    )


def test_session_reference_reloads_after_acquiring_mutation_lock(tmp_path):
    operations = _operations(tmp_path)
    session_id = operations.new_session()["session_id"]
    store = operations._require_store()
    store.save_session(
        operations.server_name,
        session_id,
        [Message(role="user", content="latest socket turn")],
        "large",
        "default",
    )
    scoped = operations.for_session_reference(session_id)
    # A newer save after facade creation must win; loading happens under lock.
    store.save_session(
        operations.server_name,
        session_id,
        [Message(role="user", content="newest socket turn")],
        "large",
        "default",
    )
    asyncio.run(scoped.mutate(lambda: scoped.set_mode("ask")))
    assert [message.content for message in scoped.messages] == ["newest socket turn"]
    assert [message.role for message in operations.messages] == ["system"]
    stored = store.load_session(operations.server_name, session_id)
    assert [message["content"] for message in stored["messages"]] == [
        "newest socket turn"
    ]


def test_clear_persists_empty_history(tmp_path):
    operations = _operations(tmp_path)
    session_id = operations.new_session()["session_id"]
    operations.messages.append(Message(role="user", content="remove me"))
    operations.clear_session()
    stored = operations._require_store().load_session(
        operations.server_name, session_id
    )
    assert all(message["role"] != "user" for message in stored["messages"])


def test_workspace_sensitive_path_requires_permission(tmp_path):
    operations = _operations(tmp_path)
    sensitive = tmp_path / ".ssh"
    sensitive.mkdir()
    with pytest.raises(ValueError, match="denied"):
        asyncio.run(operations.set_workspace(str(sensitive)))
    assert operations.agent._session.workspace is None
    state = asyncio.run(operations.set_workspace(str(sensitive), "session"))
    assert state["sensitive"] is True
    assert "workspace_sensitive" in operations.agent._session._session_grants
    assert operations.unset_workspace()["current"] is None


def test_mcp_and_offline_verification(tmp_path):
    operations = _operations(tmp_path)
    config = operations.agent.mcp_manager.list_servers()
    assert config == []
    from oli_bot.models import MCPServerConfig

    operations.add_mcp(MCPServerConfig(name="local", command="echo"))
    operations.add_mcp(
        MCPServerConfig(name="remote", transport="http", url="http://remote.test")
    )
    assert len(operations.list_mcp()) == 2
    operations.update_mcp("local", MCPServerConfig(name="local", command="printf"))
    assert operations.list_mcp()[0]["command"] == "printf"
    operations.remove_mcp("local")
    assert [server["name"] for server in operations.list_mcp()] == ["remote"]
    operations.set_offline(False)
    verification = operations.verify_offline()
    assert verification["ok"] is False
    assert any("remote" in warning for warning in verification["warnings"])


@pytest.mark.asyncio
async def test_profile_create_calls_model_and_load_clears_history(tmp_path):
    operations = _operations(tmp_path)
    created = await operations.create_profile("tester")
    assert created["active"] is False
    assert (tmp_path / "profiles" / "tester" / "AGENTS.md").is_file()
    operations.messages.append(Message(role="user", content="old"))
    loaded = operations.load_profile("tester")
    assert loaded["profile"] == "tester"
    assert [message.role for message in operations.messages] == ["system"]


@pytest.mark.asyncio
async def test_blocking_mutation_waits_and_nonblocking_mutation_is_refused(tmp_path):
    operations = _operations(tmp_path)
    await operations.lock.acquire()
    with pytest.raises(StateBusy):
        await operations.mutate(operations.set_dry_run, blocking=False)
    waiting = asyncio.create_task(
        operations.mutate(lambda: operations.set_dry_run(True))
    )
    await asyncio.sleep(0)
    assert not waiting.done()
    operations.lock.release()
    await waiting
    assert operations.config.dry_run is True


def test_invalid_tier_leaves_model_state_unchanged(tmp_path):
    operations = _operations(tmp_path)
    operations.config.ollama_small_model = ""
    operations.upstream_manager.get_active().small_model = ""
    before = operations.status()
    with pytest.raises(ValueError, match="No small model"):
        operations.set_model_tier("small")
    after = operations.status()
    assert after["model"] == before["model"]
    assert after["tier"] == before["tier"]


def test_effective_settings_preserves_unknown_keys(tmp_path):
    operations = _operations(tmp_path)
    settings = operations.settings_manager.load()
    settings["future"] = {"enabled": True}
    settings["ollama"]["future_option"] = "keep"
    settings["session"]["auto_save"] = False
    settings["session"]["future_preference"] = "keep"
    settings["workspace"]["max_workspaces"] = 7
    operations.settings_manager.save(settings)
    effective = operations.effective_settings()
    assert effective["future"] == {"enabled": True}
    assert effective["ollama"]["future_option"] == "keep"
    assert effective["session"]["auto_save"] is False
    assert effective["session"]["future_preference"] == "keep"
    assert effective["workspace"]["max_workspaces"] == 7


def test_runtime_config_update_rebuilds_backend(tmp_path):
    config = AppConfig(_env_file=None, backend="ollama", ollama_model="large")
    backend = _Backend()
    replacement = _Backend("replacement")
    upstream = UpstreamManager(config_path=None)
    upstream.add_server("one", "http://one.test")
    with (
        patch("oli_bot.service.runtime.create_model_backend", return_value=backend),
        patch("oli_bot.service.runtime.UpstreamManager", return_value=upstream),
        patch(
            "oli_bot.service.runtime.ConversationStore",
            return_value=ConversationStore(str(tmp_path / "sessions")),
        ),
        patch(
            "oli_bot.service.runtime.WorkspaceManager",
            return_value=WorkspaceManager(tmp_path / "workspaces"),
        ),
        patch("oli_bot.service.runtime.MCPClientManager") as mcp_class,
    ):
        mcp_class.return_value = SimpleNamespace(
            _offline_mode=True,
            use_oauth=False,
            _gate=SimpleNamespace(_config=config),
        )
        runtime = ServiceRuntime(config, upstream_manager=upstream)
        settings = SettingsManager(tmp_path / "settings")
        operations = ServiceOperations(runtime, settings_manager=settings)
        nested = settings.load()
        nested["ollama"]["large_model"] = "replacement"
        with patch(
            "oli_bot.service.runtime.create_model_backend", return_value=replacement
        ):
            operations.update_config(nested)
    assert runtime.agent.backend is replacement
    assert runtime._builtin_tools._backend is replacement
    assert operations.config.ollama_model == "replacement"


def _api(tmp_path: Path) -> tuple[FastAPI, TestClient, ServiceOperations]:
    operations = _operations(tmp_path)
    app = create_app()
    app.state.agent = operations.agent
    app.state.config = operations.config
    app.state.lock = operations.lock
    app.state.session_store = operations.store
    app.state.workspace_manager = operations.workspace_manager
    app.state.upstream_manager = operations.upstream_manager
    app.state.settings_manager = operations.settings_manager
    app.state.runtime = None
    app.state.agent_pool = None
    app.state.session_locks = {}
    from tests.api_auth_helpers import install_test_auth

    return app, TestClient(app, headers=install_test_auth(app)), operations


def test_command_routes_cover_status_toggles_models_and_servers(tmp_path):
    app, client, operations = _api(tmp_path)
    assert client.get("/v1/status").status_code == 200
    operations.agent.backend.client = SimpleNamespace(
        list=AsyncMock(
            return_value=SimpleNamespace(models=[SimpleNamespace(model="remote")])
        )
    )
    assert client.get("/v1/model/available").json()["models"] == ["remote"]
    assert client.put("/v1/mode", json={"mode": "plan"}).json()["mode"] == "plan"
    assert (
        client.put("/v1/model", json={"model": "api-model"}).json()["model"]
        == "api-model"
    )
    assert (
        client.put("/v1/model/tier", json={"tier": "small"}).json()["tier"] == "small"
    )
    assert client.put("/v1/offline").json()["offline"] is False
    assert client.put("/v1/dry-run").json()["dry_run"] is True
    assert client.put("/v1/offline", json={"enabled": False}).json()["offline"] is False
    assert client.put("/v1/dry-run", json={"enabled": True}).json()["dry_run"] is True
    assert client.get("/v1/servers").status_code == 200
    assert client.put("/v1/servers/two/default").status_code == 200
    assert client.put("/v1/servers/one/switch").status_code == 200
    assert (
        client.put("/v1/servers/one/model", json={"model": "defaulted"}).status_code
        == 200
    )
    assert (
        client.post(
            "/v1/model/registry",
            json={"name": "friend", "actual": "real", "tier": "large"},
        ).status_code
        == 200
    )
    assert client.get("/v1/model/registry").json()["models"]["friend"] == "real"
    assert client.delete("/v1/model/registry/friend").status_code == 200
    assert client.delete("/v1/servers/two").status_code == 200


def test_remove_active_server_route_returns_rebound_session(tmp_path):
    app, client, operations = _api(tmp_path)
    sid = client.post("/v1/sessions").json()["id"]
    headers = {"X-Oli-Session-ID": sid}
    switched = client.put("/v1/servers/two/switch", headers=headers)
    assert switched.status_code == 200
    sid = switched.json()["status"]["session_id"]
    headers = {"X-Oli-Session-ID": sid}

    response = client.delete("/v1/servers/two", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert [server["name"] for server in body["servers"]] == ["one"]
    new_sid = body["status"]["session_id"]
    assert new_sid and new_sid != sid
    assert (
        client.get("/v1/status", params={"session_id": new_sid}).json()["session_id"]
        == new_sid
    )


def test_session_bound_status_uses_requested_history(tmp_path):
    app, client, operations = _api(tmp_path)
    first = client.post("/v1/sessions").json()["id"]
    second = client.post("/v1/sessions").json()["id"]
    store = operations._require_store()
    store.save_session(
        operations.server_name,
        first,
        [Message(role="user", content="first history")],
        "large",
        "default",
    )
    store.save_session(
        operations.server_name,
        second,
        [Message(role="user", content="second history with more tokens")],
        "large",
        "default",
    )
    first_status = client.get("/v1/status", params={"session_id": first}).json()
    second_status = client.get("/v1/status", params={"session_id": second}).json()
    assert first_status["session_id"] == first
    assert second_status["session_id"] == second
    assert first_status["context_tokens"] != second_status["context_tokens"]
    response = client.put(
        "/v1/mode",
        params={"session_id": first},
        json={"mode": "ask"},
    )
    assert response.status_code == 400
    assert (
        client.put(
            "/v1/model",
            params={"session_id": first},
            json={"model": "not-allowed"},
        ).status_code
        == 400
    )


def test_process_wide_routes_reject_session_binding_without_mutating(tmp_path):
    app, client, operations = _api(tmp_path)
    session_id = client.post("/v1/sessions").json()["id"]
    params = {"session_id": session_id}
    original_profile = operations.agent.profile_name
    original_workspace = operations.agent._session.workspace
    original_mcp = operations.list_mcp()

    assert client.put("/v1/profiles/coder", params=params).status_code == 400
    assert (
        client.post("/v1/profiles", params=params, json={"name": "new"}).status_code
        == 400
    )
    assert (
        client.put(
            "/v1/workspace", params=params, json={"path": str(tmp_path)}
        ).status_code
        == 400
    )
    assert client.delete("/v1/workspace", params=params).status_code == 400
    assert (
        client.post(
            "/v1/mcp", params=params, json={"name": "local", "command": "echo"}
        ).status_code
        == 400
    )
    assert (
        client.put("/v1/config", params=params, json={"temperature": 0.1}).status_code
        == 400
    )
    assert client.post("/v1/sessions", params=params).status_code == 400
    assert client.post("/v1/sessions/resume-last", params=params).status_code == 400
    assert client.post("/v1/sessions/purge", params=params).status_code == 400
    assert (
        client.put("/v1/mode", params=params, json={"mode": "ask"}).status_code == 400
    )
    assert client.put("/v1/servers/one/switch", params=params).status_code == 400

    assert operations.agent.profile_name == original_profile
    assert operations.agent._session.workspace == original_workspace
    assert operations.list_mcp() == original_mcp


def test_bound_clear_persists_only_requested_session(tmp_path):
    app, client, operations = _api(tmp_path)
    first = client.post("/v1/sessions").json()["id"]
    second = client.post("/v1/sessions").json()["id"]
    store = operations._require_store()
    for session_id, text in ((first, "first"), (second, "second")):
        store.save_session(
            operations.server_name,
            session_id,
            [Message(role="user", content=text)],
            "large",
            "default",
        )
    assert (
        client.post("/v1/sessions/clear", params={"session_id": first}).status_code
        == 200
    )
    first_data = store.load_session(operations.server_name, first)
    second_data = store.load_session(operations.server_name, second)
    assert all(message["role"] != "user" for message in first_data["messages"])
    assert any(
        message.get("content") == "second" for message in second_data["messages"]
    )


def test_bound_clear_reloads_session_inside_turn_lock(tmp_path):
    app, client, operations = _api(tmp_path)
    session_id = client.post("/v1/sessions").json()["id"]
    store = operations._require_store()
    store.save_session(
        operations.server_name,
        session_id,
        [Message(role="user", content="old")],
        "large",
        "default",
    )
    original_mutate = ServiceOperations.mutate
    original_clear = ServiceOperations.clear_session
    cleared_histories = []

    async def update_before_mutation(self, operation, **kwargs):
        store.save_session(
            operations.server_name,
            session_id,
            [Message(role="user", content="latest")],
            "large",
            "default",
        )
        return await original_mutate(self, operation, **kwargs)

    def record_clear(self):
        cleared_histories.append([message.content for message in self.messages])
        return original_clear(self)

    with (
        patch.object(ServiceOperations, "mutate", update_before_mutation),
        patch.object(ServiceOperations, "clear_session", record_clear),
    ):
        assert (
            client.post(
                "/v1/sessions/clear", params={"session_id": session_id}
            ).status_code
            == 200
        )
    assert cleared_histories == [["latest"]]


def test_session_profile_workspace_and_mcp_routes(tmp_path):
    app, client, operations = _api(tmp_path)
    created = client.post("/v1/sessions").json()
    sid = created["id"]
    assert (
        client.put(f"/v1/sessions/{sid}", json={"name": "api"}).json()["name"] == "api"
    )
    assert client.put(f"/v1/sessions/{sid}/switch").json()["session_id"] == sid
    assert client.post("/v1/sessions/clear").json()["total_tokens"] == 0
    assert client.post("/v1/sessions/resume-last").status_code == 200
    assert client.post("/v1/sessions/purge").status_code == 200
    assert client.get("/v1/profiles").status_code == 200
    assert client.put("/v1/profiles/coder").json()["active"] is True
    target = tmp_path / "workspace"
    target.mkdir()
    assert client.put("/v1/workspace", json={"path": str(target)}).status_code == 200
    assert client.delete("/v1/workspace").status_code == 200
    assert (
        client.post("/v1/mcp", json={"name": "local", "command": "echo"}).status_code
        == 200
    )
    assert client.get("/v1/mcp").status_code == 200
    assert client.delete("/v1/mcp/local").status_code == 200
    assert client.get("/v1/offline/verify").status_code == 200


class _QuestionBackend(_Backend):
    def __init__(self):
        super().__init__("question")
        self.calls = 0
        self.tool_results = []

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        self.calls += 1
        if self.calls == 1:
            yield ToolCallChunk(
                [
                    ToolCall(
                        id="question-1",
                        name="builtin__question",
                        parameters={
                            "questions": [
                                {"question": "Continue?", "options": ["yes", "no"]}
                            ]
                        },
                    )
                ]
            )
            return
        self.tool_results = [
            message.content for message in messages if message.role == "tool"
        ]
        yield TextChunk("answered")


@pytest.mark.parametrize("permission_mode", ["prompt", "auto"])
def test_websocket_question_round_trip(tmp_path, permission_mode):
    app, client, operations = _api(tmp_path)
    backend = _QuestionBackend()
    operations.agent.backend = backend
    operations.agent.mcp_manager._builtin_tools._backend = backend
    operations.config.api_permission_mode = permission_mode
    operations.config.api_permission_timeout = 0
    with client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "ask me"})
        while True:
            frame = ws.receive_json()
            if frame["type"] == "question_request":
                break
        request = frame["data"]
        assert request["questions"][0]["question"] == "Continue?"
        ws.send_json(
            {
                "action": "question_response",
                "id": request["id"],
                "answers": {"continue": "yes"},
            }
        )
        frames = []
        while True:
            frame = ws.receive_json()
            frames.append(frame)
            if frame["type"] == "done":
                break
    assert frames[-1]["data"]["full_text"] == "answered"
    assert any('{"continue": "yes"}' in result for result in backend.tool_results)


def test_websocket_disconnect_cancels_indefinite_permission(tmp_path):
    app, client, operations = _api(tmp_path)
    operations.config.api_permission_mode = "prompt"
    operations.config.api_permission_timeout = 0
    started = asyncio.Event()

    class BlockingPermissionBackend(_Backend):
        async def stream_generate(self, messages, tools=None, max_tokens=None):
            yield ToolCallChunk(
                [
                    ToolCall(
                        id="write-1",
                        name="builtin__write_file",
                        parameters={
                            "file_path": str(tmp_path / "disconnected"),
                            "content": "x",
                        },
                    )
                ]
            )
            started.set()
            await asyncio.sleep(30)
            yield TextChunk("should not finish")

    operations.agent.backend = BlockingPermissionBackend()
    with client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "write"})
        while True:
            frame = ws.receive_json()
            if frame["type"] == "permission_request":
                assert frame["data"]["timeout"] is None
                break
    assert not (tmp_path / "disconnected").exists()


def test_websocket_indefinite_permission_interrupt_denies(tmp_path):
    app, client, operations = _api(tmp_path)
    operations.config.api_permission_mode = "prompt"
    operations.config.api_permission_timeout = 0

    class PermissionBackend(_Backend):
        def __init__(self):
            super().__init__("permission")
            self.calls = 0

        async def stream_generate(self, messages, tools=None, max_tokens=None):
            self.calls += 1
            if self.calls == 1:
                yield ToolCallChunk(
                    [
                        ToolCall(
                            id="write-1",
                            name="builtin__write_file",
                            parameters={
                                "file_path": str(tmp_path / "x"),
                                "content": "x",
                            },
                        )
                    ]
                )
            else:
                yield TextChunk("handled")

    operations.agent.backend = PermissionBackend()
    with client.websocket_connect("/v1/chat") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json({"content": "write"})
        while True:
            frame = ws.receive_json()
            if frame["type"] == "permission_request":
                assert frame["data"]["timeout"] is None
                break
        ws.send_json({"action": "interrupt"})
        frames = []
        while True:
            frame = ws.receive_json()
            frames.append(frame)
            if frame["type"] == "done":
                break
    assert any(frame["type"] == "interrupted" for frame in frames)
    assert not (tmp_path / "x").exists()


def test_every_non_excluded_command_has_a_server_operation():
    from oli_bot.service.commands import COMMANDS

    from oli_bot.api.routers import config, mcp, profiles, sessions, workspace

    paths = {
        route.path
        for router in (
            operation_routes.router,
            config.router,
            mcp.router,
            profiles.router,
            sessions.router,
            workspace.router,
        )
        for route in router.routes
    }
    required = {
        "/clear": "/v1/sessions/clear",
        "/models": "/v1/model",
        "/model": "/v1/model/registry",
        "/config": "/v1/config",
        "/servers": "/v1/servers",
        "/mode": "/v1/mode",
        "/profile": "/v1/profiles",
        "/context": "/v1/status",
        "/mcp": "/v1/mcp",
        "/sessions": "/v1/sessions",
        "/workspace": "/v1/workspace",
        "/offline": "/v1/offline",
        "/dry-run": "/v1/dry-run",
    }
    assert set(COMMANDS) - {"/help", "/home", "/voice"} == set(required)
    assert all(path in paths for path in required.values())
