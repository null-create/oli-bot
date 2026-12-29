"""Agent harness — orchestrates the tool-calling loop and response streaming."""

import os
import re
import asyncio
import json
import yaml
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from .activity import TurnActivity
from .backends import (
    Message,
    TextChunk,
    ToolCallChunk,
    ModelBackend,
    create_model_backend,
)
from .config import AppConfig, configs
from .mcp_client import MCPClientManager
from .profiles.manager import ProfileData, ProfileManager
from .profiles.permissions import ProfilePermissionEnforcer
from .egress import (
    EgressConfig,
    EgressPolicy,
    EgressPolicyError,
    TrustZone,
    apply_egress,
    audit_egress,
    classify_backend,
    filter_tool_definitions_for_egress,
    parse_data_sensitivity,
    parse_egress_policy,
    redact_text,
    requires_local_backend,
    resolve_egress,
)
from .models import (
    ToolCallExecuting,
    ToolCallResult,
    AssistantResponse,
    Error,
    Done,
    StreamChunk,
    SubAgentCompleted,
    SubAgentEvent,
    SubAgentProgress,
    SubAgentRun,
    SubAgentStarted,
    ThinkingChunk,
    TokenCount,
    Usage,
    UsageChunk,
    UsageEvent,
)
from .tokens import ContextTokenTracker, count_message_tokens
from .tools.memory import _current_sub_run

logger = logging.getLogger(__name__)

# Agent event types
AgentEvent = (
    ToolCallExecuting
    | ToolCallResult
    | AssistantResponse
    | StreamChunk
    | ThinkingChunk
    | TokenCount
    | UsageEvent
    | Error
    | Done
    | SubAgentStarted
    | SubAgentProgress
    | SubAgentCompleted
    | SubAgentEvent
)

PLAN_MODE_NOTE = (
    "You are in PLAN mode: only read-only research tools plus `notebook` and "
    "`todowrite` are available. Do not attempt to edit files or run destructive "
    "commands. Research the request as needed, then produce a complete, "
    "well-structured plan (goal, steps, files/areas affected, risks, "
    "verification). Once the plan is finalized, save it by calling `notebook` "
    "with action='set', page='plan-<short-kebab-case-slug>', and the full plan "
    "as content, then tell the user the exact page/path the tool reports back."
)


def sanitize_tool_history(messages: List[Message]) -> List[Message]:
    """Return a copy of ``messages`` with orphan tool_use/tool_result blocks removed.

    Backends that translate to Anthropic/Bedrock (visible as ``toolu_*`` /
    ``tooluse_*`` ids in [logs/backend.ndjson](logs/backend.ndjson)) reject any
    request whose messages contain an assistant ``tool_calls`` entry without a
    matching subsequent ``role=tool`` message, or a ``role=tool`` message whose
    ``tool_call_id`` has no preceding assistant that issued it. Auto-prune,
    cancellation, mode changes, and old sessions on disk can all leave the
    history in that state; this sanitizer repairs it just before send / on load.
    """
    kept: List[Message] = []
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if m.role == "assistant" and m.tool_calls:
            expected_ids = [
                tc.get("id")
                for tc in m.tool_calls
                if isinstance(tc, dict) and tc.get("id")
            ]
            j = i + 1
            found_ids: set[str] = set()
            tool_msgs: List[Message] = []
            while j < n and messages[j].role == "tool":
                tool_msgs.append(messages[j])
                if messages[j].tool_call_id:
                    found_ids.add(messages[j].tool_call_id)
                j += 1
            missing = [tid for tid in expected_ids if tid not in found_ids]
            if missing:
                logger.warning(
                    "sanitize_tool_history: dropping assistant tool_calls with "
                    "unmatched ids %s and %d dangling tool msg(s)",
                    missing,
                    len(tool_msgs),
                )
                i = j
                continue
            kept.append(m)
            kept.extend(tool_msgs)
            i = j
            continue
        if m.role == "tool":
            logger.warning(
                "sanitize_tool_history: dropping orphan tool message "
                "(tool_call_id=%s)",
                m.tool_call_id,
            )
            i += 1
            continue
        kept.append(m)
        i += 1
    return kept


def _merge_usage(acc: Usage, u: Usage) -> Usage:
    """Sum per-call usage into a cumulative run total (flag estimated if any)."""
    return Usage(
        prompt_tokens=acc.prompt_tokens + u.prompt_tokens,
        completion_tokens=acc.completion_tokens + u.completion_tokens,
        estimated=acc.estimated or u.estimated,
    )


def _token_count_event(tracker: ContextTokenTracker, phase: str) -> TokenCount:
    """Build a ``TokenCount`` snapshot from the tracker's current state."""
    prompt, completion, total, estimated = tracker.snapshot()
    return TokenCount(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        estimated=estimated,
        phase=phase,
    )


# A successful HTTP round trip can still yield a blank stream (reasoning-only
# output, an output-token limit, a provider hiccup). One bounded retry recovers
# the transient cases; a second blank round is an actionable model error, not
# evidence that the backend is down.
EMPTY_RESPONSE_RETRIES = 1


def _empty_response_error(model: Optional[str]) -> Error:
    name = model or "the selected model"
    return Error(
        f"Model '{name}' returned an empty response (no text or tool calls). "
        "The backend is reachable; retry the request, try a different model, "
        "or check max_tokens/context limits if this persists."
    )


