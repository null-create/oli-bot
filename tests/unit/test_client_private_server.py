"""Unit tests for the typed client, CLI overrides, and private server lifecycle."""

from __future__ import annotations

import argparse
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from oli_bot.api.__main__ import apply_cli_overrides, build_arg_parser
from oli_bot.client import ClientError, ClientEvent, OliClient
from oli_bot.config import AppConfig
from oli_bot.server import (
    PrivateServer,
    ServerNotRunningError,
    ServerStartupError,
)
from oli_bot.service.runtime import ServiceRuntime


def test_server_cli_overrides_all_private_server_flags():
    config = AppConfig(
        _env_file=None,
        api_host="10.0.0.1",
        api_port=1000,
        api_profile="saved",
        ollama_model="saved-model",
        openai_model="saved-model",
        offline_mode=True,
        dry_run=False,
        use_agent_pool=False,
    )
    args = build_arg_parser().parse_args(
        [
            "--host",
            "127.0.0.1",
            "--port",
            "2000",
            "--model",
            "flag-model",
            "--url",
            "http://flag.test/v1",
            "--profile",
            "flag-profile",
            "--dry-run",
            "--no-offline",
            "--use-pool",
        ]
    )
    apply_cli_overrides(config, args)
    assert config.api_host == "127.0.0.1"
    assert config.api_port == 2000
    assert config.openai_model == "flag-model"
    assert config.ollama_model == "flag-model"
    assert config.ollama_base_url == "http://flag.test/v1"
    assert config.api_profile == "flag-profile"
    assert config.dry_run is True
    assert config.offline_mode is False
    assert config.use_agent_pool is True


def test_absent_server_cli_flags_leave_saved_values_untouched():
    config = AppConfig(
        _env_file=None,
        api_profile="saved",
        ollama_model="saved-model",
        offline_mode=True,
        dry_run=True,
        use_agent_pool=True,
    )
    apply_cli_overrides(config, build_arg_parser().parse_args([]))
    assert config.api_profile == "saved"
    assert config.ollama_model == "saved-model"
    assert config.offline_mode is True
    assert config.dry_run is True
    assert config.use_agent_pool is True


def test_cli_overrides_accept_legacy_namespace_with_only_host_and_port():
    config = AppConfig(_env_file=None, api_profile="saved", offline_mode=True)
    args = argparse.Namespace(host="127.0.0.1", port=9000)
    apply_cli_overrides(config, args)
    assert config.api_host == "127.0.0.1"
    assert config.api_port == 9000
    assert config.api_profile == "saved"
    assert config.offline_mode is True


def test_private_server_command_forwards_flags_but_never_token(tmp_path):
    server = PrivateServer(
        model="model",
        url="http://backend.test/v1",
        profile="coder",
        dry_run=True,
        offline=False,
        use_pool=True,
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "EXISTING": "yes"},
        log_path=tmp_path / "server.log",
        port=23456,
    )
    command = server.build_command()
    assert command[:3] == [server.python_executable, "-m", "oli_bot.api"]
    for expected in (
        ["--model", "model"],
        ["--url", "http://backend.test/v1"],
        ["--profile", "coder"],
        ["--no-offline"],
        ["--dry-run"],
        ["--use-pool"],
        ["--host", "127.0.0.1"],
        ["--port", "23456"],
    ):
        assert (
            expected
            == command[
                command.index(expected[0]) : command.index(expected[0]) + len(expected)
            ]
        )
    assert server.token not in command
    assert all(server.token not in part for part in command)
    env = server.child_env()
    assert env["OLI_API_TOKEN"] == server.token
    assert env["EXISTING"] == "yes"
    assert env["OLI_API_HOST"] == "127.0.0.1"
    with pytest.raises(ServerNotRunningError):
        server.client()


def test_private_server_offline_true_and_unset_forwarding():
    enabled = PrivateServer(offline=True, port=20001)
    unset = PrivateServer(offline=None, port=20002)
    assert "--offline" in enabled.build_command()
    assert "--no-offline" not in enabled.build_command()
    assert "--offline" not in unset.build_command()
    assert "--no-offline" not in unset.build_command()


