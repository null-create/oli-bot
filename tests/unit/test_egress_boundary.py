"""Boundary tests for egress-aware sub-agent dispatch.

Covers the raw-vs-safe split for every policy, the ingress tool filter, and
pre-dispatch rejection lifecycles.
"""

import asyncio

import pytest
import yaml

from oli_bot.agent import (
    AgentPool,
    _sanitize_todos_for_egress,
    _safe_progress_activity,
    prepare_dispatch_runs,
    run_agent_dispatch,
    stream_sub_agent_run,
)
from oli_bot.config import AppConfig
from oli_bot.egress import (
    DataSensitivity,
    EgressConfig,
    EgressPolicy,
    filter_tool_definitions_for_egress,
)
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


def _egress(policy: EgressPolicy, sensitivity: DataSensitivity = DataSensitivity.PUBLIC):
    return EgressConfig(
        policy=policy,
        data_sensitivity=sensitivity,
        redactors=("secrets", "pii", "paths"),
    )


def _run() -> SubAgentRun:
    return SubAgentRun(task_id="run-1", agent_name="analyst", task="analyze")


async def _collect_sink(sink: asyncio.Queue) -> list:
    out = []
    while not sink.empty():
        out.append(sink.get_nowait())
    return out


def _inner_texts(events: list) -> str:
    parts: list[str] = []
    for event in events:
        if isinstance(event, SubAgentEvent):
            inner = event.event
            if isinstance(inner, (StreamChunk, ThinkingChunk)):
                parts.append(inner.text)
            elif isinstance(inner, AssistantResponse):
                parts.append(inner.content)
            elif isinstance(inner, ToolCallResult):
                parts.append(inner.result)
            elif isinstance(inner, ToolCallExecuting):
                parts.append(str(inner.parameters))
            elif isinstance(inner, Error):
                parts.append(inner.message)
            elif isinstance(inner, Done):
                parts.append(inner.full_text)
        elif isinstance(event, SubAgentStarted):
            parts.append(event.task)
        elif isinstance(event, SubAgentProgress):
            parts.append(event.activity)
        elif isinstance(event, SubAgentCompleted):
            parts.append(event.full_text)
            parts.append(str(event.todos))
    return "\n".join(parts)


async def _events():
    yield StreamChunk(f"prefix {SECRET} ")
    yield ThinkingChunk(f"thinking about {EMAIL}")
    yield ToolCallExecuting(name="read_file", parameters={"path": PATH})
    yield ToolCallResult(name="read_file", result=f"found {SECRET} at {PATH}")
    yield AssistantResponse(f"final {EMAIL}")
    yield Done(full_text=f"final {EMAIL} {SECRET} {PATH}")


@pytest.mark.parametrize("policy", list(EgressPolicy))
def test_stream_sub_agent_run_raw_vs_safe_projection(policy):
    async def scenario():
        sink: asyncio.Queue = asyncio.Queue()
        run = _run()
        result = await stream_sub_agent_run(
            run, _events(), event_sink=sink, egress=_egress(policy)
        )
        events = await _collect_sink(sink)

        if policy == EgressPolicy.UNRESTRICTED:
            assert SECRET in result
            assert EMAIL in result
            assert PATH in result
            assert any(isinstance(e, SubAgentEvent) and isinstance(e.event, StreamChunk) for e in events)
            assert run.full_text == run.raw_full_text == result
        elif policy == EgressPolicy.REDACT_ON_RETURN:
            assert SECRET not in result
            assert EMAIL not in result
            assert PATH not in result
            assert "[egress:redact-on-return" in result
            assert not any(
                isinstance(e, SubAgentEvent)
                and isinstance(e.event, (StreamChunk, ThinkingChunk, Done))
                for e in events
            )
            # Raw text stays local only.
            assert SECRET in run.raw_full_text
            assert SECRET not in run.full_text
        else:  # LOCAL_ONLY
            assert SECRET not in result
            assert EMAIL not in result
            assert PATH not in result
            assert "egress:local-only" in result
            assert "withheld=true" in result
            assert not any(
                isinstance(e, SubAgentEvent)
                and isinstance(e.event, (StreamChunk, ThinkingChunk, Done))
                for e in events
            )
            assert SECRET in run.raw_full_text
            assert SECRET not in run.full_text

        # No frame of any kind may carry raw sensitive content for a
        # non-unrestricted policy.
        if policy != EgressPolicy.UNRESTRICTED:
            joined = _inner_texts(events)
            assert SECRET not in joined
            assert EMAIL not in joined
            assert PATH not in joined

        completed = [e for e in events if isinstance(e, SubAgentCompleted)]
        assert len(completed) == 1
        assert completed[0].egress == policy.value
        assert completed[0].data_sensitivity == "public"
        assert completed[0].egress_withheld is (policy == EgressPolicy.LOCAL_ONLY)
        assert isinstance(completed[0].redactions, dict)

    asyncio.run(scenario())