class Agent:
    def __init__(
        self,
        role: Optional[str],
        backend: ModelBackend,
        mcp_manager: MCPClientManager,
        mode: str = "agent",
        profile_manager: Optional[ProfileManager] = None,
        profile_name: str = "default",
        config: Optional[AppConfig] = None,
        egress: Optional[EgressConfig] = None,
    ):
        """Initialize the Agent with the given backend and MCP manager."""
        self.config = config or AppConfig()
        self.role = role or ""
        self.backend = backend
        self.mcp_manager = mcp_manager
        self._mode = mode
        self._profile_manager = profile_manager or ProfileManager()
        self._profile_name = profile_name
        self._profile_data: ProfileData | None = None
        self._generating = False
        self.egress = egress or EgressConfig()
        self._load_initial_profile()

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def profile_name(self) -> str:
        return self._profile_name

    @property
    def system_prompt(self) -> str:
        if self._profile_data is not None:
            return self._profile_data.system_prompt
        return ""

    @property
    def profile_data(self) -> ProfileData | None:
        return self._profile_data

    @property
    def profile_manager(self) -> ProfileManager:
        return self._profile_manager

    @property
    def permission_enforcer(self) -> ProfilePermissionEnforcer | None:
        if self._profile_data is not None:
            return self._profile_data.permission_enforcer
        return None

    @property
    def generating(self) -> bool:
        return self._generating

    def set_mode(self, mode: str) -> None:
        if mode not in ("ask", "agent", "chat", "plan"):
            raise ValueError(
                f"Invalid mode: {mode}. Must be 'ask', 'agent', 'chat', or 'plan'."
            )
        self._mode = mode

    def _load_initial_profile(self) -> None:
        try:
            self._profile_data = self._profile_manager.load_profile(self._profile_name)
        except ValueError:
            self._profile_name = "none"
            logger.debug(
                "Profile '%s' not found, starting without one", self._profile_name
            )

    def load_profile(self, name: str) -> ProfileData:
        self._profile_data = self._profile_manager.load_profile(name)
        self._profile_name = name
        return self._profile_data

    def list_profiles(self) -> List[str]:
        return self._profile_manager.list_profiles()

    def profile_exists(self, name: str) -> bool:
        return self._profile_manager.profile_exists(name)

    def create_profile(self, name: str, content: str) -> Path:
        return self._profile_manager.create_profile(name, content)

    async def process(
        self,
        messages: List[Message],
        tools: Optional[List[Dict[str, Any]]] = None,
        confirm_callback: Optional[Callable[[str], Any]] = None,
    ) -> AsyncIterator[AgentEvent]:
        self._generating = True
        try:
            working_messages = self._compose_messages(messages)
            # Must be captured before any yield: consumers may append their
            # own message (e.g. the final assistant reply) to ``messages``
            # the instant they observe a ``Done`` event, which would race
            # with a length check made after control returns to us.
            base_len = len(messages)
            synced = 0

            def _flush_messages() -> None:
                # Sync incrementally so mid-turn checkpoints capture the full
                # assistant tool_call / tool result history even if the process
                # is killed before Done (which is when activity is attached).
                nonlocal synced
                synced = self._sync_back(messages, working_messages, base_len, synced)

            tracker = ContextTokenTracker(working_messages, self.backend.model)
            yield _token_count_event(tracker, "prompt")

            if self._mode == "chat":
                async for event in self._final_stream(working_messages, tools, tracker):
                    _flush_messages()
                    yield event
                _flush_messages()
                return

            async for event in self._tool_loop(
                working_messages, tools, confirm_callback, tracker
            ):
                # Sync tool-call turns back before yielding each event, since
                # the consumer may checkpoint or mutate ``messages`` as soon as
                # it sees the event.
                _flush_messages()
                if isinstance(event, Done):
                    yield event
                    return
                yield event

            # Loop exhausted max_tool_iterations without an explicit Done.
            # Force a final text-only stream (no tools) so the user sees a
            # response instead of a silent hang.
            _flush_messages()
            async for event in self._final_stream(working_messages, tools, tracker):
                _flush_messages()
                yield event
        finally:
            self._generating = False

    def _compose_messages(self, messages: List[Message]) -> List[Message]:
        """Return a shallow-copied message list with a system message that
        carries the current date. The caller's list is left untouched; only
        assistant/tool turns produced during ``_tool_loop`` are synced back.
        """
        composed = sanitize_tool_history(list(messages))
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S %Z")
        header = f"{self.system_prompt}\nCurrent date and time: {now}"
        if self._mode == "plan":
            header = f"{header}\n{PLAN_MODE_NOTE}"
        if composed and composed[0].role == "system":
            first = composed[0]
            composed[0] = Message(
                role=first.role,
                content=header,
                tool_calls=first.tool_calls,
                name=first.name,
                timestamp=first.timestamp,
                tool_call_id=first.tool_call_id,
                activity=first.activity,
            )
        else:
            composed.insert(0, Message(role="system", content=header))
        return composed

    def count_context_tokens(self, messages: List[Message]) -> tuple[int, bool]:
        """Count the prompt tokens for ``messages`` under the current profile."""
        return count_message_tokens(
            self._compose_messages(messages), self.backend.model
        )

    @staticmethod
    def _sync_back(
        original: List[Message],
        working: List[Message],
        base_len: int,
        synced: int = 0,
    ) -> int:
        """Append any assistant/tool turns produced during the run back
        onto the caller's list, without persisting our ephemeral system
        header. ``base_len`` must be the length of ``original`` captured
        before any events were yielded to the caller (see ``process``).
        ``synced`` is the count already copied; returns the new count so
        incremental flushes never duplicate messages.
        """
        offset = (
            1
            if (
                working
                and working[0].role == "system"
                and (not original or original[0].role != "system")
            )
            else 0
        )
        start = base_len + offset + synced
        if start >= len(working):
            return synced
        original.extend(working[start:])
        return synced + (len(working) - start)

    async def _tool_loop(
        self,
        messages: List[Message],
        tools: Optional[List[Dict[str, Any]]],
        confirm_callback: Optional[Callable[[str], Any]],
        tracker: ContextTokenTracker,
    ) -> AsyncIterator[AgentEvent]:
        run_usage = Usage()
        activity = TurnActivity()
        empty_response_retried = 0
        for _ in range(self.config.max_tool_iterations):
            stream = self.backend.stream_generate(
                messages,
                tools=tools if tools else [],
                max_tokens=self.config.max_tokens,
            )

            full_response = ""
            tool_calls = []
            pending_images: List = []
            pending_caption: str = ""
            thinking_open = False
            saw_answer = False
            try:
                # Keep the generous first-chunk deadline until real answer
                # data arrives. Thinking deltas and trailing usage chunks do
                # not end the grace period: long reasoning bursts are normal
                # in tool-heavy rounds.
                _first_chunk = True
                while True:
                    timeout = (
                        self.config.first_chunk_timeout
                        if _first_chunk
                        else self.config.stream_timeout
                    )
                    try:
                        event = await asyncio.wait_for(
                            stream.__anext__(),
                            timeout=timeout,
                        )
                    except StopAsyncIteration:
                        break
                    if isinstance(event, TextChunk):
                        if event.text:
                            saw_answer = True
                            _first_chunk = False
                        activity.close_thinking_segment()
                        full_response += event.text
                        tracker.add_inflight(event.text)
                        if thinking_open:
                            thinking_open = False
                            yield _token_count_event(tracker, "thinking")
                        yield StreamChunk(event.text)
                    elif isinstance(event, ThinkingChunk):
                        thinking_open = True
                        tracker.add_inflight(event.text)
                        activity.add_thinking(event.text)
                        yield event
                    elif isinstance(event, UsageChunk):
                        run_usage = _merge_usage(run_usage, event.usage)
                        tracker.set_exact(
                            event.usage.prompt_tokens,
                            event.usage.completion_tokens,
                            event.usage.estimated,
                        )
                        yield _token_count_event(tracker, "round")
                        # UsageChunk is terminal for every shipped backend;
                        # don't wait for the provider to close the SSE socket.
                        break
                    elif isinstance(event, ToolCallChunk):
                        if event.tool_calls:
                            saw_answer = True
                            _first_chunk = False
                        activity.close_thinking_segment()
                        tool_calls = event.tool_calls
                        for tc in tool_calls:
                            logger.debug(
                                "Tool call assembled: id=%s name=%s parameters=%s",
                                tc.id,
                                tc.name,
                                tc.parameters,
                            )
                        if thinking_open:
                            thinking_open = False
                            try:
                                tracker.add_inflight(
                                    json.dumps(
                                        [
                                            {
                                                "id": tc.id,
                                                "type": "function",
                                                "function": {
                                                    "name": tc.name,
                                                    "arguments": json.dumps(
                                                        tc.parameters
                                                    ),
                                                },
                                            }
                                            for tc in tool_calls
                                        ]
                                    )
                                )
                            except (TypeError, ValueError):
                                logger.debug(
                                    "Failed to serialize tool calls for token counting"
                                )
                            yield _token_count_event(tracker, "thinking")
            except asyncio.TimeoutError:
                which = "first answer chunk" if _first_chunk else "inter-chunk gap"
                deadline = (
                    self.config.first_chunk_timeout
                    if _first_chunk
                    else self.config.stream_timeout
                )
                if saw_answer:
                    # The provider answered but stalled before closing/usage.
                    # Keep what we already have instead of throwing it away.
                    logger.warning(
                        "Stream timed out waiting for %s after answer data; "
                        "finalizing with collected output",
                        which,
                    )
                else:
                    err_text = (
                        f"Response timed out waiting for {which} "
                        f"(no data for {deadline:.0f} seconds)"
                    )
                    yield Error(err_text)
                    # Emit an empty Done so the UI layer's "skip empty assistant
                    # append" branch fires and error text never poisons history.
                    yield Done(full_text="", activity=activity.to_dict())
                    return
            except Exception as e:
                msg = str(e)
                if "does not support tools" in msg:
                    err_text = (
                        f"Model '{self.backend.model}' does not support tool calling. "
                        f"Switch to a tool-capable model or use /mode chat."
                    )
                else:
                    err_text = f"Error: {msg}"
                logger.exception("Streaming failed in tool loop: %s", e)
                yield Error(err_text)
                yield Done(full_text="", activity=activity.to_dict())
                return
            finally:
                # Always close the backend stream so sockets/tasks held by
                # the underlying async generator are released — even on
                # timeout, error, or normal completion.
                try:
                    await stream.aclose()
                except Exception as exc:
                    logger.debug("Failed to close backend stream: %s", exc)

            if not tool_calls and not full_response.strip():
                if empty_response_retried < EMPTY_RESPONSE_RETRIES:
                    empty_response_retried += 1
                    logger.warning(
                        "Empty response from model '%s'; retrying once",
                        self.backend.model,
                    )
                    continue
                yield _empty_response_error(self.backend.model)
                yield Done(full_text="", activity=activity.to_dict())
                return

            if not tool_calls:
                if run_usage.total_tokens:
                    yield UsageEvent(usage=run_usage)
                yield _token_count_event(tracker, "final")
                yield Done(full_text=full_response, activity=activity.to_dict())
                return

            if full_response:
                yield AssistantResponse(full_response)

            tool_calls_dicts = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.parameters),
                    },
                }
                for tc in tool_calls
            ]
            # The generated output is about to become history, so move it out
            # of the in-flight count before adding the assistant message.
            tracker.clear_inflight()
            messages.append(
                Message(
                    role="assistant",
                    content=full_response,
                    tool_calls=tool_calls_dicts,
                )
            )
            tracker.add_message(messages[-1])

            for tc in tool_calls:
                yield ToolCallExecuting(name=tc.name, parameters=tc.parameters)
                activity.start_tool_call(tc.id, tc.name, tc.parameters)
                call_started = time.perf_counter()
                try:
                    if tc.parse_error:
                        # The model's streamed arguments JSON was truncated or
                        # malformed; surface it as a tool result so the model
                        # can retry (e.g. with a smaller write) instead of the
                        # whole run aborting.
                        result = tc.parse_error
                    elif tc.name == "builtin__dispatch":
                        result_holder: List[str] = [""]
                        async for _ev in self._run_dispatch_with_events(
                            tc.name,
                            tc.parameters,
                            confirm_callback,
                            result_holder,
                        ):
                            activity.observe(_ev)
                            yield _ev
                        result = result_holder[0]
                    else:
                        result = await self.mcp_manager.call_tool(
                            tc.name,
                            tc.parameters,
                            confirm_callback=confirm_callback,
                            permission_enforcer=self.permission_enforcer,
                        )
                except Exception as e:
                    logger.exception("Tool call '%s' failed", tc.name)
                    result = f"Error: {e}"
                activity.finish_tool_call(
                    tc.id, result, time.perf_counter() - call_started
                )
                # Append before yielding so checkpoints see the complete
                # assistant tool_call / tool result pair even if the turn is
                # killed right after the result arrives.
                messages.append(
                    Message(role="tool", content=result, tool_call_id=tc.id)
                )
                tracker.add_message(messages[-1])
                yield ToolCallResult(name=tc.name, result=result)
                yield _token_count_event(tracker, "tool_result")
                # Buffer image attachments until after all tool results land so
                # the assistant->tool block stays contiguous for sanitize_tool_history.
                drain = getattr(self.mcp_manager, "drain_builtin_attachments", None)
                if drain is not None:
                    atts, cap = drain()
                    if atts:
                        pending_images.extend(atts)
                        if cap and not pending_caption:
                            pending_caption = cap

            if pending_images:
                messages.append(
                    Message(
                        role="user",
                        content=pending_caption
                        or "[Attached image(s) from view_image tool]",
                        images=pending_images,
                    )
                )
                tracker.add_message(messages[-1])
                yield _token_count_event(tracker, "tool_result")

    async def _run_dispatch_with_events(
        self,
        name: str,
        parameters: Dict[str, Any],
        confirm_callback: Optional[Callable[[str], Any]],
        result_holder: List[str],
    ) -> AsyncIterator[AgentEvent]:
        """Execute a ``builtin__dispatch`` tool call while streaming sub-agent
        events through the root agent's event stream.

        The dispatch handler pushes ``SubAgent*`` lifecycle events (and wrapped
        inner events) onto ``mcp_manager.sub_agent_queue`` as the concurrent
        fan-out progresses. This helper runs the tool call as a background
        task and alternately drains the queue, yielding each event so the
        caller (the tool loop) relays it live to the consumer. When the tool
        task finishes, the dispatch's aggregated result string is stored in
        ``result_holder[0]``.
        """
        queue: asyncio.Queue = asyncio.Queue()
        self.mcp_manager.sub_agent_queue = queue
        task = asyncio.create_task(
            self.mcp_manager.call_tool(
                name,
                parameters,
                confirm_callback=confirm_callback,
                permission_enforcer=self.permission_enforcer,
            )
        )
        getter: Optional[asyncio.Task] = None
        try:
            while not task.done() or not queue.empty():
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {task, getter}, return_when=asyncio.FIRST_COMPLETED
                )
                if getter in done:
                    event = getter.result()
                    getter = None
                    if isinstance(
                        event,
                        (
                            SubAgentStarted,
                            SubAgentProgress,
                            SubAgentCompleted,
                            SubAgentEvent,
                        ),
                    ):
                        yield event
                else:
                    getter.cancel()
                    # Finalize the cancellation so the task is fully unwound
                    # and doesn't linger in asyncio's task registry.
                    try:
                        await getter
                    except (asyncio.CancelledError, Exception):
                        pass
                    getter = None
        finally:
            self.mcp_manager.sub_agent_queue = None
            # Cancellation (Ctrl+I / WebSocket interrupt) or an early
            # ``aclose()`` must not leave the dispatch fan-out running.
            if getter is not None and not getter.done():
                getter.cancel()
                try:
                    await getter
                except (asyncio.CancelledError, Exception):
                    pass
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        result_holder[0] = task.result()

    async def _final_stream(
        self,
        messages: List[Message],
        tools: Optional[List[Dict[str, Any]]] = None,
        tracker: Optional[ContextTokenTracker] = None,
    ) -> AsyncIterator[AgentEvent]:
        full_response = ""
        error_text: Optional[str] = None
        usage = Usage()
        stream = None
        activity = TurnActivity()
        if tracker is None:
            tracker = ContextTokenTracker(messages, self.backend.model)
        thinking_open = False
        saw_answer = False
        _first_chunk = True
        try:
            # Forward tools so backends that require a matching tool schema
            # for any toolUse/toolResult blocks in history (e.g. Bedrock via
            # OpenAI-compatible proxies) don't 400. ToolCallChunks from this
            # pass are ignored below — only text/thinking is consumed.
            stream = self.backend.stream_generate(
                messages, tools=tools, max_tokens=self.config.max_tokens
            )
            while True:
                timeout = (
                    self.config.first_chunk_timeout
                    if _first_chunk
                    else self.config.stream_timeout
                )
                try:
                    event = await asyncio.wait_for(stream.__anext__(), timeout=timeout)
                except StopAsyncIteration:
                    break
                if isinstance(event, TextChunk):
                    if event.text:
                        saw_answer = True
                        _first_chunk = False
                    activity.close_thinking_segment()
                    full_response += event.text
                    tracker.add_inflight(event.text)
                    if thinking_open:
                        thinking_open = False
                        yield _token_count_event(tracker, "thinking")
                    yield StreamChunk(event.text)
                elif isinstance(event, ThinkingChunk):
                    thinking_open = True
                    tracker.add_inflight(event.text)
                    activity.add_thinking(event.text)
                    yield event
                elif isinstance(event, UsageChunk):
                    usage = _merge_usage(usage, event.usage)
                    tracker.set_exact(
                        event.usage.prompt_tokens,
                        event.usage.completion_tokens,
                        event.usage.estimated,
                    )
                    yield _token_count_event(tracker, "round")
                    # Terminal event: no need to wait for the socket to close.
                    break
        except asyncio.TimeoutError:
            which = "first answer chunk" if _first_chunk else "inter-chunk gap"
            deadline = (
                self.config.first_chunk_timeout
                if _first_chunk
                else self.config.stream_timeout
            )
            if saw_answer:
                logger.warning(
                    "Final stream timed out waiting for %s after answer data; "
                    "finalizing with collected output",
                    which,
                )
            else:
                error_text = (
                    f"Response timed out waiting for {which} "
                    f"(no data for {deadline:.0f} seconds)"
                )
                yield Error(error_text)
        except Exception as e:
            error_text = f"Error: {e}"
            logger.exception("Streaming failed: %s", e)
            yield Error(error_text)
        finally:
            # Release backend stream resources (sockets, background tasks)
            # regardless of whether we exited via success, timeout, or error.
            if stream is not None:
                try:
                    await stream.aclose()
                except Exception as exc:
                    logger.debug("Failed to close backend stream: %s", exc)

        if error_text:
            # Keep error text out of persisted history; the Error event
            # already drove the red UI panel.
            yield Done(full_text="", activity=activity.to_dict())
            return
        if not full_response.strip():
            yield _empty_response_error(self.backend.model)
            yield Done(full_text="", activity=activity.to_dict())
            return
        if usage.total_tokens:
            yield UsageEvent(usage=usage)
        yield _token_count_event(tracker, "final")
        yield Done(full_text=full_response, activity=activity.to_dict())


