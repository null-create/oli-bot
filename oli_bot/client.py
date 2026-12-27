"""Typed asynchronous client for an ``oli-server`` process.

The client is UI-independent.  A single WebSocket carries chat turns and
interactive permission/question prompts; the management commands use the
same authenticated HTTP session.  ``ClientEvent.turn_id`` is assigned locally
so a frontend can discard late frames from an interrupted turn.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Mapping, Sequence
from urllib.parse import quote

import aiohttp

JsonObject = dict[str, Any]
JsonValue = Any


class ClientError(RuntimeError):
    """Base class for client failures."""


class ClientConnectionError(ClientError):
    """The WebSocket is unavailable or closed."""


class ClientResponseError(ClientError):
    """A management endpoint returned a non-success response."""

    def __init__(self, status: int, message: str, path: str):
        super().__init__(f"HTTP {status} for {path}: {message}")
        self.status = status
        self.message = message
        self.path = path


@dataclass(frozen=True, slots=True)
class ClientEvent:
    """One typed WebSocket frame, tagged with its local turn ID."""

    type: str
    data: JsonObject = field(default_factory=dict)
    turn_id: int = 0

    @property
    def text(self) -> str:
        """Return the text/content payload used by common frame types."""
        value = self.data.get("text", self.data.get("content", ""))
        return value if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class TurnResult:
    """Collected terminal result for callers that do not need live events."""

    turn_id: int
    full_text: str
    interrupted: bool = False
    events: tuple[ClientEvent, ...] = ()


class OliClient:
    """Authenticated async client for one interactive server connection.

    The WebSocket protocol permits one active turn per connection.  ``send``
    therefore rejects a second turn until the first emits ``done``.  Event
    consumption is intentionally single-consumer; use one task for the TUI.
    Management methods may be called independently of that event consumer.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        session_id: str | None = None,
        request_timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must be an http(s) URL")
        if not token:
            raise ValueError("An API token is required")
        self.token = token
        self.session_id = session_id
        self.request_timeout = float(request_timeout)
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[ClientEvent | None] = asyncio.Queue()
        self._send_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._next_turn_id = 0
        self._active_turn_id: int | None = None
        self._closed = False
        self._events_consumed = False

    @property
    def connected(self) -> bool:
        return (
            self._ws is not None
            and not self._ws.closed
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    @property
    def active_turn_id(self) -> int | None:
        return self._active_turn_id

    @property
    def ws_url(self) -> str:
        scheme = "wss" if self.base_url.startswith("https://") else "ws"
        return f"{scheme}://{self.base_url.split('://', 1)[1]}/v1/chat"

    async def __aenter__(self) -> "OliClient":
        await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    async def connect(self) -> None:
        """Open the authenticated HTTP session and WebSocket, once."""
        if self.connected:
            return
        async with self._connect_lock:
            if self.connected:
                return
            if self._closed:
                raise ClientConnectionError("Client is closed; create a new client")
            timeout = aiohttp.ClientTimeout(total=self.request_timeout)
            session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=timeout,
                trust_env=False,
            )
            try:
                ws = await session.ws_connect(
                    self.ws_url,
                    heartbeat=30,
                    max_msg_size=64 * 1024 * 1024,
                    timeout=aiohttp.ClientWSTimeout(ws_receive=None, ws_close=10),
                )
            except Exception as exc:
                await session.close()
                raise ClientConnectionError(
                    f"Could not connect to {self.ws_url}: {exc}"
                ) from exc
            self._session = session
            self._ws = ws
            self._reader_task = asyncio.create_task(
                self._read_frames(), name="oli-client-websocket-reader"
            )
            try:
                connected = await asyncio.wait_for(
                    self._queue.get(), timeout=self.request_timeout
                )
            except asyncio.TimeoutError as exc:
                await self.close()
                raise ClientConnectionError(
                    "Timed out waiting for the server connected frame"
                ) from exc
            if connected is None or connected.type != "connected":
                await self.close()
                raise ClientConnectionError("Server did not send a connected frame")

    async def close(self) -> None:
        """Close the socket and HTTP session; safe to call more than once."""
        self._closed = True
        task = self._reader_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        ws, self._ws = self._ws, None
        if ws is not None and not ws.closed:
            await ws.close()
        if task is not None and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)
        session, self._session = self._session, None
        if session is not None and not session.closed:
            await session.close()
        self._reader_task = None
        self._active_turn_id = None
        await self._queue.put(None)

    async def _read_frames(self) -> None:
        turn_id = 0
        control_types = {
            "connected",
            "cleared",
            "loaded",
            "permission_request",
            "question_request",
        }
        try:
            assert self._ws is not None
            async for message in self._ws:
                if message.type == aiohttp.WSMsgType.TEXT:
                    try:
                        raw = json.loads(message.data)
                        if not isinstance(raw, dict) or not isinstance(
                            raw.get("type"), str
                        ):
                            raise ValueError("Expected a frame object with a type")
                        data = raw.get("data") or {}
                        if not isinstance(data, dict):
                            data = {"value": data}
                        frame_type = raw["type"]
                    except (json.JSONDecodeError, ValueError) as exc:
                        await self._queue.put(
                            ClientEvent("error", {"message": str(exc)}, turn_id)
                        )
                        continue
                    if frame_type in control_types:
                        event_turn_id = 0
                    else:
                        # Keep the local ID sticky until root done. Inner
                        # sub-agent done frames carry task_id and must not end
                        # the root turn or cause later frames to use turn 0.
                        turn_id = self._active_turn_id or turn_id
                        event_turn_id = turn_id
                    event = ClientEvent(frame_type, data, event_turn_id)
                    await self._queue.put(event)
                    if frame_type == "done" and not data.get("task_id"):
                        if self._active_turn_id == turn_id:
                            self._active_turn_id = None
                elif message.type == aiohttp.WSMsgType.ERROR:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._queue.put(
                ClientEvent(
                    "error",
                    {"message": f"WebSocket read failed: {exc}"},
                    self._active_turn_id or turn_id,
                )
            )
        finally:
            if not self._closed and self._active_turn_id is not None:
                interrupted_id = self._active_turn_id
                await self._queue.put(
                    ClientEvent(
                        "error",
                        {"message": "WebSocket disconnected during the turn"},
                        interrupted_id,
                    )
                )
                await self._queue.put(
                    ClientEvent(
                        "done",
                        {"full_text": "", "interrupted": True},
                        interrupted_id,
                    )
                )
                self._active_turn_id = None
            await self._queue.put(None)

    async def events(self) -> AsyncIterator[ClientEvent]:
        """Yield frames in wire order until the connection closes.

        Only one consumer is supported because frames cannot be replayed to a
        second consumer without changing their ordering semantics.
        """
        if self._events_consumed:
            raise ClientError("events() already has a consumer")
        self._events_consumed = True
        try:
            await self.connect()
            while True:
                event = await self._queue.get()
                if event is None:
                    break
                yield event
        finally:
            self._events_consumed = False

    async def _send_json(self, payload: JsonObject) -> None:
        await self.connect()
        if not self.connected or self._ws is None:
            raise ClientConnectionError("WebSocket is not connected")
        try:
            await self._ws.send_json(payload)
        except Exception as exc:
            raise ClientConnectionError(
                f"Failed to send WebSocket action: {exc}"
            ) from exc

    async def send(
        self,
        content: str,
        *,
        session_id: str | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
    ) -> int:
        """Start one turn and return its local ID for event demultiplexing."""
        if not content.strip() and not attachments:
            raise ValueError("A turn requires text or attachments")
        async with self._send_lock:
            await self.connect()
            if self._active_turn_id is not None:
                raise ClientError(
                    f"Turn {self._active_turn_id} is active; interrupt it first"
                )
            self._next_turn_id += 1
            turn_id = self._next_turn_id
            payload: JsonObject = {"content": content}
            selected_session = session_id or self.session_id
            if selected_session:
                payload["session_id"] = selected_session
            if attachments:
                payload["attachments"] = [dict(item) for item in attachments]
            self._active_turn_id = turn_id
            try:
                await self._send_json(payload)
            except Exception:
                self._active_turn_id = None
                raise
            return turn_id

    async def interrupt(self) -> None:
        await self._send_json({"action": "interrupt"})

    async def clear(self, *, session_id: str | None = None) -> None:
        payload: JsonObject = {"action": "clear"}
        selected_session = session_id or self.session_id
        if selected_session:
            payload["session_id"] = selected_session
        await self._send_json(payload)

    async def load(self, session_id: str) -> None:
        """Replace socket history from a saved session without erasing it."""
        await self._send_json({"action": "load", "session_id": session_id})

    async def respond_permission(self, request_id: str, decision: str) -> None:
        if decision not in ("once", "session", "deny"):
            raise ValueError("decision must be 'once', 'session', or 'deny'")
        await self._send_json(
            {
                "action": "permission_response",
                "id": request_id,
                "decision": decision,
            }
        )

    async def respond_question(self, request_id: str, answers: Any) -> None:
        if not isinstance(answers, (str, dict, list)) and answers is not None:
            raise TypeError("answers must be a string, object, array, or null")
        await self._send_json(
            {"action": "question_response", "id": request_id, "answers": answers}
        )

    async def collect(self, turn_id: int) -> TurnResult:
        """Collect one turn's events; intended for non-interactive callers."""
        collected: list[ClientEvent] = []
        async for event in self.events():
            if event.turn_id != turn_id:
                continue
            collected.append(event)
            if event.type == "done":
                return TurnResult(
                    turn_id,
                    str(event.data.get("full_text", "")),
                    bool(event.data.get("interrupted", False)),
                    tuple(collected),
                )
        raise ClientConnectionError(
            f"Connection closed before turn {turn_id} completed"
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> JsonValue:
        await self.connect()
        if self._session is None:
            raise ClientConnectionError("HTTP session is not connected")
        try:
            headers = (
                {"X-Oli-Session-ID": self.session_id}
                if self.session_id and method in {"POST", "PUT", "PATCH", "DELETE"}
                else None
            )
            async with self._session.request(
                method,
                f"{self.base_url}{path}",
                json=dict(body) if body is not None else None,
                params=dict(params) if params else None,
                headers=headers,
            ) as response:
                text = await response.text()
                if not 200 <= response.status < 300:
                    message = text
                    try:
                        payload = json.loads(text)
                        detail = payload.get("detail") or payload.get("error", {})
                        if isinstance(detail, dict):
                            detail = detail.get("message") or detail.get("detail")
                        if detail:
                            message = str(detail)
                    except (json.JSONDecodeError, AttributeError):
                        pass
                    raise ClientResponseError(response.status, message, path)
                if not text:
                    return None
                return json.loads(text)
        except ClientResponseError:
            raise
        except (aiohttp.ClientError, json.JSONDecodeError) as exc:
            raise ClientConnectionError(
                f"Request {method} {path} failed: {exc}"
            ) from exc

    async def status(self, *, session_id: str | None = None) -> JsonObject:
        params = {"session_id": session_id} if session_id else None
        return await self._request("GET", "/v1/status", params=params)

    async def set_mode(self, mode: str) -> JsonObject:
        return await self._request("PUT", "/v1/mode", body={"mode": mode})

    async def list_available_models(self) -> list[str]:
        result = await self._request("GET", "/v1/model/available")
        return list(result["models"])

    async def set_model(self, model: str) -> JsonObject:
        return await self._request("PUT", "/v1/model", body={"model": model})

    async def set_model_tier(self, tier: str) -> JsonObject:
        return await self._request("PUT", "/v1/model/tier", body={"tier": tier})

    async def set_tier_model(self, tier: str, model: str) -> JsonObject:
        return await self._request(
            "PUT", f"/v1/model/tier/{quote(tier, safe='')}", body={"model": model}
        )

    async def list_models(self) -> JsonObject:
        return await self._request("GET", "/v1/model/registry")

    async def add_model(
        self, name: str, actual: str | None = None, tier: str | None = None
    ) -> JsonObject:
        return await self._request(
            "POST",
            "/v1/model/registry",
            body={"name": name, "actual": actual, "tier": tier},
        )

    async def remove_model(self, name: str) -> JsonObject:
        return await self._request(
            "DELETE", f"/v1/model/registry/{quote(name, safe='')}"
        )

    async def list_servers(self) -> list[JsonObject]:
        result = await self._request("GET", "/v1/servers")
        return list(result["servers"])

    async def add_server(self, name: str, url: str) -> list[JsonObject]:
        result = await self._request(
            "POST", "/v1/servers", body={"name": name, "url": url}
        )
        return list(result["servers"])

    async def remove_server(self, name: str) -> list[JsonObject]:
        result = await self._request("DELETE", f"/v1/servers/{quote(name, safe='')}")
        return list(result["servers"])

    async def switch_server(self, name: str) -> JsonObject:
        return await self._request("PUT", f"/v1/servers/{quote(name, safe='')}/switch")

    async def set_default_server(self, name: str) -> JsonObject:
        return await self._request("PUT", f"/v1/servers/{quote(name, safe='')}/default")

    async def set_server_model(self, name: str, model: str) -> list[JsonObject]:
        result = await self._request(
            "PUT",
            f"/v1/servers/{quote(name, safe='')}/model",
            body={"model": model},
        )
        return list(result["servers"])

    async def set_offline(self, enabled: bool | None = None) -> JsonObject:
        body = None if enabled is None else {"enabled": enabled}
        return await self._request("PUT", "/v1/offline", body=body)

    async def set_dry_run(self, enabled: bool | None = None) -> JsonObject:
        body = None if enabled is None else {"enabled": enabled}
        return await self._request("PUT", "/v1/dry-run", body=body)

    async def verify_offline(self) -> JsonObject:
        return await self._request("GET", "/v1/offline/verify")

    async def get_config(self) -> JsonObject:
        return await self._request("GET", "/v1/config")

    async def update_config(self, values: Mapping[str, Any]) -> JsonObject:
        return await self._request("PUT", "/v1/config", body=values)

    async def list_profiles(self) -> list[JsonObject]:
        return await self._request("GET", "/v1/profiles")

    async def load_profile(self, name: str) -> JsonObject:
        return await self._request("PUT", f"/v1/profiles/{quote(name, safe='')}")

    async def create_profile(self, name: str) -> JsonObject:
        return await self._request("POST", "/v1/profiles", body={"name": name})

    async def allow_profile_mcp(self, profile: str, server: str) -> JsonObject:
        return await self._request(
            "PUT",
            f"/v1/profiles/{quote(profile, safe='')}/mcp/{quote(server, safe='')}",
        )

    async def list_sessions(self) -> list[JsonObject]:
        result = await self._request("GET", "/v1/sessions")
        return list(result["sessions"])

    async def create_session(self) -> JsonObject:
        return await self._request("POST", "/v1/sessions")

    async def get_session(self, session_id: str) -> JsonObject:
        return await self._request("GET", f"/v1/sessions/{quote(session_id, safe='')}")

    async def switch_session(self, session_id: str) -> JsonObject:
        return await self._request(
            "PUT", f"/v1/sessions/{quote(session_id, safe='')}/switch"
        )

    async def rename_session(self, session_id: str, name: str) -> JsonObject:
        return await self._request(
            "PUT",
            f"/v1/sessions/{quote(session_id, safe='')}",
            body={"name": name},
        )

    async def delete_session(self, session_id: str) -> JsonObject:
        return await self._request(
            "DELETE", f"/v1/sessions/{quote(session_id, safe='')}"
        )

    async def clear_saved_session(self, session_id: str | None = None) -> JsonObject:
        params = {"session_id": session_id} if session_id else None
        return await self._request("POST", "/v1/sessions/clear", params=params)

    async def resume_last_session(self) -> JsonObject:
        return await self._request("POST", "/v1/sessions/resume-last")

    async def purge_sessions(self, server: str | None = None) -> JsonObject:
        body = None if server is None else {"server": server}
        return await self._request("POST", "/v1/sessions/purge", body=body)

    async def list_mcp(self) -> list[JsonObject]:
        return await self._request("GET", "/v1/mcp")

    async def add_mcp(self, config: Mapping[str, Any] | Any) -> list[JsonObject]:
        return await self._request("POST", "/v1/mcp", body=_config_dict(config))

    async def update_mcp(
        self, name: str, config: Mapping[str, Any] | Any
    ) -> list[JsonObject]:
        return await self._request(
            "PUT", f"/v1/mcp/{quote(name, safe='')}", body=_config_dict(config)
        )

    async def remove_mcp(self, name: str) -> list[JsonObject]:
        return await self._request("DELETE", f"/v1/mcp/{quote(name, safe='')}")

    async def get_workspace(self) -> JsonObject:
        return await self._request("GET", "/v1/workspace")

    async def set_workspace(
        self, path: str, permission: str | None = None
    ) -> JsonObject:
        return await self._request(
            "PUT", "/v1/workspace", body={"path": path, "permission": permission}
        )

    async def unset_workspace(self) -> JsonObject:
        return await self._request("DELETE", "/v1/workspace")


def _config_dict(config: Mapping[str, Any] | Any) -> JsonObject:
    if dataclasses.is_dataclass(config):
        return dataclasses.asdict(config)
    if isinstance(config, Mapping):
        return dict(config)
    raise TypeError("MCP config must be a mapping or dataclass")


# Short alias for frontends that prefer ``Client``.
Client = OliClient

__all__ = [
    "Client",
    "ClientConnectionError",
    "ClientError",
    "ClientEvent",
    "ClientResponseError",
    "OliClient",
    "TurnResult",
]