def test_secret_split_across_streamed_chunks_is_redacted_after_buffering():
    async def events():
        yield StreamChunk("sk-ABCDEFGHIJ")
        yield StreamChunk("KLMNOPQRSTUVWXYZ1234")
        yield Done(full_text=SECRET)

    async def scenario():
        sink: asyncio.Queue = asyncio.Queue()
        run = _run()
        result = await stream_sub_agent_run(
            run,
            events(),
            event_sink=sink,
            egress=_egress(EgressPolicy.REDACT_ON_RETURN),
        )
        events_out = await _collect_sink(sink)
        assert SECRET not in result
        assert SECRET not in _inner_texts(events_out)

    asyncio.run(scenario())


def test_error_message_containing_secret_is_sanitized():
    async def events():
        yield Error(f"connection failed with token {SECRET}")

    async def scenario():
        sink: asyncio.Queue = asyncio.Queue()
        run = _run()
        result = await stream_sub_agent_run(
            run,
            events(),
            event_sink=sink,
            egress=_egress(EgressPolicy.REDACT_ON_RETURN),
        )
        assert SECRET not in result
        assert SECRET not in _inner_texts(await _collect_sink(sink))

    asyncio.run(scenario())


def test_started_label_uses_sanitized_label_not_header():
    async def events():
        yield Done(full_text="ok")

    async def scenario():
        sink: asyncio.Queue = asyncio.Queue()
        await stream_sub_agent_run(
            _run(),
            events(),
            event_sink=sink,
            egress=_egress(EgressPolicy.REDACT_ON_RETURN),
        )
        started = next(
            e for e in await _collect_sink(sink) if isinstance(e, SubAgentStarted)
        )
        assert "egress:redact-on-return" not in started.task
        assert started.task == "analyze"

    asyncio.run(scenario())


def test_todos_and_progress_are_sanitized():
    todos = [{"content": f"mail {EMAIL} at {PATH}", "status": "pending", "priority": "high"}]
    redacted = _sanitize_todos_for_egress(
        todos, _egress(EgressPolicy.REDACT_ON_RETURN), "analyst"
    )
    assert EMAIL not in redacted[0]["content"]
    assert PATH not in redacted[0]["content"]
    assert "[REDACTED:" in redacted[0]["content"]

    withheld = _sanitize_todos_for_egress(
        todos, _egress(EgressPolicy.LOCAL_ONLY), "analyst"
    )
    assert len(withheld) == 1
    assert EMAIL not in withheld[0]["content"]
    assert "withheld" in withheld[0]["content"]

    assert _sanitize_todos_for_egress(
        todos, _egress(EgressPolicy.UNRESTRICTED), "analyst"
    ) == todos

    assert _safe_progress_activity(
        f"error: {SECRET}", _egress(EgressPolicy.LOCAL_ONLY), "analyst"
    ) == "error"
    assert SECRET not in _safe_progress_activity(
        f"error: {SECRET}", _egress(EgressPolicy.REDACT_ON_RETURN), "analyst"
    )


class _StubBackend:
    model = "stub"

    def __init__(self):
        self.base_url = "http://localhost:11434"


class _StubSubAgent:
    def __init__(self, egress: EgressConfig, capture: list, failure: str = ""):
        self.egress = egress
        self.backend = _StubBackend()
        self._capture = capture
        self._failure = failure

    async def process(self, messages, tools=None, confirm_callback=None):
        self._capture.append(list(tools or []))
        if self._failure:
            raise RuntimeError(self._failure)
        yield Done(full_text=f"result {SECRET} {EMAIL} {PATH}")


class _StubMCP:
    servers = {}


class _StubPool:
    def __init__(self, agents):
        self.agents = agents
        self.mcp_manager = _StubMCP()
        self._config = AppConfig(_env_file=None, egress_audit_enabled=False)

    def select_agent(self, pool_name, agent_name):
        return self.agents[agent_name]


def test_dispatch_filters_ingress_tools_per_agent():
    captured = []
    agent = _StubSubAgent(
        _egress(
            EgressPolicy.REDACT_ON_RETURN, DataSensitivity.CONFIDENTIAL
        ),
        captured,
    )
    pool = _StubPool({"analyst": agent})
    tools = [
        {"name": "builtin__websearch"},
        {"name": "builtin__read_file"},
        {"name": "remote__search", "server": "remote-mcp"},
        {"name": "local__read", "server": "local-mcp"},
    ]
    pool.mcp_manager.servers = {
        "remote-mcp": type("Cfg", (), {"transport": "http"})(),
        "local-mcp": type("Cfg", (), {"transport": "stdio"})(),
    }

    async def scenario():
        run = SubAgentRun(task_id="run-1", agent_name="analyst", task="task")
        result = await run_agent_dispatch(
            pool=pool,
            runs=[run],
            tools=tools,
            confirm_callback=lambda _d: "session",
        )
        assert SECRET not in result
        assert EMAIL not in result
        assert PATH not in result

    asyncio.run(scenario())
    assert [t["name"] for t in captured[0]] == [
        "builtin__read_file",
        "local__read",
    ]


