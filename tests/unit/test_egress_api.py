"""API-facing egress tests: frames and todo relay must not leak raw text."""

import asyncio
import json

from oli_bot.agent import stream_sub_agent_run
from oli_bot.api.convert import _event_to_frame
from oli_bot.api.harness import _wire_todo_relay
from oli_bot.egress import DataSensitivity, EgressConfig, EgressPolicy
from oli_bot.models import (
    AssistantResponse,
    Done,
    Error,
    StreamChunk,
    SubAgentCompleted,
    SubAgentEvent,
    SubAgentProgress,
    SubAgentRun,
    SubAgentStarted,
    ThinkingChunk,
    ToolCallExecuting,
    ToolCallResult,
)

SECRET = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
EMAIL = "jane.doe@example.com"
PATH = "/home/alice/.ssh/id_rsa"


def _egress(policy: EgressPolicy) -> EgressConfig:
    return EgressConfig(
        policy=policy,
        data_sensitivity=(
            DataSensitivity.CONFIDENTIAL
            if policy == EgressPolicy.REDACT_ON_RETURN
            else DataSensitivity.RESTRICTED
            if policy == EgressPolicy.LOCAL_ONLY
            else DataSensitivity.PUBLIC
        ),
        redactors=("secrets", "pii", "paths"),
    )


def test_event_to_frame_defaults_and_metadata():
    started = _event_to_frame(
        SubAgentStarted(
            task_id="run-1",
            agent_name="analyst",
            pool_name="default",
            task="analyze",
        )
    )
    assert started["type"] == "sub_agent_started"
    assert started["data"]["data_sensitivity"] == "public"
    assert started["data"]["egress"] == "unrestricted"

    completed = _event_to_frame(
        SubAgentCompleted(
            task_id="run-1",
            agent_name="analyst",
            status="done",
            full_text="safe",
        )
    )
    assert completed["type"] == "sub_agent_completed"
    assert completed["data"]["data_sensitivity"] == "public"
    assert completed["data"]["egress"] == "unrestricted"
    assert completed["data"]["egress_withheld"] is False
    assert completed["data"]["redactions"] == {}

    progress = _event_to_frame(
        SubAgentProgress(
            task_id="run-1", agent_name="analyst", activity="working", status="running"
        )
    )
    assert progress["type"] == "sub_agent_progress"


async def _events():
    yield StreamChunk(f"prefix {SECRET} ")
    yield ThinkingChunk(f"thinking {EMAIL}")
    yield ToolCallExecuting(name="read_file", parameters={"path": PATH})
    yield ToolCallResult(name="read_file", result=f"found {SECRET} at {PATH}")
    yield AssistantResponse(f"final {EMAIL}")
    yield Error(f"oops {SECRET}")
    yield Done(full_text=f"final {EMAIL} {SECRET} {PATH}")


def _frames(policy: EgressPolicy) -> list[dict]:
    async def scenario():
        sink: asyncio.Queue = asyncio.Queue()
        await stream_sub_agent_run(
            SubAgentRun(task_id="run-1", agent_name="analyst", task="analyze"),
            _events(),
            event_sink=sink,
            egress=_egress(policy),
        )
        frames = []
        while not sink.empty():
            frames.append(_event_to_frame(sink.get_nowait()))
        return frames

    return asyncio.run(scenario())


def test_unrestricted_frames_keep_raw_text():
    frames = _frames(EgressPolicy.UNRESTRICTED)
    blob = json.dumps(frames)
    assert SECRET in blob
    assert EMAIL in blob
    assert PATH in blob


def test_redact_on_return_frames_contain_no_raw_text():
    frames = _frames(EgressPolicy.REDACT_ON_RETURN)
    blob = json.dumps(frames)
    assert SECRET not in blob
    assert EMAIL not in blob
    assert PATH not in blob
    # The completed frame carries the redacted payload.
    completed = [f for f in frames if f["type"] == "sub_agent_completed"]
    assert completed
    assert "[egress:redact-on-return" in completed[0]["data"]["full_text"]
    assert completed[0]["data"]["egress"] == "redact-on-return"


def test_local_only_frames_contain_receipt_only():
    frames = _frames(EgressPolicy.LOCAL_ONLY)
    blob = json.dumps(frames)
    assert SECRET not in blob
    assert EMAIL not in blob
    assert PATH not in blob
    completed = [f for f in frames if f["type"] == "sub_agent_completed"]
    assert completed
    assert "egress:local-only" in completed[0]["data"]["full_text"]
    assert completed[0]["data"]["egress_withheld"] is True


class _FakeBuiltinTools:
    def __init__(self):
        self.todo_callback = None
        self.sub_todo_callback = None

    def set_todo_callback(self, cb):
        self.todo_callback = cb

    def set_sub_todo_callback(self, cb):
        self.sub_todo_callback = cb


class _FakeMCP:
    def __init__(self):
        self.pending_todos = []
        self._builtin_tools = _FakeBuiltinTools()


class _FakeAgent:
    def __init__(self):
        self.mcp_manager = _FakeMCP()


def test_websocket_todo_relay_sanitizes_non_unrestricted_runs():
    agent = _FakeAgent()
    _wire_todo_relay(agent)

    sensitive = [
        {"content": f"email {EMAIL} from {PATH}", "status": "pending", "priority": "high"}
    ]

    redacted_run = SubAgentRun(
        task_id="run-1",
        agent_name="analyst",
        task="analyze",
        data_sensitivity="confidential",
        egress="redact-on-return",
        egress_config=_egress(EgressPolicy.REDACT_ON_RETURN),
    )
    agent.mcp_manager._builtin_tools.sub_todo_callback(redacted_run, sensitive)
    entry = agent.mcp_manager.pending_todos.pop()
    blob = json.dumps(entry)
    assert EMAIL not in blob
    assert PATH not in blob
    assert entry["egress"] == "redact-on-return"
    assert entry["data_sensitivity"] == "confidential"

    local_run = SubAgentRun(
        task_id="run-2",
        agent_name="vault",
        task="analyze",
        data_sensitivity="restricted",
        egress="local-only",
        egress_config=_egress(EgressPolicy.LOCAL_ONLY),
    )
    agent.mcp_manager._builtin_tools.sub_todo_callback(local_run, sensitive)
    entry = agent.mcp_manager.pending_todos.pop()
    blob = json.dumps(entry)
    assert EMAIL not in blob
    assert PATH not in blob
    assert "withheld" in blob


def test_websocket_todo_relay_leaves_unrestricted_runs_unchanged():
    agent = _FakeAgent()
    _wire_todo_relay(agent)
    todos = [{"content": f"{EMAIL}", "status": "pending", "priority": "high"}]
    run = SubAgentRun(
        task_id="run-1",
        agent_name="public",
        task="task",
        data_sensitivity="public",
        egress="unrestricted",
        egress_config=_egress(EgressPolicy.UNRESTRICTED),
    )
    agent.mcp_manager._builtin_tools.sub_todo_callback(run, todos)
    entry = agent.mcp_manager.pending_todos.pop()
    assert entry["todos"] == todos
