"""Real Textual app + private server + mock model integration."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from oli_bot.chat import OliBot
from oli_bot.screens import PermissionScreen
from oli_bot.settings import SettingsManager

from .conftest import WireMockServer, cc, tool_delta
from .test_private_server import _isolated_env, _wait_for_exit


async def _wait_until(predicate, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was not met before timeout")


def _settings(home: Path, mock: WireMockServer) -> None:
    manager = SettingsManager(home / ".config" / "oli")
    settings = manager.load()
    settings["backend"] = "openai"
    settings["openai"]["base_url"] = f"{mock.base_url}/v1"
    settings["openai"]["api_key"] = "test-key"
    settings["openai"]["large_model"] = "mocked"
    settings["openai"]["small_model"] = "mocked"
    settings["api_server"]["profile"] = "default"
    settings["model_params"]["offline_mode"] = False
    manager.save(settings)


@pytest.mark.process
@pytest.mark.asyncio
async def test_tui_streams_commands_and_interrupts_with_private_server(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    mock = WireMockServer(route_prefix="/v1")
    _settings(home, mock)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    for key in list(os.environ):
        if key.startswith("OLI_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(workspace)

    mock.script(
        (
            "stream",
            [
                cc(content="Hello "),
                cc(content="TUI"),
                cc(finish="stop", usage={"prompt_tokens": 3, "completion_tokens": 2}),
            ],
        )
    )
    app = OliBot(
        model="mocked",
        base_url=f"{mock.base_url}/v1",
        profile="default",
        offline=False,
    )
    server_pid = None
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _wait_until(lambda: app._startup_complete)
            server_pid = app.server.pid
            assert app.client is not None
            assert app.current_session_id
            assert app.status["model"] == "mocked"

            app._handle_user_message("Say hello")
            await _wait_until(
                lambda: not app._response_active()
                and any(
                    message.role == "assistant" and message.content == "Hello TUI"
                    for message in app.messages
                )
            )
            await pilot.pause()
            assert mock.calls
            assert app.total_tokens == 5

            old_session = app.current_session_id
            await app._sessions_new()
            new_session = app.current_session_id
            assert new_session != old_session
            assert app.client.session_id == new_session
            created = await app.client.get_session(new_session)
            assert [m["role"] for m in created["messages"]] == ["system"]

            await app._sessions_delete(new_session)
            replacement = app.current_session_id
            assert replacement not in (old_session, new_session)
            deleted_replacement = await app.client.get_session(replacement)
            assert [m["role"] for m in deleted_replacement["messages"]] == ["system"]
            await app._sessions_switch(old_session)
            await app._sessions_switch(replacement)

            mock.script(
                (
                    "stream",
                    [
                        cc(content="Second"),
                        cc(
                            finish="stop",
                            usage={"prompt_tokens": 1, "completion_tokens": 1},
                        ),
                    ],
                )
            )
            app._handle_user_message("second session")
            await _wait_until(lambda: not app._response_active())
            await app._sessions_switch(old_session)
            assert app.current_session_id == old_session
            assert [m.content for m in app.messages if m.role == "user"] == [
                "Say hello"
            ]

            mock.script(
                (
                    "stream",
                    [
                        cc(content="Resumed"),
                        cc(
                            finish="stop",
                            usage={"prompt_tokens": 1, "completion_tokens": 1},
                        ),
                    ],
                )
            )
            app._handle_user_message("after switch")
            await _wait_until(lambda: not app._response_active())
            raw = await app.client.get_session(old_session)
            assert [m["content"] for m in raw["messages"] if m["role"] == "user"] == [
                "Say hello",
                "after switch",
            ]
            other = await app.client.get_session(replacement)
            assert [m["content"] for m in other["messages"] if m["role"] == "user"] == [
                "second session"
            ]

            await app._handle_offline()
            assert app.status["offline"] is True
            await app._handle_offline()
            assert app.status["offline"] is False

            # A write tool blocks on the real permission modal. Ctrl+I must
            # dismiss it, cancel the server turn, and restore the prompt.
            mock.script(
                (
                    "stream",
                    [
                        cc(
                            delta={
                                "tool_calls": [
                                    tool_delta(
                                        0,
                                        tc_id="call-write",
                                        name="builtin__write_file",
                                        args='{"file_path":"should-not-exist.txt","content":"x"}',
                                    )
                                ]
                            }
                        ),
                        cc(finish="tool_calls"),
                    ],
                )
            )
            app._handle_user_message("write a file")
            try:
                await _wait_until(lambda: isinstance(app.screen, PermissionScreen), 5)
            except AssertionError:
                raise AssertionError(
                    f"no permission prompt: active={app._response_active()} "
                    f"client_turn={app._active_client_turn} turns={list(app._turns)} "
                    f"outgoing={app._outgoing.qsize()} worker={app._client_worker} "
                    f"messages={[(m.role, m.content) for m in app.messages]} "
                    f"mock_calls={len(mock.calls)} screen={app.screen}"
                )
            app.action_interrupt()
            await _wait_until(lambda: not app._response_active())
            await pilot.pause()
            assert app.query_one("#chat-input").value == "write a file"
            assert not (workspace / "should-not-exist.txt").exists()
    finally:
        if app.server is not None:
            await app.server.stop()
        mock.stop()

    if server_pid is not None:
        await _wait_for_exit(server_pid)


@pytest.mark.process
@pytest.mark.asyncio
async def test_tui_resume_loads_socket_history_and_home_preserves_it(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    mock = WireMockServer(route_prefix="/v1")
    _settings(home, mock)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    for key in list(os.environ):
        if key.startswith("OLI_"):
            monkeypatch.delenv(key, raising=False)

    first = OliBot(model="mocked", base_url=f"{mock.base_url}/v1", profile="default")
    session_id = ""
    try:
        mock.script(
            (
                "stream",
                [
                    cc(content="Saved"),
                    cc(
                        finish="stop",
                        usage={"prompt_tokens": 1, "completion_tokens": 1},
                    ),
                ],
            )
        )
        async with first.run_test(size=(100, 30)):
            await _wait_until(lambda: first._startup_complete)
            session_id = first.current_session_id
            first._handle_user_message("persist me")
            await _wait_until(lambda: not first._response_active())
    finally:
        if first.server is not None:
            await first.server.stop()

    resumed = OliBot(
        model="mocked",
        base_url=f"{mock.base_url}/v1",
        profile="default",
        load_session=session_id,
    )
    try:
        async with resumed.run_test(size=(100, 30)):
            await _wait_until(lambda: resumed._startup_complete)
            assert resumed.current_session_id == session_id
            assert [m.content for m in resumed.messages if m.role == "user"] == [
                "persist me"
            ]
            message_count = len(resumed.messages)
            total_tokens = resumed.total_tokens
            await resumed.go_home()
            assert len(resumed.messages) == message_count
            assert resumed.total_tokens == total_tokens

            mock.script(
                (
                    "stream",
                    [
                        cc(content="Continued"),
                        cc(
                            finish="stop",
                            usage={"prompt_tokens": 1, "completion_tokens": 1},
                        ),
                    ],
                )
            )
            resumed._handle_user_message("next")
            await _wait_until(lambda: not resumed._response_active())
            raw = await resumed.client.get_session(session_id)
            assert [m["content"] for m in raw["messages"] if m["role"] == "user"] == [
                "persist me",
                "next",
            ]
    finally:
        if resumed.server is not None:
            await resumed.server.stop()
        mock.stop()


@pytest.mark.process
@pytest.mark.asyncio
async def test_tui_reports_server_crash_and_recovers(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    mock = WireMockServer(route_prefix="/v1")
    _settings(home, mock)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    for key in list(os.environ):
        if key.startswith("OLI_"):
            monkeypatch.delenv(key, raising=False)

    app = OliBot(model="mocked", base_url=f"{mock.base_url}/v1", profile="default")
    try:
        async with app.run_test(size=(100, 30)):
            await _wait_until(lambda: app._startup_complete)
            first_pid = app.server.pid
            app.server.process.kill()
            await _wait_for_exit(first_pid)
            await _wait_until(lambda: app.server.pid not in (None, first_pid), 30)
            await _wait_until(lambda: app.client is not None and app.client.connected)
            assert app._startup_complete
    finally:
        if app.server is not None:
            await app.server.stop()
        mock.stop()