def test_explicit_runtime_url_overrides_saved_active_host():
    from oli_bot.backends.upstream_manager import UpstreamManager

    upstream = UpstreamManager(config_path=None)
    upstream.add_server("saved", "http://saved.test")
    upstream.set_default_model("saved", "saved-model")
    config = AppConfig(_env_file=None, backend="ollama", ollama_model="configured")
    with (
        patch("oli_bot.service.runtime.create_model_backend") as factory,
        patch("oli_bot.service.runtime.MCPClientManager"),
        patch("oli_bot.service.runtime.ConversationStore"),
        patch("oli_bot.service.runtime.WorkspaceManager"),
    ):
        factory.side_effect = lambda _url, _backend, model=None, **_kwargs: (
            SimpleNamespace(model=model)
        )
        runtime = ServiceRuntime(
            config,
            base_url="http://flag.test",
            model="flag-model",
            upstream_manager=upstream,
        )
    assert factory.call_args.args[0] == "http://flag.test"
    assert factory.call_args.args[2] == "flag-model"
    assert runtime.backend.model == "flag-model"


def test_client_event_is_typed_and_has_text_helper():
    event = ClientEvent("text_chunk", {"text": "hello"}, 7)
    assert event.type == "text_chunk"
    assert event.turn_id == 7
    assert event.text == "hello"
    assert ClientEvent("done", {"full_text": "ignored"}).text == ""


@pytest.mark.asyncio
async def test_client_rejects_empty_and_concurrent_turns_before_wire_send():
    client = OliClient("http://127.0.0.1:9999", "token")
    client.connect = AsyncMock()
    client._send_json = AsyncMock()
    client._active_turn_id = 4
    with pytest.raises(ValueError, match="requires text"):
        await client.send("  ")
    with pytest.raises(ClientError, match="active"):
        await client.send("hello")
    client._send_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_client_action_payloads_and_validation():
    client = OliClient("http://127.0.0.1:9999", "token", session_id="saved")
    client.connect = AsyncMock()
    client._send_json = AsyncMock()
    client._ws = SimpleNamespace(closed=False)
    client._reader_task = SimpleNamespace(done=lambda: False)

    await client.respond_permission("perm-1", "once")
    await client.respond_question("question-1", {"Continue?": "yes"})
    await client.interrupt()
    await client.clear()
    assert client._send_json.await_args_list[0].args[0] == {
        "action": "permission_response",
        "id": "perm-1",
        "decision": "once",
    }
    assert client._send_json.await_args_list[1].args[0]["answers"] == {
        "Continue?": "yes"
    }
    assert client._send_json.await_args_list[2].args[0] == {"action": "interrupt"}
    assert client._send_json.await_args_list[3].args[0] == {
        "action": "clear",
        "session_id": "saved",
    }
    with pytest.raises(ValueError):
        await client.respond_permission("perm-1", "always")
    with pytest.raises(TypeError):
        await client.respond_question("question-1", 42)


@pytest.mark.asyncio
async def test_typed_command_methods_use_expected_routes_and_bodies():
    client = OliClient("http://127.0.0.1:9999", "token")
    client._request = AsyncMock(return_value={"models": ["one"]})
    assert await client.list_available_models() == ["one"]
    client._request.assert_awaited_with("GET", "/v1/model/available")

    client._request.reset_mock()
    client._request.return_value = {"ok": True}
    await client.set_mode("plan")
    client._request.assert_awaited_with("PUT", "/v1/mode", body={"mode": "plan"})
    await client.set_workspace("/tmp/a path", "session")
    client._request.assert_awaited_with(
        "PUT",
        "/v1/workspace",
        body={"path": "/tmp/a path", "permission": "session"},
    )
    await client.switch_server("server/a")
    client._request.assert_awaited_with("PUT", "/v1/servers/server%2Fa/switch")


