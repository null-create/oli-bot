"""Stateful WebSocket chat endpoint ``/v1/chat``."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, List, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..attachments import attachment_note, save_attachments
from ..auth import authorize_websocket, ws_subprotocol_for
from ..convert import _event_to_frame
from ..harness import _api_confirm
from ..permissions import PermissionBroker, QuestionBroker
from ...models import Message
from ..deps import get_ws_session_server
from ..session_service import (
    _load_conversation,
    _persist_session,
    _session_created_frame,
)
from ...service.turns import TurnRunner
from ...sessions import _validate_session_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ws"])


async def _run_turn(
    agent: Any,
    lock: Any,
    store: Any,
    messages: List[Message],
    requested_session: Any,
    connection_session_id: str,
    user_index: int,
    prior_tokens: int,
    prior_estimated: bool,
    confirm_callback: Callable[[str], Any],
    send: Callable[[dict], Awaitable[None]],
    server_name: str = "default",
    *,
    question_callback: Callable[[List[dict]], Any] | None = None,
    turn_state: dict | None = None,
) -> tuple[str, int, bool]:
    """Execute one turn and return session ID, total tokens, and estimate flag."""
    config = getattr(agent, "config", None)
    if config is None:
        from ...config import AppConfig

        config = AppConfig(_env_file=None)
    runner = TurnRunner(
        agent,
        messages,
        config=config,
        user_index=user_index,
        user_text=(
            messages[user_index].content if 0 <= user_index < len(messages) else ""
        ),
        prior_tokens=prior_tokens,
        prior_estimated=prior_estimated,
        store=store if requested_session else None,
        server_name=server_name,
        session_id=connection_session_id,
        persist=bool(requested_session and store is not None),
        persist_on_error=False,
        on_todo_frame=lambda data: send({"type": "todo", "data": data}),
        on_session_created=lambda new_id: send(
            _session_created_frame(store, new_id, server_name)
        ),
        # A shutdown or socket disconnect cancels the turn without the user
        # asking to roll it back: keep the checkpointed tool/thinking history.
        cancel_preserves_partial=True,
        user_interrupt_check=lambda: bool(
            turn_state and turn_state.get("user_interrupted")
        ),
    )
    done_frame: dict | None = None
    try:
        async for event in runner.stream(
            confirm_callback, question_callback, lock=lock
        ):
            frame = _event_to_frame(event)
            if frame["type"] == "done":
                # TurnRunner persists in its finally block after the Done event
                # is consumed. Hold the wire frame until that work and the final
                # todo drain finish, so clients can immediately reload session
                # state without racing the save.
                done_frame = frame
                continue
            await send(frame)
        if done_frame is not None:
            await send(done_frame)
    except asyncio.CancelledError:
        await send({"type": "interrupted", "data": {"full_text": runner.partial_text}})
        await send(
            {
                "type": "done",
                "data": {
                    "full_text": runner.partial_text,
                    "interrupted": True,
                },
            }
        )
        raise
    except Exception as exc:
        logger.exception("Agent process failed over websocket: %s", exc)
        await send({"type": "error", "data": {"message": str(exc)}})
    return runner.session_id, runner.total_tokens, runner.tokens_estimated


@router.websocket("/v1/chat")
async def websocket_chat(websocket: WebSocket) -> None:
    """Stateful WebSocket chat endpoint.

    The client may send ``{"content": ...}`` for a turn,
    ``{"action": "clear"}`` to reset the connection history, or
    ``{"action": "interrupt"}`` to cancel the in-flight turn. Permission
    prompts are delivered as ``permission_request`` frames; the client
    answers with ``{"action": "permission_response", "id": ..., "decision":
    "once"|"session"|"deny"}``. ``api_server.permission_mode = "auto"``
    restores the legacy auto-approve behaviour.

    When a ``session_id`` is included, the conversation is persisted to the
    shared ``ConversationStore`` (under ``SESSION_SERVER``) after every turn,
    mirroring the TUI's per-turn save. Missing or corrupt session files are
    recreated and the client is notified via a ``session_created`` frame.
    Runs are serialized on ``app.state.lock`` like the REST endpoints.
    """
    if not await authorize_websocket(websocket):
        return
    # Echo the token-bearing subprotocol when the token rode in on it, as
    # RFC 6455 requires the server to select one of the offered protocols.
    await websocket.accept(subprotocol=ws_subprotocol_for(websocket))
    agent = websocket.app.state.agent
    store = getattr(websocket.app.state, "session_store", None)
    lock: Any = websocket.app.state.lock
    session_locks: dict = getattr(websocket.app.state, "session_locks", None)
    if session_locks is None:
        # Older test harnesses may build ``app.state`` without this attr.
        session_locks = {}
        websocket.app.state.session_locks = session_locks

    def _session_lock(sid: str) -> asyncio.Lock:
        existing = session_locks.get(sid)
        if existing is None:
            existing = asyncio.Lock()
            session_locks[sid] = existing
        return existing

    config = getattr(websocket.app.state, "config", None) or getattr(
        agent, "config", None
    )
    permission_mode = str(
        getattr(config, "api_permission_mode", "prompt") or "prompt"
    ).lower()
    permission_timeout = float(getattr(config, "api_permission_timeout", 120.0))

    # Frames are queued and written by a dedicated task so a slow/backpressured
    # client never holds the process-wide agent lock (which _run_turn needs)
    # while bytes drain to the socket. Ordering is preserved by the FIFO.
    outbox: asyncio.Queue[dict] = asyncio.Queue()

    async def _drain_outbox() -> None:
        while True:
            frame = await outbox.get()
            try:
                await websocket.send_json(frame)
            except (WebSocketDisconnect, RuntimeError) as exc:
                logger.debug("WebSocket send failed: %s", exc)
            finally:
                outbox.task_done()

    send_task = asyncio.create_task(_drain_outbox())

    async def send(frame: dict) -> None:
        outbox.put_nowait(frame)

    broker = PermissionBroker(send, timeout=permission_timeout)
    question_broker = QuestionBroker(send)
    confirm_callback = _api_confirm if permission_mode == "auto" else broker.request
    question_callback = question_broker.request

    messages: List[Message] = []
    connection_session_id = ""
    connection_total_tokens = 0
    connection_tokens_estimated = False
    turn_task: Optional[asyncio.Task] = None
    turn_state: dict = {"user_interrupted": False}

    def _server_name() -> str:
        # Server switching is process-wide and may happen after this socket
        # connected. Resolve the namespace for every load/turn/clear instead
        # of retaining a stale value captured at connect time.
        return get_ws_session_server(websocket)

    def _turn_active() -> bool:
        return turn_task is not None and not turn_task.done()

    async def _handle_turn(data: dict) -> None:
        nonlocal connection_session_id, connection_total_tokens
        nonlocal connection_tokens_estimated, messages
        requested_session = data.get("session_id")
        # Acquire a per-session lock so concurrent WebSocket connections on
        # the same session_id serialize their load->run->save turns
        # (last-write-wins race would otherwise clobber history). Fall back
        # to a no-op lock when no session is requested.
        sess_lock = (
            _session_lock(str(requested_session))
            if requested_session
            else asyncio.Lock()
        )
        async with sess_lock:
            prior_tokens = 0
            prior_estimated = False
            if requested_session and store is not None:
                try:
                    (
                        connection_session_id,
                        messages,
                        prior_tokens,
                        prior_estimated,
                    ) = _load_conversation(
                        store, agent, str(requested_session), _server_name()
                    )
                    connection_total_tokens = prior_tokens
                    connection_tokens_estimated = prior_estimated
                    if connection_session_id != str(requested_session):
                        await send(
                            _session_created_frame(
                                store, connection_session_id, _server_name()
                            )
                        )
                except Exception as e:
                    logger.exception("Failed to load session %s", requested_session)
                    await send({"type": "error", "data": {"message": str(e)}})
                    return

            content = data.get("content")
            attachments = data.get("attachments") or []
            text = str(content) if content else ""
            user_images = None
            if attachments:
                try:
                    images, saved = save_attachments(
                        config, connection_session_id, attachments
                    )
                except Exception as e:
                    logger.warning("Failed to save attachments: %s", e)
                    await send({"type": "error", "data": {"message": str(e)}})
                    return
                note = attachment_note(saved, images)
                if note:
                    text = f"{text}\n\n{note}" if text.strip() else note
                user_images = images or None
            if not text.strip():
                await send({"type": "error", "data": {"message": "Empty message"}})
                return

            user_index = len(messages)
            messages.append(
                Message(
                    role="user",
                    content=text,
                    images=user_images,
                    timestamp=datetime.now(timezone.utc).isoformat(),
                )
            )
            (
                connection_session_id,
                connection_total_tokens,
                connection_tokens_estimated,
            ) = await _run_turn(
                agent,
                lock,
                store,
                messages,
                requested_session,
                connection_session_id,
                user_index,
                prior_tokens,
                prior_estimated,
                confirm_callback,
                send,
                _server_name(),
                question_callback=question_callback,
                turn_state=turn_state,
            )

    async def _turn_wrapper(data: dict) -> None:
        nonlocal turn_task
        try:
            await _handle_turn(data)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("WebSocket turn failed: %s", e)
            await send({"type": "error", "data": {"message": str(e)}})
        finally:
            if turn_task is asyncio.current_task():
                turn_task = None

    try:
        await send({"type": "connected", "data": {}})
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await send(
                    {"type": "error", "data": {"message": "Invalid JSON payload"}}
                )
                continue
            if not isinstance(data, dict):
                await send(
                    {"type": "error", "data": {"message": "Expected a JSON object"}}
                )
                continue

            action = data.get("action")
            if action == "permission_response":
                request_id = data.get("id")
                decision = data.get("decision")
                if not isinstance(request_id, str) or not isinstance(decision, str):
                    await send(
                        {
                            "type": "error",
                            "data": {
                                "message": (
                                    "permission_response requires string 'id' "
                                    "and 'decision'"
                                )
                            },
                        }
                    )
                    continue
                try:
                    resolved = broker.resolve(request_id, decision)
                except ValueError as e:
                    await send({"type": "error", "data": {"message": str(e)}})
                    continue
                if not resolved:
                    await send(
                        {
                            "type": "error",
                            "data": {
                                "message": ("Unknown or expired permission request id")
                            },
                        }
                    )
                continue

            if action == "question_response":
                request_id = data.get("id")
                if not isinstance(request_id, str) or "answers" not in data:
                    await send(
                        {
                            "type": "error",
                            "data": {
                                "message": "question_response requires string 'id' and 'answers'"
                            },
                        }
                    )
                    continue
                try:
                    resolved = question_broker.resolve(request_id, data["answers"])
                except ValueError as e:
                    await send({"type": "error", "data": {"message": str(e)}})
                    continue
                if not resolved:
                    await send(
                        {
                            "type": "error",
                            "data": {
                                "message": "Unknown or expired question request id"
                            },
                        }
                    )
                continue

            if action == "interrupt":
                if not _turn_active():
                    await send(
                        {
                            "type": "error",
                            "data": {"message": "No active turn to interrupt"},
                        }
                    )
                    continue
                broker.cancel_all("deny")
                question_broker.cancel_all()
                assert turn_task is not None
                turn_state["user_interrupted"] = True
                turn_task.cancel()
                await asyncio.gather(turn_task, return_exceptions=True)
                prior_tokens = 0
                prior_estimated = False
                if connection_session_id and store is not None:
                    saved = store.load_session(_server_name(), connection_session_id)
                    if saved is not None:
                        prior_tokens = int(saved.get("total_tokens") or 0)
                        prior_estimated = bool(saved.get("total_tokens_estimated"))
                connection_total_tokens = prior_tokens
                connection_tokens_estimated = prior_estimated
                continue

            if action == "load":
                if _turn_active():
                    await send(
                        {
                            "type": "error",
                            "data": {"message": "Cannot load while a turn is running"},
                        }
                    )
                    continue
                requested = data.get("session_id")
                if not requested:
                    await send(
                        {
                            "type": "error",
                            "data": {"message": "load requires session_id"},
                        }
                    )
                    continue
                try:
                    target_id = _validate_session_id(str(requested))
                except ValueError as e:
                    await send({"type": "error", "data": {"message": str(e)}})
                    continue
                async with _session_lock(target_id):
                    if _turn_active():
                        await send(
                            {
                                "type": "error",
                                "data": {
                                    "message": "Cannot load while a turn is running"
                                },
                            }
                        )
                        continue
                    try:
                        (
                            connection_session_id,
                            messages,
                            connection_total_tokens,
                            connection_tokens_estimated,
                        ) = _load_conversation(store, agent, target_id, _server_name())
                    except Exception as e:
                        logger.exception("Failed to load session %s", target_id)
                        await send({"type": "error", "data": {"message": str(e)}})
                        continue
                    prior_tokens = connection_total_tokens
                    prior_estimated = connection_tokens_estimated
                    await send(
                        {
                            "type": "loaded",
                            "data": {"session_id": connection_session_id},
                        }
                    )
                continue

            if action == "clear":
                if _turn_active():
                    await send(
                        {
                            "type": "error",
                            "data": {"message": "Cannot clear while a turn is running"},
                        }
                    )
                    continue
                requested = data.get("session_id")
                target_id = ""
                if requested:
                    try:
                        target_id = _validate_session_id(str(requested))
                    except ValueError as e:
                        await send({"type": "error", "data": {"message": str(e)}})
                        continue
                sess_lock = _session_lock(target_id) if target_id else asyncio.Lock()
                async with sess_lock:
                    # Re-check after acquiring the per-session lock: another
                    # connection may have started a turn while we waited.
                    if _turn_active():
                        await send(
                            {
                                "type": "error",
                                "data": {
                                    "message": "Cannot clear while a turn is running"
                                },
                            }
                        )
                        continue
                    messages = []
                    # Always drop the previous binding, including when no
                    # session_id was supplied, so the next turn doesn't get
                    # written back into the just-cleared session file.
                    connection_session_id = target_id
                    if target_id and store is not None:
                        try:
                            new_id = _persist_session(
                                store,
                                agent,
                                target_id,
                                [],
                                0,
                                False,
                                todos=[],
                                server=_server_name(),
                            )
                        except Exception as e:
                            logger.warning("Failed to clear persisted session: %s", e)
                            new_id = target_id
                        if new_id != target_id:
                            connection_session_id = new_id
                            await send(
                                _session_created_frame(store, new_id, _server_name())
                            )
                    connection_total_tokens = 0
                    connection_tokens_estimated = False
                    await send({"type": "cleared", "data": {}})
                continue

            attachments = data.get("attachments") or []
            if not isinstance(attachments, list):
                await send(
                    {
                        "type": "error",
                        "data": {"message": "attachments must be a list"},
                    }
                )
                continue
            content = data.get("content")
            has_text = bool(content and str(content).strip())
            if not has_text and not attachments:
                await send({"type": "error", "data": {"message": "Empty message"}})
                continue
            if _turn_active():
                await send(
                    {
                        "type": "error",
                        "data": {
                            "message": (
                                "A turn is already running; send "
                                '{"action": "interrupt"} first'
                            )
                        },
                    }
                )
                continue
            turn_state["user_interrupted"] = False
            turn_task = asyncio.create_task(_turn_wrapper(data))
    except WebSocketDisconnect:
        logger.debug("WebSocket client disconnected from /v1/chat")
    finally:
        broker.cancel_all("deny")
        question_broker.cancel_all()
        if _turn_active():
            assert turn_task is not None
            turn_task.cancel()
            await asyncio.gather(turn_task, return_exceptions=True)
        send_task.cancel()
        await asyncio.gather(send_task, return_exceptions=True)