def _expand_env(
    value: Optional[str],
    extra_env: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Expand ``${VAR}`` / ``$VAR`` references against the process environment.

    Resolution order:
      1. ``os.path.expandvars`` — covers real shell env vars (``os.environ``).
      2. ``extra_env`` fallback — covers vars sourced from ``.env`` via
         pydantic-settings, which populates ``AppConfig`` fields but does
         **not** inject into ``os.environ``.  Pass a dict keyed by the
         ``OLI_``-prefixed env-var name (e.g. ``{"OLI_OPENAI_API_KEY": key}``).

    Returns ``None`` unchanged so optional config fields stay optional.
    Any reference that cannot be resolved expands to an empty string and the
    caller falls through to the backend's own default.
    """
    if not value:
        return value
    expanded = os.path.expandvars(value)
    # If os.path.expandvars left ${...} tokens unresolved (because the var is
    # only in .env / pydantic-settings, not in os.environ), substitute from
    # extra_env before giving up.
    if extra_env and "${" in expanded:
        expanded = re.sub(
            r"\$\{([^}]+)\}",
            lambda m: extra_env.get(m.group(1), m.group(0)),
            expanded,
        )
    return expanded or None


def _redact_event_for_sink(event: AgentEvent, egress: EgressConfig, agent_name: str) -> AgentEvent | None:
    """Return a safe version of an inner sub-agent event for non-local sinks."""
    if egress.policy == EgressPolicy.UNRESTRICTED:
        return event
    if egress.policy == EgressPolicy.LOCAL_ONLY:
        if isinstance(event, (StreamChunk, ThinkingChunk, AssistantResponse)):
            return None
        if isinstance(event, ToolCallExecuting):
            return ToolCallExecuting(name=event.name, parameters={"_egress": "redacted"})
        if isinstance(event, ToolCallResult):
            return ToolCallResult(name=event.name, result="[tool result withheld by local-only egress]")
        if isinstance(event, Error):
            decision = apply_egress(event.message, egress, agent_name=agent_name, error=True, status="error")
            return Error(decision.text)
        if isinstance(event, Done):
            decision = apply_egress(event.full_text, egress, agent_name=agent_name, status="done")
            return Done(full_text=decision.text, activity=None)
        return event

    # redact-on-return
    if isinstance(event, StreamChunk):
        return None
    if isinstance(event, ThinkingChunk):
        # Raw thinking is not forwarded for non-unrestricted policies.
        return None
    if isinstance(event, AssistantResponse):
        red = apply_egress(event.content, egress, agent_name=agent_name)
        return AssistantResponse(red.text)
    if isinstance(event, ToolCallExecuting):
        try:
            raw = json.dumps(event.parameters, ensure_ascii=False)
        except Exception:
            raw = str(event.parameters)
        red = apply_egress(raw, egress, agent_name=agent_name)
        return ToolCallExecuting(name=event.name, parameters={"_redacted": red.text})
    if isinstance(event, ToolCallResult):
        red = apply_egress(event.result, egress, agent_name=agent_name)
        return ToolCallResult(name=event.name, result=red.text)
    if isinstance(event, Error):
        red = apply_egress(event.message, egress, agent_name=agent_name, error=True, status="error")
        return Error(red.text)
    if isinstance(event, Done):
        red = apply_egress(event.full_text, egress, agent_name=agent_name, status="done")
        return Done(full_text=red.text, activity=None)
    return event


def _sanitize_label(text: str, egress: EgressConfig, agent_name: str) -> str:
    """Sanitize small metadata labels for safe sinks."""
    if egress.policy == EgressPolicy.UNRESTRICTED:
        return text
    if egress.policy == EgressPolicy.LOCAL_ONLY:
        return "[withheld by local-only egress]"
    try:
        redacted, _counts, _trunc = redact_text(text or "", egress.redactors, scan_max_chars=egress.scan_max_chars)
        return redacted
    except Exception:
        return "[redacted]"


def _sanitize_todos_for_egress(todos: list[dict], egress: EgressConfig, agent_name: str) -> list[dict]:
    if egress.policy == EgressPolicy.UNRESTRICTED:
        return list(todos)
    if egress.policy == EgressPolicy.LOCAL_ONLY:
        return [{"content": f"{len(todos)} todo item(s) withheld by local-only egress", "status": "pending", "priority": "medium"}] if todos else []
    safe: list[dict] = []
    for t in todos:
        if not isinstance(t, dict):
            continue
        content = _sanitize_label(str(t.get("content", "")), egress, agent_name)
        safe.append({**t, "content": content})
    return safe


def _safe_progress_activity(activity: str, egress: EgressConfig, agent_name: str) -> str:
    if egress.policy == EgressPolicy.UNRESTRICTED:
        return activity
    lowered = (activity or "").lower()
    if lowered.startswith("calling "):
        name = activity[len("calling "):].strip()
        return f"calling {name}" if name else "calling tool"
    if lowered.startswith("tool result"):
        name = activity[len("tool result:"):].strip() if ":" in activity else ""
        return f"tool result: {name}" if name else "tool result"
    if lowered.startswith("error"):
        return "error"
    if lowered.startswith("streaming"):
        return "streaming..."
    if lowered.startswith("thinking"):
        return "thinking..."
    if lowered in {"done", "queued"}:
        return activity
    return _sanitize_label(activity, egress, agent_name)


async def stream_sub_agent_run(
    run: SubAgentRun,
    events: AsyncIterator[AgentEvent],
    event_sink: Optional["asyncio.Queue"] = None,
    egress: Optional[EgressConfig] = None,
) -> str:
    """Consume a sub-agent's event stream into a ``SubAgentRun``.

    Raw events are always appended to ``run.events`` for the local TUI.
    Safe projections are emitted to ``event_sink`` and returned to callers.
    """
    egress = egress or EgressConfig()
    run.data_sensitivity = egress.data_sensitivity.value
    run.egress = egress.policy.value
    run.egress_config = egress

    async def emit(event: AgentEvent) -> None:
        if event_sink is not None:
            await event_sink.put(event)

    started_task = run.task
    if egress.policy != EgressPolicy.UNRESTRICTED:
        started_task = _sanitize_label(run.task, egress, run.agent_name)
    await emit(
        SubAgentStarted(
            task_id=run.task_id,
            agent_name=run.agent_name,
            pool_name=run.pool_name,
            task=started_task,
            data_sensitivity=egress.data_sensitivity.value,
            egress=egress.policy.value,
        )
    )

    raw_full_text = ""
    raw_error = ""
    async for event in events:
        run.events.append(event)

        if isinstance(event, StreamChunk):
            run.activity = "streaming..."
        elif isinstance(event, ThinkingChunk):
            run.activity = "thinking..."
        elif isinstance(event, AssistantResponse):
            run.activity = "streaming..."
        elif isinstance(event, ToolCallExecuting):
            run.activity = f"calling {event.name}"
        elif isinstance(event, ToolCallResult):
            run.activity = f"tool result: {event.name}"
        elif isinstance(event, Error):
            run.status = "error"
            run.activity = f"error: {event.message}"
            raw_error = event.message
        elif isinstance(event, Done):
            run.status = "done"
            run.activity = "done"
            raw_full_text = event.full_text
            run.full_text = event.full_text
            run.raw_full_text = event.full_text

        if egress.policy == EgressPolicy.UNRESTRICTED:
            if event_sink is not None:
                await emit(
                    SubAgentEvent(
                        task_id=run.task_id,
                        agent_name=run.agent_name,
                        event=event,
                    )
                )
        else:
            safe_inner = _redact_event_for_sink(event, egress, run.agent_name)
            if safe_inner is not None and not isinstance(event, Done):
                if event_sink is not None:
                    await emit(
                        SubAgentEvent(
                            task_id=run.task_id,
                            agent_name=run.agent_name,
                            event=safe_inner,
                        )
                    )

        await emit(
            SubAgentProgress(
                task_id=run.task_id,
                agent_name=run.agent_name,
                activity=_safe_progress_activity(run.activity, egress, run.agent_name),
                status=run.status,
            )
        )

    if run.status == "error" and not raw_full_text:
        decision = apply_egress(raw_error or "sub-agent error", egress, agent_name=run.agent_name, error=True, status="error")
    else:
        decision = apply_egress(raw_full_text, egress, agent_name=run.agent_name, status=run.status or "done")
    safe_todos = _sanitize_todos_for_egress(list(run.todos), egress, run.agent_name)

    run.egress_text = decision.text
    run.egress_withheld = decision.withheld
    run.redactions = dict(decision.redactions)
    if egress.policy != EgressPolicy.UNRESTRICTED:
        run.raw_full_text = raw_full_text
        run.full_text = decision.text
        if event_sink is not None and egress.policy == EgressPolicy.REDACT_ON_RETURN and run.status != "error":
            await emit(
                SubAgentEvent(
                    task_id=run.task_id,
                    agent_name=run.agent_name,
                    event=AssistantResponse(decision.text),
                )
            )

    await emit(
        SubAgentCompleted(
            task_id=run.task_id,
            agent_name=run.agent_name,
            status=run.status,
            full_text=decision.text,
            todos=safe_todos,
            data_sensitivity=egress.data_sensitivity.value,
            egress=egress.policy.value,
            egress_withheld=decision.withheld,
            redactions=dict(decision.redactions),
        )
    )
    return decision.text


def _egress_for_run(run: SubAgentRun) -> EgressConfig:
    """Return the resolved egress config carried by a run, failing closed."""
    cfg = getattr(run, "egress_config", None)
    if isinstance(cfg, EgressConfig):
        return cfg
    try:
        return EgressConfig(
            data_sensitivity=parse_data_sensitivity(
                getattr(run, "data_sensitivity", "public") or "public"
            ),
            policy=parse_egress_policy(
                getattr(run, "egress", "unrestricted") or "unrestricted"
            ),
        )
    except Exception:
        logger.warning(
            "Invalid egress metadata on run %s; failing closed to local-only",
            getattr(run, "task_id", ""),
        )
        return EgressConfig(policy=EgressPolicy.LOCAL_ONLY)


async def emit_rejected_run_events(
    event_sink: Optional["asyncio.Queue"],
    run: SubAgentRun,
    egress: Optional[EgressConfig] = None,
) -> None:
    """Emit a safe lifecycle for a task rejected before dispatch.

    Rejected tasks never reach ``stream_sub_agent_run``, but UI, activity and
    WebSocket consumers still need to observe a started/progress/completed
    sequence. Every payload is routed through the same egress policy as a
    normal run so a rejected task's text can never leak raw.
    """
    if event_sink is None:
        return
    egress = egress or _egress_for_run(run)
    run.egress_config = egress
    run.data_sensitivity = egress.data_sensitivity.value
    run.egress = egress.policy.value

    started_task = _sanitize_label(run.task, egress, run.agent_name)
    await event_sink.put(
        SubAgentStarted(
            task_id=run.task_id,
            agent_name=run.agent_name,
            pool_name=run.pool_name,
            task=started_task,
            data_sensitivity=egress.data_sensitivity.value,
            egress=egress.policy.value,
        )
    )
    await event_sink.put(
        SubAgentProgress(
            task_id=run.task_id,
            agent_name=run.agent_name,
            activity="rejected: task sensitivity exceeds agent policy",
            status="error",
        )
    )
    decision = apply_egress(
        run.egress_text or "task rejected before dispatch",
        egress,
        agent_name=run.agent_name,
        error=True,
        status="error",
    )
    run.egress_text = decision.text
    run.full_text = decision.text
    run.egress_withheld = decision.withheld
    run.redactions = dict(decision.redactions)
    await event_sink.put(
        SubAgentCompleted(
            task_id=run.task_id,
            agent_name=run.agent_name,
            status="error",
            full_text=decision.text,
            todos=_sanitize_todos_for_egress(
                list(run.todos), egress, run.agent_name
            ),
            data_sensitivity=egress.data_sensitivity.value,
            egress=egress.policy.value,
            egress_withheld=decision.withheld,
            redactions=dict(decision.redactions),
        )
    )


_SENSITIVITY_RANK = {
    "public": 0,
    "internal": 1,
    "confidential": 2,
    "restricted": 3,
}


async def prepare_dispatch_runs(
    tasks: List[dict],
    pool: "AgentPool",
    *,
    event_sink: Optional["asyncio.Queue"] = None,
) -> tuple[List[SubAgentRun], List[SubAgentRun]]:
    """Build ``SubAgentRun`` records and pre-validate task sensitivity.

    Returns ``(all_runs, runnable_runs)`` preserving task order. Rejected
    runs are marked ``status="error"`` with a safe ``egress_text`` and emit
    their own safe lifecycle events; callers still merge their text into the
    aggregated dispatch result. Selection errors for unknown agents/pools are
    left to ``run_agent_dispatch`` so the error format stays consistent.
    """
    now = datetime.now(timezone.utc).isoformat()
    runs: List[SubAgentRun] = []
    runnable: List[SubAgentRun] = []

    for i, spec in enumerate(tasks):
        agent_name = str(spec.get("agent", ""))
        pool_name = str(spec.get("pool", "default"))
        task_text = str(spec.get("task", ""))
        task_sensitivity = str(spec.get("sensitivity", "") or "")
        run = SubAgentRun(
            task_id=f"run-{i + 1}",
            agent_name=agent_name,
            pool_name=pool_name,
            task=task_text,
            started_at=now,
            task_sensitivity=task_sensitivity,
        )

        egress = EgressConfig()
        try:
            sub_agent = pool.select_agent(pool_name, agent_name)
            egress = getattr(sub_agent, "egress", None) or EgressConfig()
        except Exception:
            # Unknown agent/pool: let run_agent_dispatch surface it.
            pass

        run.egress_config = egress
        run.data_sensitivity = egress.data_sensitivity.value
        run.egress = egress.policy.value

        rejection: Optional[str] = None
        if task_sensitivity:
            try:
                requested = parse_data_sensitivity(task_sensitivity)
            except Exception:
                rejection = (
                    f"Error: invalid task sensitivity '{task_sensitivity}' for "
                    f"agent '{agent_name}'"
                )
            else:
                agent_sens = egress.data_sensitivity
                if _SENSITIVITY_RANK[requested.value] > _SENSITIVITY_RANK[agent_sens.value]:
                    rejection = (
                        f"Error: task sensitivity '{requested.value}' exceeds agent "
                        f"'{agent_name}' data_sensitivity '{agent_sens.value}'"
                    )

        if rejection is not None:
            run.status = "error"
            run.activity = "rejected: task sensitivity exceeds agent policy"
            run.egress_text = rejection
            run.full_text = rejection
            await emit_rejected_run_events(event_sink, run, egress)
        else:
            runnable.append(run)
        runs.append(run)

    return runs, runnable


async def run_agent_dispatch(
    pool: "AgentPool",
    runs: List[SubAgentRun],
    tools: Optional[List[Dict[str, Any]]],
    confirm_callback: Callable[[str], Any],
    event_sink: Optional["asyncio.Queue"] = None,
    session_id: str = "",
) -> str:
    """Fan a batch of sub-agent runs out concurrently, aggregating results.

    ``runs`` must already be populated with ``SubAgentRun`` objects (the
    caller keeps a reference for its own UI tracking). Each run consumes its
    sub-agent's event stream via ``stream_sub_agent_run``; when ``event_sink``
    is given, sub-agent lifecycle events are pushed onto it as they happen.
    Returns the aggregated ``## <agent>\n<result>`` block used as the
    ``dispatch`` tool result.
    """
    server_transports = {
        name: getattr(cfg, "transport", "")
        for name, cfg in (getattr(pool.mcp_manager, "servers", {}) or {}).items()
    }

    async def run_task(idx: int) -> tuple[str, str]:
        run = runs[idx]
        _current_sub_run.set(run)
        egress = EgressConfig()
        try:
            sub_agent = pool.select_agent(run.pool_name, run.agent_name)
            egress = getattr(sub_agent, "egress", EgressConfig()) or EgressConfig()
            run.egress_config = egress
            run.data_sensitivity = egress.data_sensitivity.value
            run.egress = egress.policy.value
            agent_tools = filter_tool_definitions_for_egress(
                tools or [],
                egress,
                server_transports=server_transports,
            )
            sub_messages = [Message(role="user", content=run.task)]
            result = await stream_sub_agent_run(
                run,
                sub_agent.process(
                    sub_messages,
                    tools=agent_tools,
                    confirm_callback=confirm_callback,
                ),
                event_sink=event_sink,
                egress=egress,
            )
            if getattr(pool, "_config", None) is not None and getattr(pool._config, "egress_audit_enabled", True):
                audit_egress(
                    session_id=session_id,
                    task_id=run.task_id,
                    agent=run.agent_name,
                    pool=run.pool_name,
                    config=egress,
                    backend_zone=classify_backend(sub_agent.backend, config=pool._config),
                    decision="withheld" if run.egress_withheld else ("redacted" if egress.policy == EgressPolicy.REDACT_ON_RETURN else "allowed"),
                    raw_chars=len(run.raw_full_text or run.full_text or ""),
                    returned_chars=len(result or ""),
                    redactions=run.redactions,
                )
            return run.agent_name, result
        except Exception as e:
            logger.exception("Dispatched agent '%s' failed", run.agent_name)
            run.status = "error"
            run.activity = f"error: {e}"
            try:
                sub_agent = pool.select_agent(run.pool_name, run.agent_name)
                egress = getattr(sub_agent, "egress", egress) or egress
            except Exception:
                pass
            run.egress_config = egress
            decision = apply_egress(str(e), egress, agent_name=run.agent_name, error=True, status="error")
            safe_msg = decision.text
            safe_activity = _safe_progress_activity("error", egress, run.agent_name)
            run.egress_text = safe_msg
            run.egress_withheld = decision.withheld
            run.redactions = dict(decision.redactions)
            if event_sink is not None:
                await event_sink.put(
                    SubAgentProgress(
                        task_id=run.task_id,
                        agent_name=run.agent_name,
                        activity=safe_activity,
                        status="error",
                    )
                )
                await event_sink.put(
                    SubAgentCompleted(
                        task_id=run.task_id,
                        agent_name=run.agent_name,
                        status="error",
                        full_text=safe_msg,
                        todos=_sanitize_todos_for_egress(list(run.todos), egress, run.agent_name),
                        data_sensitivity=egress.data_sensitivity.value,
                        egress=egress.policy.value,
                        egress_withheld=decision.withheld,
                        redactions=dict(decision.redactions),
                    )
                )
            if getattr(pool, "_config", None) is not None and getattr(pool._config, "egress_audit_enabled", True):
                try:
                    audit_egress(
                        session_id=session_id,
                        task_id=run.task_id,
                        agent=run.agent_name,
                        pool=run.pool_name,
                        config=egress,
                        backend_zone="unknown",
                        decision="error",
                        raw_chars=len(str(e)),
                        returned_chars=len(safe_msg),
                        redactions=decision.redactions,
                    )
                except Exception:
                    pass
            return run.agent_name, f"Error: {safe_msg}" if not safe_msg.startswith("Error:") else safe_msg

    results = await asyncio.gather(*(run_task(i) for i in range(len(runs))))
    return "\n\n".join(f"## {name}\n{text}" for name, text in results)


def register_dispatch_tool(
    builtin_tools: "BuiltinToolManager",
    pool: "AgentPool",
    handler: Callable[..., str],
) -> None:
    """Register the `dispatch` built-in tool that fans a batch of tasks out
    to pooled sub-agents concurrently.

    When multiple pools are defined the tool schema gains an optional ``pool``
    field on each task item so the root agent can target any pool by name.
    Single-pool configurations keep the simpler schema unchanged.
    """
    # Collect agents per pool, preserving definition order.
    all_pool_names: list[str] = list(pool.agent_pool.keys())
    pool_agent_map: dict[str, list[str]] = {
        p: pool.list_agents(p) for p in all_pool_names
    }
    all_agent_names: list[str] = [
        name for names in pool_agent_map.values() for name in names
    ]

    if not all_agent_names:
        logger.warning(
            "Agent pool has no delegate-able agents; 'dispatch' tool not registered"
        )
        return

    has_multiple_pools = len(all_pool_names) > 1

    # Human-readable summary used in descriptions, e.g.:
    #   "default: researcher, analyst-agent; coding: code-writer"
    pool_summary = "; ".join(
        f"{p}: {', '.join(agents)}" for p, agents in pool_agent_map.items() if agents
    )

    egress_notes: list[str] = []
    for p, names in pool_agent_map.items():
        for name in names:
            agent = pool.agent_pool.get(p, {}).get(name)
            eg = getattr(agent, "egress", None)
            if eg is not None and (eg.policy.value != "unrestricted" or eg.data_sensitivity.value != "public"):
                egress_notes.append(f"{name}({eg.data_sensitivity.value},{eg.policy.value})")
    egress_note = ""
    if egress_notes:
        egress_note = " Agent egress policies: " + ", ".join(egress_notes) + "."

    tool_description = (
        "Dispatch one or more tasks to specialist sub-agents to run "
        "CONCURRENTLY (in parallel, not sequentially). Use this instead "
        "of calling sub-agents one at a time. "
        + (
            f"Available agents per pool — {pool_summary}"
            if has_multiple_pools
            else f"Available agents: {', '.join(all_agent_names)}"
        )
        + egress_note
        + " For non-unrestricted agents, results may be redacted or withheld (receipt only)."
    )

    agent_description = "Name of the sub-agent to run this task. " + (
        f"Each agent belongs to a specific pool — {pool_summary}."
        if has_multiple_pools
        else f"Available: {', '.join(all_agent_names)}."
    )

    task_item_properties: dict = {
        "agent": {
            "type": "string",
            "enum": all_agent_names,
            "description": agent_description,
        },
        "task": {
            "type": "string",
            "description": "The task/instructions for this agent.",
        },
        "sensitivity": {
            "type": "string",
            "enum": ["public", "internal", "confidential", "restricted"],
            "description": "Optional data sensitivity of this task. If set higher than the agent's declared data_sensitivity, the task is rejected before execution.",
        },
    }

    # Only expose `pool` in the schema when multiple pools are configured —
    # keeps the single-pool case clean and backwards-compatible.
    if has_multiple_pools:
        task_item_properties["pool"] = {
            "type": "string",
            "enum": all_pool_names,
            "description": (
                f"The agent pool to target. Available pools: {', '.join(all_pool_names)}. "
                "Defaults to 'default' if omitted."
            ),
        }

    builtin_tools.register_tool(
        name="dispatch",
        description=tool_description,
        parameters={
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "description": "The batch of tasks to run in parallel.",
                    "items": {
                        "type": "object",
                        "properties": task_item_properties,
                        "required": ["agent", "task"],
                    },
                },
            },
            "required": ["tasks"],
        },
        handler=handler,
    )


class AgentPool:
    """Pool for sub agents to be selected from at runtime by the Root Agent"""

    def __init__(
        self,
        mcp_manager: MCPClientManager,
        config: Optional[AppConfig] = None,
    ):
        self.agent_pool: dict[str, dict[str, Agent]] = {}
        self.mcp_manager = mcp_manager
        self._config = config or configs
        self._build_agent_pools()

    def select_agent(self, agent_pool_name: str, agent_name: str) -> Agent:
        if agent_pool_name not in self.agent_pool:
            raise ValueError(f"{agent_pool_name} not found in agent pool")
        if agent_name not in self.agent_pool[agent_pool_name]:
            raise ValueError(
                f"{agent_name} not found in agent pool '{agent_pool_name}'"
            )

        return self.agent_pool[agent_pool_name][agent_name]

    def list_agents(self, agent_pool_name: str) -> List[str]:
        """Return the delegate-able agent names in a pool (root agent excluded)."""
        return list(self.agent_pool.get(agent_pool_name, {}).keys())

    def has_agents(self) -> bool:
        """True when at least one delegate-able agent is loaded (any pool)."""
        return any(names for names in self.agent_pool.values())

    def _override_env(self) -> str:
        """Resolve an explicit agents.yaml path from the config/env layers.

        Precedence: a real ``OLI_AGENTS_YAML`` env var beats the resolved
        ``AppConfig.agents_yaml`` value (which itself covers the ``OLI_``
        env or a ``.env`` line via pydantic-settings, plus ``settings.json``
        via ``SettingsManager``). The module ``configs`` singleton is a final
        fallback so chat/api config instances built with ``_env_file=None``
        still honour a repo-root ``.env``.
        """
        return (
            os.environ.get("OLI_AGENTS_YAML")
            or self._config.agents_yaml
            or configs.agents_yaml
            or ""
        )

    def _resolve_agents_config_path(self) -> Optional[str]:
        """Locate the ``agents.yaml`` config, or return None.

        Candidate locations, tried in order:
          1. ``$OLI_AGENTS_YAML`` / ``OLI_AGENTS_YAML`` in ``.env`` /
             ``settings.json`` ``model_params.agents_yaml`` — explicit override.
          2. ``<package_dir>/agents.yaml`` — beside ``agent.py`` (default when
             installed as a real wheel with the file shipped as package data).
          3. ``<repo_root>/agents.yaml`` — one level above the package (local
             source checkouts keep it next to ``pyproject.toml``).
          4. ``<cwd>/agents.yaml`` — the current working directory, so a
             project-local pool can be picked up just by launching ``oli``
             from the repo root (no env var required).
          5. ``~/.config/oli/agents.yaml`` — user config dir.
        The first path that exists is returned.
        """
        candidates: List[str] = []
        override = self._override_env()
        if override:
            candidates.append(override)
        package_dir = os.path.abspath(os.path.dirname(__file__))
        candidates.append(os.path.join(package_dir, "agents.yaml"))
        candidates.append(os.path.join(os.path.dirname(package_dir), "agents.yaml"))
        candidates.append(os.path.join(package_dir, "oli_bot", "agents.yaml"))
        candidates.append(str(Path.cwd() / "agents.yaml"))
        candidates.append(os.path.join(Path.home(), ".config", "oli", "agents.yaml"))
        for candidate in candidates:
            if os.path.exists(candidate):
                return candidate
        return None

    def _build_agent_pools(self) -> None:
        configs_file = self._resolve_agents_config_path()
        if not configs_file:
            # Loud, not silent: pooling was explicitly enabled, so an empty
            # pool must be surfaced rather than quietly skipped.
            logger.error(
                "No agents.yaml found for agent pooling. Checked $OLI_AGENTS_YAML, "
                "the package dir, package/oli_bot, the repo root, the current "
                "working directory, and ~/.config/oli. The 'dispatch' tool will "
                "not be available."
            )
            return  # No agents.yaml file found, skip building the agent pool

        logger.debug("Loading agent pool configuration from %s", configs_file)

        try:
            with open(configs_file, "r") as f:
                agent_pool_config: dict = yaml.safe_load(f)
        except Exception as e:
            logger.error(f"Failed to load agent pool configuration: {e}")
            return

        agent_pools = agent_pool_config.get("agent-pools", [])

        for agent_pool in agent_pools:
            pool_name = agent_pool.get("name", "default")
            agent_configs = agent_pool.get("agents", [])
            if (
                len(agent_configs) == 0
                or len(agent_configs) > self._config.agent_pool_size
            ):
                raise ValueError(
                    f"Agent pool '{pool_name}' has {len(agent_configs)} agents. "
                    f"Expected between 1 and {self._config.agent_pool_size} agents."
                )

            for agent_config in agent_configs:
                role = agent_config.get("name")
                if not role:
                    logger.warning(
                        "Skipping agent config with no name: %s", agent_config
                    )
                    continue
                if role in ("root-agent", "root"):
                    logger.debug(
                        "Skipping '%s' — root agent is not a delegate target", role
                    )
                    continue

                backend_cfg = agent_config.get("backend", {}) or {}
                backend_type = backend_cfg.get("type")

                # Build a fallback env dict from pydantic-settings so that
                # ${VAR} tokens in agents.yaml resolve even when the var lives
                # only in .env (not exported into os.environ).
                extra_env: Dict[str, str] = {
                    f"OLI_{name.upper()}": str(val)
                    for name, val in configs.model_dump().items()
                    if val  # skip empty / falsy values
                }

                model = _expand_env(agent_config.get("model"), extra_env)
                if not model or not backend_type:
                    logger.warning(
                        "Skipping invalid agent configuration for '%s': %s",
                        role,
                        agent_config,
                    )
                    continue

                profile_name = agent_config.get("profile") or "default"
                backend_url = _expand_env(backend_cfg.get("base_url"), extra_env)
                backend_api_key = _expand_env(backend_cfg.get("api_key"), extra_env)

                try:
                    backend = create_model_backend(
                        url=backend_url,
                        backend_type=backend_type,
                        model=model,
                        api_key=backend_api_key,
                        base_url=backend_url,
                        config=self._config,
                    )
                    egress_cfg = resolve_egress(agent_config, backend=backend, config=self._config)
                    agent = Agent(
                        role=role,
                        backend=backend,
                        mcp_manager=self.mcp_manager,
                        config=self._config,
                        profile_name=profile_name,
                        egress=egress_cfg,
                    )
                except EgressPolicyError as e:
                    logger.error(
                        "Skipping agent '%s' in pool '%s': invalid egress policy: %s",
                        role,
                        pool_name,
                        e,
                    )
                    continue
                except Exception as e:
                    logger.error("Failed to build agent '%s': %s", role, e)
                    continue

                if pool_name not in self.agent_pool:
                    self.agent_pool[pool_name] = {}
                if role in self.agent_pool[pool_name]:
                    # Silently overwriting a delegate with a same-named later
                    # entry makes pool confusion easy to miss — surface it.
                    logger.warning(
                        "Duplicate agent name '%s' in pool '%s': '%s' is being "
                        "overwritten by a later entry in agents.yaml.",
                        role,
                        pool_name,
                        role,
                    )
                self.agent_pool[pool_name][role] = agent

        active_egress = [
            f"{name}({ag.egress.data_sensitivity.value},{ag.egress.policy.value})"
            for names in self.agent_pool.values()
            for name, ag in names.items()
            if ag.egress is not None and not ag.egress.is_unrestricted
        ]
        if active_egress:
            logger.info(
                "Egress policies active for sub-agents: %s",
                ", ".join(active_egress),
            )