@pytest.mark.asyncio
async def test_private_server_start_failure_cleans_up_and_reports_log(tmp_path):
    log = tmp_path / "server.log"
    log.write_text("specific startup failure")
    process = SimpleNamespace(pid=12345, returncode=1, wait=AsyncMock(return_value=1))
    server = PrivateServer(
        cwd=tmp_path,
        env={"HOME": str(tmp_path)},
        log_path=log,
        port=23457,
        startup_timeout=0.1,
    )
    with (
        patch(
            "oli_bot.server.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ) as spawn,
        patch.object(server, "_wait_until_healthy", new=AsyncMock()) as healthy,
        patch.object(server, "_signal_group"),
    ):
        healthy.side_effect = ServerStartupError("boom")
        with pytest.raises(ServerStartupError, match="boom"):
            await server.start()
    assert spawn.await_args.kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert spawn.await_args.kwargs["stderr"] == asyncio.subprocess.STDOUT
    assert spawn.await_args.kwargs["cwd"] == str(tmp_path)
    assert spawn.await_args.kwargs["env"]["OLI_API_TOKEN"] == server.token
    assert server._log_handle is None
    assert server._atexit_registered is False


@pytest.mark.asyncio
async def test_private_server_start_cancellation_still_cleans_up(tmp_path):
    process = SimpleNamespace(pid=12346, returncode=None, wait=AsyncMock())
    server = PrivateServer(cwd=tmp_path, log_path=tmp_path / "cancel.log")
    with (
        patch(
            "oli_bot.server.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ),
        patch.object(
            server,
            "_wait_until_healthy",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        patch.object(server, "_stop_locked", new=AsyncMock()) as stop,
    ):
        with pytest.raises(asyncio.CancelledError):
            await server.start()
    stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_restart_closes_previous_log_and_atexit_registration(tmp_path):
    first = SimpleNamespace(pid=12347, returncode=0, wait=AsyncMock(return_value=0))
    second = SimpleNamespace(pid=12348, returncode=None, wait=AsyncMock())
    server = PrivateServer(cwd=tmp_path, log_path=tmp_path / "restart.log")
    server._process = first
    server._log_handle = (tmp_path / "restart.log").open("ab")
    server._atexit_registered = True

    async def watch_child():
        return None

    with (
        patch("oli_bot.server.atexit.unregister") as unregister,
        patch(
            "oli_bot.server.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=second),
        ),
        patch.object(server, "_wait_until_healthy", new=AsyncMock()),
        patch.object(server, "_watch_child", new=watch_child),
    ):
        await server.start()
    unregister.assert_called_once_with(server._atexit_stop)
    assert server._process is second
    assert server._atexit_registered is True
    await server.stop()


@pytest.mark.asyncio
async def test_reader_keeps_root_turn_id_across_inner_done_and_control_frames():
    client = OliClient("http://127.0.0.1:9999", "token")
    client._active_turn_id = 7
    frames = [
        {"type": "done", "data": {"task_id": "inner", "full_text": "safe"}},
        {"type": "text_chunk", "data": {"text": "root"}},
        {"type": "permission_request", "data": {"id": "p"}},
        {"type": "error", "data": {"message": "after prompt"}},
        {"type": "done", "data": {"full_text": "root"}},
        {"type": "text_chunk", "data": {"text": "late"}},
    ]
    messages = [
        SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(frame))
        for frame in frames
    ]

    class Socket:
        def __aiter__(self):
            return self

        async def __anext__(self):
            if not messages:
                raise StopAsyncIteration
            return messages.pop(0)

    client._ws = Socket()
    client._closed = True  # avoid synthetic disconnect events in this unit test
    await client._read_frames()
    events = []
    while not client._queue.empty():
        event = client._queue.get_nowait()
        if event is not None:
            events.append(event)

    assert [event.turn_id for event in events] == [7, 7, 0, 7, 7, 7]
    assert client.active_turn_id is None


@pytest.mark.asyncio
async def test_events_connection_failure_releases_single_consumer():
    client = OliClient("http://127.0.0.1:1", "token", request_timeout=0.05)
    client.connect = AsyncMock(side_effect=OSError("down"))
    with pytest.raises(OSError, match="down"):
        async for _ in client.events():
            pass
    assert client._events_consumed is False
