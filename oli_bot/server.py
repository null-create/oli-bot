"""Lifecycle management for a private, loopback-only ``oli-server`` child."""

from __future__ import annotations

import atexit
import asyncio
import os
import secrets
import signal
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

import aiohttp

from .client import OliClient


class ServerError(RuntimeError):
    """Base class for private-server lifecycle failures."""


class ServerStartupError(ServerError):
    """The child exited or did not become healthy before the deadline."""


class ServerNotRunningError(ServerError):
    """An operation requires a running private server."""


def free_loopback_port() -> int:
    """Ask the OS for an unused loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class PrivateServer:
    """Own an API server subprocess and its complete process tree.

    ``offline`` is tri-state: ``True`` forwards ``--offline``, ``False``
    forwards ``--no-offline``, and ``None`` leaves the saved setting alone.
    The bearer token is generated locally and passed only in the child
    environment, never in its command line.
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        url: str | None = None,
        profile: str | None = None,
        dry_run: bool = False,
        offline: bool | None = None,
        use_pool: bool = False,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        log_path: str | os.PathLike[str] | None = None,
        port: int | None = None,
        startup_timeout: float = 30.0,
        shutdown_timeout: float = 5.0,
        python_executable: str | None = None,
    ) -> None:
        self.model = model
        self.url = url
        self.profile = profile
        self.dry_run = bool(dry_run)
        self.offline = offline
        self.use_pool = bool(use_pool)
        self.cwd = Path(cwd) if cwd is not None else None
        self._env = dict(env) if env is not None else None
        self.log_path = (
            Path(log_path)
            if log_path is not None
            else Path.home() / ".config" / "oli" / "logs" / "private-server.log"
        )
        self.port = port if port is not None else free_loopback_port()
        self.token = secrets.token_urlsafe(32)
        self.startup_timeout = float(startup_timeout)
        self.shutdown_timeout = float(shutdown_timeout)
        self.python_executable = python_executable or sys.executable
        self._process: asyncio.subprocess.Process | None = None
        self._log_handle: Any = None
        self._watch_task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._stopping = False
        self._atexit_registered = False

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        return self._process

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def build_command(self) -> list[str]:
        """Return the child argv; deliberately contains no bearer token."""
        command = [
            self.python_executable,
            "-m",
            "oli_bot.api",
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
        ]
        options: list[tuple[str, Any]] = [
            ("--model", self.model),
            ("--url", self.url),
            ("--profile", self.profile),
        ]
        for flag, value in options:
            if value is not None:
                command.extend((flag, str(value)))
        if self.dry_run:
            command.append("--dry-run")
        if self.offline is not None:
            command.append("--offline" if self.offline else "--no-offline")
        if self.use_pool:
            command.append("--use-pool")
        return command

    def child_env(self) -> dict[str, str]:
        env = dict(os.environ if self._env is None else self._env)
        env.update(
            {
                "OLI_API_TOKEN": self.token,
                "OLI_API_HOST": "127.0.0.1",
                "OLI_API_PORT": str(self.port),
                "PYTHONUNBUFFERED": "1",
            }
        )
        return env

    def client(self, *, session_id: str | None = None) -> OliClient:
        if not self.running:
            raise ServerNotRunningError("Private server is not running")
        return OliClient(self.base_url, self.token, session_id=session_id)

    async def __aenter__(self) -> "PrivateServer":
        await self.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.stop()

    async def start(self) -> None:
        """Start the child and wait until ``GET /health`` succeeds."""
        async with self._lifecycle_lock:
            if self.running:
                return
            if self._process is not None:
                # Close the previous log/atexit registration before restart.
                await self._stop_locked()
            self._stopping = False
            self.cwd = self.cwd or Path.cwd()
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handle = self.log_path.open("ab", buffering=0)
            kwargs: dict[str, Any] = {}
            if os.name == "posix":
                kwargs["start_new_session"] = True
            elif os.name == "nt" and hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *self.build_command(),
                    cwd=str(self.cwd),
                    env=self.child_env(),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=self._log_handle,
                    stderr=asyncio.subprocess.STDOUT,
                    **kwargs,
                )
                atexit.register(self._atexit_stop)
                self._atexit_registered = True
                await self._wait_until_healthy()
            except BaseException as exc:
                await self._stop_locked()
                if isinstance(exc, ServerStartupError):
                    raise
                if isinstance(exc, Exception):
                    raise ServerStartupError(
                        f"Failed to start oli-server: {exc}. {self._log_tail()}"
                    ) from exc
                raise
            self._watch_task = asyncio.create_task(
                self._watch_child(), name="oli-private-server-watch"
            )

    async def _wait_until_healthy(self) -> None:
        assert self._process is not None
        deadline = asyncio.get_running_loop().time() + self.startup_timeout
        last_error = "no health response"
        timeout = aiohttp.ClientTimeout(total=1.0)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            while True:
                if self._process.returncode is not None:
                    raise ServerStartupError(
                        f"oli-server exited during startup with code "
                        f"{self._process.returncode}. {self._log_tail()}"
                    )
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise ServerStartupError(
                        f"oli-server did not become healthy within "
                        f"{self.startup_timeout:.1f}s ({last_error}). "
                        f"{self._log_tail()}"
                    )
                try:
                    request_timeout = aiohttp.ClientTimeout(
                        total=max(0.01, min(1.0, remaining))
                    )
                    async with session.get(
                        f"{self.base_url}/health", timeout=request_timeout
                    ) as response:
                        payload = await response.json()
                        if response.status == 200 and payload.get("status") == "ok":
                            if self._process.returncode is not None:
                                raise ServerStartupError(
                                    "oli-server exited during startup with code "
                                    f"{self._process.returncode}. {self._log_tail()}"
                                )
                            return
                        last_error = f"HTTP {response.status}: {payload}"
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                    last_error = str(exc) or type(exc).__name__
                await asyncio.sleep(min(0.1, max(0.0, remaining)))

    def _log_tail(self, limit: int = 4000) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
            tail = text[-limit:].strip()
            return f"Log tail ({self.log_path}):\n{tail}" if tail else "Log is empty."
        except OSError as exc:
            return f"Could not read log {self.log_path}: {exc}"

    async def _watch_child(self) -> None:
        process = self._process
        if process is None:
            return
        await process.wait()
        if not self._stopping:
            # The group leader can crash while MCP children remain alive.
            self._signal_group(signal.SIGKILL, force=True)

    async def stop(self) -> None:
        """Stop the child and descendants; safe after failure or repeated calls."""
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self._stopping = True
        watcher = self._watch_task
        self._watch_task = None
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        process = self._process
        if process is not None and process.returncode is None:
            self._signal_group(signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), self.shutdown_timeout)
            except asyncio.TimeoutError:
                self._signal_group(signal.SIGKILL, force=True)
                await process.wait()
        elif process is not None and os.name == "posix":
            # Reap any descendants if the group leader already crashed.
            self._signal_group(signal.SIGKILL, force=True)
        if self._atexit_registered:
            atexit.unregister(self._atexit_stop)
            self._atexit_registered = False
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    def _signal_group(self, sig: int, *, force: bool = False) -> None:
        process = self._process
        if process is None:
            return
        if os.name == "posix":
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass
            return
        if os.name == "nt":
            command = ["taskkill", "/PID", str(process.pid), "/T"]
            if force or sig == signal.SIGKILL:
                command.append("/F")
            try:
                subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                if force:
                    process.kill()
                else:
                    process.terminate()
            return
        if force:
            process.kill()
        else:
            process.terminate()

    def _atexit_stop(self) -> None:
        """Last-resort synchronous cleanup if the parent interpreter exits."""
        process = self._process
        if process is not None and process.returncode is None:
            self._signal_group(signal.SIGKILL, force=True)
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None


# Concise public alias for frontends.
Server = PrivateServer

__all__ = [
    "PrivateServer",
    "Server",
    "ServerError",
    "ServerNotRunningError",
    "ServerStartupError",
    "free_loopback_port",
]