def test_dispatch_filters_remote_mcp_but_keeps_stdio():
    tools = [
        {"name": "builtin__websearch", "server": "builtin"},
        {"name": "builtin__read_file", "server": "builtin"},
        {"name": "remote__search", "server": "remote"},
        {"name": "local__read", "server": "local"},
        {"name": "unknown__tool", "server": "unknown"},
    ]
    filtered = filter_tool_definitions_for_egress(
        tools,
        _egress(EgressPolicy.LOCAL_ONLY),
        server_transports={"remote": "http", "local": "stdio"},
    )
    # Built-ins are local even though they declare a ``builtin`` server, so
    # non-network built-ins must survive the ingress filter.
    assert [t["name"] for t in filtered] == [
        "builtin__read_file",
        "local__read",
    ]


def test_unrestricted_agent_tool_set_unchanged():
    tools = [
        {"name": "builtin__websearch"},
        {"name": "remote__search", "server": "remote"},
    ]
    filtered = filter_tool_definitions_for_egress(
        tools,
        _egress(EgressPolicy.UNRESTRICTED),
        server_transports={"remote": "http"},
    )
    assert filtered == tools


def test_dispatch_error_path_is_sanitized():
    captured = []
    agent = _StubSubAgent(
        _egress(EgressPolicy.REDACT_ON_RETURN), captured, failure=f"boom {SECRET}"
    )
    pool = _StubPool({"analyst": agent})

    async def scenario():
        sink: asyncio.Queue = asyncio.Queue()
        run = SubAgentRun(task_id="run-1", agent_name="analyst", task="task")
        result = await run_agent_dispatch(
            pool=pool,
            runs=[run],
            tools=[],
            confirm_callback=lambda _d: "session",
            event_sink=sink,
        )
        assert SECRET not in result
        events = await _collect_sink(sink)
        assert SECRET not in _inner_texts(events)
        completed = [e for e in events if isinstance(e, SubAgentCompleted)]
        assert completed and completed[0].status == "error"

    asyncio.run(scenario())


def test_prepare_dispatch_rejects_and_emits_safe_lifecycle():
    captured = []
    agent = _StubSubAgent(_egress(EgressPolicy.LOCAL_ONLY), captured)
    pool = _StubPool({"analyst": agent})

    async def scenario():
        sink: asyncio.Queue = asyncio.Queue()
        runs, runnable = await prepare_dispatch_runs(
            [
                {
                    "agent": "analyst",
                    "task": f"use {SECRET}",
                    "sensitivity": "restricted",
                }
            ],
            pool,
            event_sink=sink,
        )
        assert len(runs) == 1 and not runnable
        run = runs[0]
        assert run.status == "error"
        assert run.egress == EgressPolicy.LOCAL_ONLY.value
        assert SECRET not in run.egress_text
        events = await _collect_sink(sink)
        assert any(isinstance(e, SubAgentStarted) for e in events)
        assert any(isinstance(e, SubAgentProgress) for e in events)
        completed = [e for e in events if isinstance(e, SubAgentCompleted)]
        assert completed and completed[0].status == "error"
        assert SECRET not in _inner_texts(events)

    asyncio.run(scenario())


def test_invalid_task_sensitivity_is_rejected_safely():
    captured = []
    agent = _StubSubAgent(_egress(EgressPolicy.UNRESTRICTED), captured)
    pool = _StubPool({"analyst": agent})

    async def scenario():
        runs, runnable = await prepare_dispatch_runs(
            [{"agent": "analyst", "task": "x", "sensitivity": "super-secret"}],
            pool,
        )
        assert not runnable
        assert runs[0].status == "error"
        assert "invalid task sensitivity" in runs[0].egress_text

    asyncio.run(scenario())


def test_agent_pool_parses_egress_and_skips_invalid_remote_agents(
    monkeypatch, tmp_path
):
    from oli_bot import agent as agent_module

    path = tmp_path / "agents.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "agent-pools": [
                    {
                        "name": "default",
                        "agents": [
                            {
                                "name": "public",
                                "model": "m",
                                "backend": {
                                    "type": "ollama",
                                    "base_url": "http://localhost:11434",
                                },
                            },
                            {
                                "name": "confidential",
                                "model": "m",
                                "data_sensitivity": "confidential",
                                "backend": {
                                    "type": "ollama",
                                    "base_url": "http://localhost:11434",
                                },
                            },
                            {
                                "name": "bad-remote",
                                "model": "m",
                                "egress": "local-only",
                                "backend": {
                                    "type": "openai",
                                    "base_url": "https://api.openai.com/v1",
                                },
                            },
                            {
                                "name": "bad-policy",
                                "model": "m",
                                "egress": "bogus",
                                "backend": {
                                    "type": "ollama",
                                    "base_url": "http://localhost:11434",
                                },
                            },
                        ],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(agent_module, "__file__", str(tmp_path / "pkg" / "agent.py"))
    monkeypatch.chdir(tmp_path)

    pool = AgentPool(_StubMCP(), config=AppConfig(_env_file=None, agents_yaml=str(path)))

    assert pool.list_agents("default") == ["public", "confidential"]
    assert pool.select_agent("default", "public").egress.policy == EgressPolicy.UNRESTRICTED
    assert (
        pool.select_agent("default", "confidential").egress.policy
        == EgressPolicy.REDACT_ON_RETURN
    )
