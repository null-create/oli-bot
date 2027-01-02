"""Real private-server process, typed client, mock backend, and cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from oli_bot.server import PrivateServer, ServerStartupError
from oli_bot.settings import SettingsManager

from .conftest import WireMockServer, cc, tool_delta

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_env(home: Path) -> dict[str, str]:
    import site

    env = {
        key: value for key, value in os.environ.items() if not key.startswith("OLI_")
    }
    # Preserve access to dependencies installed for this interpreter even though
    # HOME points at an isolated temp dir (which hides the real user site).
    site_paths: list[str] = []
    try:
        site_paths.extend(site.getsitepackages())
    except Exception:
        pass
    try:
        site_paths.append(site.getusersitepackages())
    except Exception:
        pass
    pythonpath = os.pathsep.join([str(REPO_ROOT), *[p for p in site_paths if p]])
    env.update(
        {
            "HOME": str(home),
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": pythonpath,
            # The settings file deliberately wins over these values. CLI flags
            # must still select the mock URL/model below.
            "OLI_OPENAI_BASE_URL": "http://127.0.0.1:1/from-env",
            "OLI_OPENAI_MODEL": "from-env",
            "OLI_OPENAI_API_KEY": "test-key",
        }
    )
    return env


def _write_conflicting_settings(home: Path) -> None:
    manager = SettingsManager(home / ".config" / "oli")
    settings = manager.load()
    settings["backend"] = "openai"
    settings["openai"]["base_url"] = "http://127.0.0.1:1/from-settings"
    settings["openai"]["large_model"] = "from-settings"
    settings["openai"]["small_model"] = "from-settings-small"
    settings["api_server"]["profile"] = "missing-saved-profile"
    settings["model_params"]["offline_mode"] = True
    settings["model_params"]["dry_run"] = False
    manager.save(settings)
    (home / ".config" / "oli" / "hosts.json").write_text(
        json.dumps(
            {
                "hosts": [
                    {
                        "name": "saved-host",
                        "url": "http://127.0.0.1:1/from-hosts",
                        "active": True,
                        "default_model": "from-hosts",
                        "large_model": "from-hosts",
                        "small_model": "from-hosts-small",
                        "registered_models": {},
                    }
                ]
            }
        )
    )


def _write_mcp_child(home: Path, tmp_path: Path) -> Path:
    pid_path = tmp_path / "mcp-child.pid"
    script = tmp_path / "mcp_child.py"
    script.write_text(
        "import asyncio, os\n"
        "from pathlib import Path\n"
        "from mcp.server.mcpserver import MCPServer\n"
        f"Path({str(pid_path)!r}).write_text(str(os.getpid()))\n"
        "server = MCPServer(name='private-server-test')\n"
        "@server.tool()\n"
        "def ping() -> str:\n"
        "    return 'pong'\n"
        "asyncio.run(server.run_stdio_async())\n"
    )
    config = home / ".config" / "oli" / "mcp_servers.json"
    config.write_text(
        json.dumps(
            [
                {
                    "name": "child",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(script)],
                    "env": {},
                    "url": "",
                    "api_token": None,
                }
            ]
        )
    )
    return pid_path


def _pid_running(pid: int) -> bool:
    """Treat zombies as reaped for orphan assertions on POSIX."""
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            return stat.read_text().split()[2] != "Z"
        except (OSError, IndexError):
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _wait_for_pid(path: Path, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        await asyncio.sleep(0.05)
    raise AssertionError(f"MCP child did not write {path}")


async def _wait_for_exit(pid: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_running(pid):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"Process {pid} is still running")


@pytest.mark.asyncio
async def test_private_server_reports_spawn_failure(tmp_path):
    server = PrivateServer(
        python_executable=str(tmp_path / "missing-python"),
        cwd=tmp_path,
        env=_isolated_env(tmp_path),
        log_path=tmp_path / "failed-server.log",
        startup_timeout=1,
    )
    with pytest.raises(ServerStartupError, match="Failed to start oli-server"):
        await server.start()
    assert not server.running
    assert server.process is None or server.process.returncode is not None
    await server.stop()


@pytest.mark.process
@pytest.mark.asyncio
async def test_private_server_runs_turn_and_leaves_no_orphans(tmp_path):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    _write_conflicting_settings(home)
    mcp_pid_path = _write_mcp_child(home, tmp_path)
    mock = WireMockServer(route_prefix="/v1")
    mock.script(
        (
            "stream",
            [
                cc(content="Hello "),
                cc(content="private server"),
                cc(finish="stop", usage={"prompt_tokens": 3, "completion_tokens": 2}),
            ],
        )
    )
    log_path = tmp_path / "private-server.log"
    server = PrivateServer(
        model="flag-model",
        url=f"{mock.base_url}/v1",
        profile="default",
        dry_run=True,
        offline=False,
        use_pool=False,
        cwd=workspace,
        env=_isolated_env(home),
        log_path=log_path,
        startup_timeout=30,
        shutdown_timeout=5,
    )
    server_pid = None
    mcp_pid = None
    try:
        async with server:
            server_pid = server.pid
            assert server_pid is not None
            assert server.token not in server.build_command()
            assert log_path.exists()
            async with server.client() as client:
                status = await client.status()
                assert status["model"] == "flag-model"
                assert status["base_url"] == f"{mock.base_url}/v1"
                assert status["profile"] == "default"
                assert status["dry_run"] is True
                assert status["offline"] is False
                assert Path(status["workspace"]) == workspace

                turn_id = await client.send("Say hello")
                events = []
                async for event in client.events():
                    if event.turn_id != turn_id:
                        continue
                    events.append(event)
                    if event.type == "done":
                        break
                assert (
                    "".join(
                        event.text for event in events if event.type == "text_chunk"
                    )
                    == "Hello private server"
                )
                assert events[-1].data["full_text"] == "Hello private server"
                assert client.active_turn_id is None
                assert mock.calls
                assert mock.calls[0]["model"] == "flag-model"

                mcp_pid = await _wait_for_pid(mcp_pid_path)
                assert _pid_running(mcp_pid)

                # Typed management methods share the authenticated session.
                assert await client.list_available_models() == ["mocked"]
                created = await client.create_session()
                cleared = await client.clear_saved_session(created["id"])
                assert cleared["session_id"] == created["id"]
                assert cleared["total_tokens"] == 0
    finally:
        await server.stop()
        mock.stop()

    assert server_pid is not None
    await _wait_for_exit(server_pid)
    if mcp_pid is not None:
        await _wait_for_exit(mcp_pid)
    assert not server.running
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        assert sock.connect_ex(("127.0.0.1", server.port)) != 0


@pytest.mark.process
@pytest.mark.asyncio
async def test_mid_turn_shutdown_preserves_tool_history_and_thinking(tmp_path):
    """Shutting down while a tool round is in flight must keep the tool-call
    history and model thinking in the session file, not wipe the partial turn."""
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    mock = WireMockServer(route_prefix="/v1")
    round2_started = threading.Event()
    hold_round2 = threading.Event()
    mock.script(
        (
            "stream",
            [
                cc(delta={"reasoning_content": "thinking before glob "}),
                cc(delta={"reasoning_content": "list python files"}),
                cc(
                    delta={
                        "tool_calls": [
                            tool_delta(
                                0,
                                tc_id="call_1",
                                name="builtin__glob",
                                args='{"pattern": "*.py"}',
                            )
                        ]
                    }
                ),
                cc(finish="tool_calls"),
            ],
        ),
        (
            "stream",
            [cc(content="partial answer"), ("signal", round2_started), hold_round2],
            False,
        ),
    )
    server = PrivateServer(
        model="flag-model",
        url=f"{mock.base_url}/v1",
        profile="default",
        offline=False,
        cwd=workspace,
        env=_isolated_env(home),
        log_path=tmp_path / "private-server.log",
    )
    session_id = None
    try:
        async with server:
            async with server.client() as client:
                session_id = (await client.create_session())["id"]
                turn_id = await client.send("list files", session_id=session_id)
                async for event in client.events():
                    if event.turn_id == turn_id and event.type == "text_chunk":
                        break
                assert await asyncio.to_thread(round2_started.wait, 10)
                # Kill the server while the second model round is still open.
                await server.stop()
    finally:
        hold_round2.set()
        await server.stop()
        mock.stop()

    assert session_id is not None
    matches = list((home / ".config" / "oli" / "sessions").rglob(f"{session_id}.json"))
    assert len(matches) == 1, f"session file missing for {session_id}"
    data = json.loads(matches[0].read_text(encoding="utf-8"))
    messages = [m for m in data["messages"] if m["role"] != "system"]
    assert [m["role"] for m in messages[:3]] == ["user", "assistant", "tool"]
    assert messages[1]["tool_calls"][0]["function"]["name"] == "builtin__glob"
    assert messages[2]["tool_call_id"] == "call_1"
    activity = next((m["activity"] for m in messages if m.get("activity")), None)
    assert activity is not None
    assert "list python files" in activity["thinking"]
    assert activity["tool_calls"][0]["name"] == "builtin__glob"
