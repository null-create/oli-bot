"""UI-independent turn execution, history maintenance, and persistence."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, List, Optional

from ..activity import TurnActivity, attach_turn_activity
from ..agent import Agent, sanitize_tool_history
from ..models import (
    AssistantResponse,
    Done,
    Message,
    StreamChunk,
    SubAgentCompleted,
    SubAgentEvent,
    SubAgentProgress,
    SubAgentStarted,
    ThinkingChunk,
    ToolCallExecuting,
    ToolCallResult,
    UsageEvent,
)
from ..sessions import ConversationStore, _message_from_dict
from .dispatch import (
    get_active_confirm,
    get_active_question,
    reset_active_confirm,
    reset_active_question,
    reset_active_session,
    set_active_confirm,
    set_active_question,
    set_active_session,
)

logger = logging.getLogger(__name__)

DEFAULT_SESSION_SERVER = "default"

# Checkpoint cadence for in-flight thinking/answer streaming. Structural
# boundaries (tool calls, tool results, sub-agent events) always checkpoint.
CHECKPOINT_INTERVAL = 0.5
CHECKPOINT_THINKING_CHARS = 500


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


async def resolve_tools(agent: Agent, mcp_manager: Any = None) -> Optional[List[dict]]:
    """Resolve the tool surface for the agent's current mode."""
    manager = mcp_manager or agent.mcp_manager
    if agent.mode == "agent":
        return await manager.get_available_tools()
    if agent.mode == "ask":
        return await manager.get_readonly_tools()
    if agent.mode == "plan":
        return await manager.get_plan_tools()
    return None


def prune_history(messages: List[Message], max_messages: int) -> List[Message]:
    """Prune old turns without retaining a partial tool-call sequence."""
    if len(messages) <= max_messages:
        return messages
    system = [m for m in messages if m.role == "system"]
    rest = [m for m in messages if m.role != "system"]
    keep_count = max(0, max_messages - len(system))
    if not rest or keep_count == 0:
        return sanitize_tool_history(system)
    start = max(0, len(rest) - keep_count)
    while start > 0 and rest[start].role != "user":
        start -= 1
    return sanitize_tool_history(system + rest[start:])


def timestamp_new_messages(
    messages: List[Message], start: int, timestamp: str | None = None
) -> None:
    """Timestamp messages synced back by ``Agent.process`` during a turn."""
    ts = timestamp or utc_timestamp()
    for message in messages[start:]:
        if message.timestamp is None:
            message.timestamp = ts


def rollback_turn(
    messages: List[Message], *, user_index: int | None, user_text: str
) -> bool:
    """Remove a partial turn only if its original user message is still present."""
    if (
        user_index is None
        or not 0 <= user_index < len(messages)
        or messages[user_index].role != "user"
        or messages[user_index].content != user_text
    ):
        return False
    del messages[user_index:]
    return True


def save_conversation(
    store: ConversationStore,
    agent: Agent,
    server: str,
    session_id: str,
    messages: List[Message],
    total_tokens: int,
    tokens_estimated: bool,
    todos: Optional[List[dict]] = None,
) -> str:
    """Persist a conversation in the active upstream server's namespace."""
    return store.save_session(
        server=server or DEFAULT_SESSION_SERVER,
        session_id=session_id,
        messages=messages,
        model=str(agent.backend.model or ""),
        profile=agent.profile_name or "",
        total_tokens=total_tokens,
        tokens_estimated=tokens_estimated,
        todos=todos,
    )


def create_conversation(store: ConversationStore, agent: Agent, server: str) -> str:
    return store.create_session(
        server=server or DEFAULT_SESSION_SERVER,
        model=str(agent.backend.model or ""),
        profile=agent.profile_name or "",
        system_prompt=agent.system_prompt or "",
    )


def load_conversation(
    store: ConversationStore,
    agent: Agent,
    session_id: str,
    server: str = DEFAULT_SESSION_SERVER,
) -> tuple[str, List[Message], int, bool]:
    """Load messages and totals, creating a fresh session when necessary."""
    data = store.load_session(server or DEFAULT_SESSION_SERVER, session_id)
    if data is None:
        new_id = create_conversation(store, agent, server)
        return new_id, [], 0, False
    messages = sanitize_tool_history(
        [_message_from_dict(m) for m in data.get("messages", [])]
    )
    return (
        session_id,
        messages,
        int(data.get("total_tokens") or 0),
        bool(data.get("total_tokens_estimated")),
    )


async def _call_callback(callback, value) -> None:
    if callback is None:
        return
    result = callback(value)
    if inspect.isawaitable(result):
        await result


class TurnRunner:
    """Run one turn and own its shared history/lifecycle side effects.

    Frontends consume ``stream`` and render/translate the yielded agent events.
    The runner deliberately has no Textual, Rich, HTTP, or WebSocket imports.
    """

    def __init__(
        self,
        agent: Agent,
        messages: List[Message],
        *,
        config: Any,
        mcp_manager: Any = None,
        user_index: int | None = None,
        user_text: str = "",
        prior_tokens: int = 0,
        prior_estimated: bool = False,
        store: ConversationStore | None = None,
        server_name: str = DEFAULT_SESSION_SERVER,
        session_id: str = "",
        persist: bool = False,
        todos: Optional[List[dict]] = None,
        on_todos: Optional[Callable[[List[dict]], Any]] = None,
        on_todo_frame: Optional[Callable[[dict], Any]] = None,
        on_warnings: Optional[Callable[[List[str]], Any]] = None,
        on_session_created: Optional[Callable[[str], Any]] = None,
        persist_on_error: bool = True,
        todos_provider: Optional[Callable[[], List[dict]]] = None,
        interrupt_check: Optional[Callable[[], bool]] = None,
        usage_provider: Optional[Callable[[], tuple[int, bool]]] = None,
        on_usage: Optional[Callable[[tuple[int, bool]], Any]] = None,
        cancel_preserves_partial: bool = False,
        user_interrupt_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.agent = agent
        self.mcp_manager = mcp_manager or getattr(agent, "mcp_manager", None)
        self.messages = messages
        self.config = config
        self.user_index = user_index
        self.user_text = user_text
        self.total_tokens = prior_tokens
        self.tokens_estimated = prior_estimated
        self.store = store
        self.server_name = server_name or DEFAULT_SESSION_SERVER
        self.session_id = session_id
        self.persist = persist
        self.todos = list(todos or [])
        self.on_todos = on_todos
        self.on_todo_frame = on_todo_frame
        self.on_warnings = on_warnings
        self.on_session_created = on_session_created
        self.persist_on_error = persist_on_error
        self.todos_provider = todos_provider
        self.interrupt_check = interrupt_check
        self.usage_provider = usage_provider
        self.on_usage = on_usage
        self.cancel_preserves_partial = cancel_preserves_partial
        self.user_interrupt_check = user_interrupt_check
        self.partial_text = ""
        self.assistant_timestamp: str | None = None
        self.completed = False
        self._activity = TurnActivity()
        self._activity_message: Message | None = None
        self._finalized = False
        self._checkpoint_written = False
        self._last_checkpoint = time.monotonic()
        self._checkpoint_thinking_chars = 0

    async def _drain_todos(self) -> None:
        pending = getattr(self.mcp_manager, "pending_todos", None)
        if not pending:
            return
        while pending:
            data = pending.pop(0)
            if "task_id" not in data:
                self.todos = list(data.get("todos") or [])
                await _call_callback(self.on_todos, self.todos)
            await _call_callback(self.on_todo_frame, data)

    async def _drain_warnings(self) -> None:
        if self.on_warnings is None:
            return
        pop = getattr(self.mcp_manager, "pop_warnings", None)
        if pop is None:
            return
        warnings = list(pop())
        if warnings:
            await _call_callback(self.on_warnings, warnings)

    def _observe_activity(self, event: Any) -> bool:
        """Fold an agent event into the live activity; return True to checkpoint."""
        if isinstance(event, ThinkingChunk):
            self._activity.add_thinking(event.text)
            return False
        if isinstance(event, StreamChunk):
            self._activity.close_thinking_segment()
            return False
        if isinstance(event, ToolCallExecuting):
            self._activity.close_thinking_segment()
            # Agent already records its own authoritative activity; avoid
            # duplicating an in-flight call when both observers see it.
            recent = self._activity.tool_calls[-1:] or []
            if not (
                recent
                and recent[0].name == event.name
                and recent[0].parameters == (event.parameters or {})
                and recent[0].result is None
            ):
                self._activity.start_tool_call(
                    f"call-{len(self._activity.tool_calls)}",
                    event.name,
                    event.parameters,
                )
            return True
        if isinstance(event, ToolCallResult):
            self._activity.finish_tool_call("", event.result, 0.0)
            return True
        if isinstance(
            event,
            (SubAgentStarted, SubAgentEvent, SubAgentProgress, SubAgentCompleted),
        ):
            self._activity.observe(event)
            return True
        return False

    def _clear_live_activity(self) -> None:
        if self._activity_message is not None:
            self._activity_message.activity = None
            self._activity_message = None

    def _attach_live_activity(self, turn_start: int) -> None:
        """Pin the in-flight activity onto a message of the current turn."""
        if self._activity_message is not None and any(
            m is self._activity_message for m in self.messages[turn_start:]
        ):
            target = self._activity_message
        else:
            target = None
            for message in reversed(self.messages[turn_start:]):
                if message.role in ("assistant", "tool"):
                    target = message
                    break
            if target is None and turn_start < len(self.messages):
                target = self.messages[turn_start]
        if target is None:
            return
        if self._activity_message is not None and self._activity_message is not target:
            self._activity_message.activity = None
        target.activity = self._activity.to_dict()
        self._activity_message = target

    def _finish_done(self, event: Done, turn_start: int) -> None:
        timestamp_new_messages(self.messages, turn_start, self.assistant_timestamp)
        if event.full_text:
            already_appended = (
                len(self.messages) > turn_start
                and self.messages[-1].role == "assistant"
                and not self.messages[-1].tool_calls
                and self.messages[-1].content == event.full_text
            )
            if not already_appended:
                self.messages.append(
                    Message(
                        role="assistant",
                        content=event.full_text,
                        timestamp=self.assistant_timestamp or utc_timestamp(),
                    )
                )
        self._clear_live_activity()
        attach_turn_activity(self.messages, turn_start, event.activity)
        self._finalized = True
        self.completed = True

    def _prune(self) -> None:
        pruned = prune_history(self.messages, self.config.max_messages)
        if pruned is not self.messages:
            self.messages[:] = pruned

    async def _persist(
        self, *, checkpoint: bool = False, turn_start: int | None = None
    ) -> None:
        if not self.persist or self.store is None or not self.session_id:
            return
        if not checkpoint and self.todos_provider is not None:
            self.todos = list(self.todos_provider())
        if not checkpoint and self.usage_provider is not None:
            self.total_tokens, self.tokens_estimated = self.usage_provider()
        if checkpoint and turn_start is not None and not self._finalized:
            timestamp_new_messages(self.messages, turn_start, self.assistant_timestamp)
            self._attach_live_activity(turn_start)
        try:
            saved = save_conversation(
                self.store,
                self.agent,
                self.server_name,
                self.session_id,
                self.messages,
                self.total_tokens,
                self.tokens_estimated,
                self.todos,
            )
            if inspect.isawaitable(saved):
                new_id = await saved
            else:
                new_id = saved
            if new_id != self.session_id:
                self.session_id = new_id
                await _call_callback(self.on_session_created, new_id)
            if checkpoint:
                self._checkpoint_written = True
                self._last_checkpoint = time.monotonic()
                self._checkpoint_thinking_chars = len(self._activity.thinking)
                logger.debug(
                    "Turn checkpoint session=%s messages=%d thinking_chars=%d tool_calls=%d",
                    self.session_id,
                    len(self.messages),
                    len(self._activity.thinking),
                    len(self._activity.tool_calls),
                )
        except Exception as exc:
            logger.warning("Failed to persist session %s: %s", self.session_id, exc)
        finally:
            if not checkpoint and self.on_usage is not None:
                await _call_callback(
                    self.on_usage, (self.total_tokens, self.tokens_estimated)
                )

    async def _checkpoint(self, turn_start: int) -> None:
        """Atomically persist the partial turn so a mid-turn exit keeps its logs."""
        await self._persist(checkpoint=True, turn_start=turn_start)

    def _user_interrupt_requested(self) -> bool:
        return bool(self.user_interrupt_check and self.user_interrupt_check())

    def _preserve_partial_on_cancel(self) -> bool:
        return (
            self.cancel_preserves_partial
            and self._checkpoint_written
            and not self._user_interrupt_requested()
        )

    def _rollback(self) -> None:
        if self.user_index is not None:
            rollback_turn(
                self.messages,
                user_index=self.user_index,
                user_text=self.user_text,
            )

    async def stream(
        self,
        confirm_callback: Callable[[str], Any] | None = None,
        question_callback: Callable[[List[dict]], Any] | None = None,
        *,
        lock: asyncio.Lock | None = None,
    ) -> AsyncIterator[Any]:
        """Yield agent events while holding the optional process-wide lock."""
        confirm = confirm_callback or get_active_confirm()
        question = question_callback or get_active_question()
        turn_start = len(self.messages)
        token = None
        session_token = None
        question_token = None
        agen = None
        cancelled = False
        interrupt_requested = False
        try:
            if lock is None:
                lock = getattr(self.agent, "_turn_lock", None)
                if lock is None:
                    lock = asyncio.Lock()
                    self.agent._turn_lock = lock
            async with lock:
                token = set_active_confirm(confirm)
                session_token = set_active_session(self.session_id)
                question_token = set_active_question(question)
                try:
                    tools = await resolve_tools(self.agent, self.mcp_manager)
                except Exception as exc:
                    logger.warning("Failed to list tools: %s", exc)
                    tools = None
                await self._drain_warnings()
                agen = self.agent.process(
                    self.messages, tools=tools, confirm_callback=confirm
                )
                try:
                    async for event in agen:
                        if self.interrupt_check is not None and self.interrupt_check():
                            interrupt_requested = True
                            break
                        urgent = self._observe_activity(event)
                        if isinstance(event, UsageEvent):
                            self.total_tokens += event.usage.total_tokens
                            self.tokens_estimated = (
                                self.tokens_estimated or event.usage.estimated
                            )
                        elif isinstance(event, StreamChunk):
                            self.partial_text += event.text
                            if self.assistant_timestamp is None:
                                self.assistant_timestamp = utc_timestamp()
                        elif isinstance(event, AssistantResponse):
                            self.partial_text = ""
                            self.assistant_timestamp = None
                        elif isinstance(event, Done):
                            self._finish_done(event, turn_start)
                        yield event
                        await self._drain_todos()
                        now = time.monotonic()
                        thinking_chars = len(self._activity.thinking)
                        if (
                            urgent
                            or thinking_chars - self._checkpoint_thinking_chars
                            >= CHECKPOINT_THINKING_CHARS
                            or (
                                (self.partial_text or thinking_chars)
                                and now - self._last_checkpoint >= CHECKPOINT_INTERVAL
                            )
                        ):
                            await self._checkpoint(turn_start)
                finally:
                    if agen is not None:
                        try:
                            await agen.aclose()
                        except (RuntimeError, asyncio.CancelledError):
                            logger.debug("Async generator close after interrupt failed")
        except asyncio.CancelledError:
            cancelled = True
            if not self._preserve_partial_on_cancel():
                self._rollback()
                self._clear_live_activity()
            raise
        finally:
            if session_token is not None:
                reset_active_session(session_token)
            if token is not None:
                reset_active_confirm(token)
            if question_token is not None:
                reset_active_question(question_token)
            try:
                interrupted = cancelled or interrupt_requested
                if self.interrupt_check is not None and self.interrupt_check():
                    interrupted = True
                if cancelled and self._preserve_partial_on_cancel():
                    # Shutdown or disconnect: keep the checkpointed partial turn
                    # and flush any activity accumulated after the last save.
                    await asyncio.shield(self._checkpoint(turn_start))
                elif interrupted:
                    if not cancelled:
                        self._rollback()
                    self._clear_live_activity()
                    # Erase partial checkpoints from disk on an explicit interrupt.
                    await asyncio.shield(self._persist())
                else:
                    if self.completed:
                        self._prune()
                    if self.completed or self.persist_on_error:
                        await self._persist()
            except asyncio.CancelledError:
                # Cancellation can arrive after the last event while session
                # creation/persistence callbacks are still running.
                if not self._preserve_partial_on_cancel():
                    self._rollback()
                raise

    async def run(
        self,
        confirm_callback: Callable[[str], Any] | None = None,
        on_event: Callable[[Any], Any] | None = None,
        *,
        question_callback: Callable[[List[dict]], Any] | None = None,
        lock: asyncio.Lock | None = None,
    ) -> None:
        """Convenience collector for non-UI callers and characterization tests."""
        async for event in self.stream(confirm_callback, question_callback, lock=lock):
            await _call_callback(on_event, event)
