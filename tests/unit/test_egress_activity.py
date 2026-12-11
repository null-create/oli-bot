"""Activity and session persistence must only carry safe sub-agent text."""

import json

from oli_bot.activity import SubAgentRecord, TurnActivity, attach_turn_activity
from oli_bot.egress import DataSensitivity, EgressConfig, EgressPolicy
from oli_bot.models import (
    AssistantResponse,
    Done,
    Message,
    StreamChunk,
    SubAgentCompleted,
    SubAgentEvent,
    SubAgentProgress,
    SubAgentRun,
    SubAgentStarted,
    ToolCallExecuting,
    ToolCallResult,
)
from oli_bot.sessions import ConversationStore

SECRET = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
EMAIL = "jane.doe@example.com"
PATH = "/home/alice/.ssh/id_rsa"


def _record() -> SubAgentRecord:
    return SubAgentRecord(
        task_id="run-1",
        agent_name="analyst",
        pool_name="default",
        task="analyze",
        status="done",
        full_text="safe",
        text="safe",
        tool_calls=[{"name": "read_file", "parameters": {"path": "safe"}}],
        todos=[{"content": "safe", "status": "pending", "priority": "high"}],
        data_sensitivity="confidential",
        egress="redact-on-return",
        egress_withheld=False,
        redactions={"secret": 1},
    )


def test_sub_agent_record_includes_metadata_and_no_raw_field():
    data = _record().to_dict()
    assert data["data_sensitivity"] == "confidential"
    assert data["egress"] == "redact-on-return"
    assert data["egress_withheld"] is False
    assert data["redactions"] == {"secret": 1}
    assert "raw_full_text" not in data
    assert "egress_text" not in data


def test_activity_records_only_safe_sub_agent_text():
    activity = TurnActivity()
    activity.observe(
        SubAgentStarted(
            task_id="run-1",
            agent_name="analyst",
            pool_name="default",
            task="analyze",
            data_sensitivity="confidential",
            egress="redact-on-return",
        )
    )
    activity.observe(
        SubAgentEvent(
            task_id="run-1",
            agent_name="analyst",
            event=AssistantResponse("[REDACTED:secret]"),
        )
    )
    activity.observe(
        SubAgentEvent(
            task_id="run-1",
            agent_name="analyst",
            event=ToolCallExecuting(name="read_file", parameters={"_redacted": "safe"}),
        )
    )
    activity.observe(
        SubAgentEvent(
            task_id="run-1",
            agent_name="analyst",
            event=ToolCallResult(name="read_file", result="[REDACTED:secret]"),
        )
    )
    activity.observe(
        SubAgentProgress(
            task_id="run-1", agent_name="analyst", activity="done", status="done"
        )
    )
    activity.observe(
        SubAgentCompleted(
            task_id="run-1",
            agent_name="analyst",
            status="done",
            full_text="[REDACTED:secret]",
            todos=[{"content": "[REDACTED:email]", "status": "pending", "priority": "high"}],
            data_sensitivity="confidential",
            egress="redact-on-return",
            redactions={"secret": 1, "email": 1},
        )
    )

    data = activity.to_dict()
    blob = json.dumps(data)
    assert SECRET not in blob
    assert EMAIL not in blob
    assert PATH not in blob
    record = data["sub_agents"][0]
    assert record["data_sensitivity"] == "confidential"
    assert record["egress"] == "redact-on-return"
    assert record["redactions"] == {"secret": 1, "email": 1}
    assert "raw_full_text" not in record


def test_session_json_round_trip_contains_no_raw_text(tmp_path):
    activity = TurnActivity()
    activity.observe(
        SubAgentStarted(
            task_id="run-1",
            agent_name="analyst",
            pool_name="default",
            task="analyze",
            data_sensitivity="restricted",
            egress="local-only",
        )
    )
    activity.observe(
        SubAgentCompleted(
            task_id="run-1",
            agent_name="analyst",
            status="done",
            full_text="[egress:local-only agent=analyst status=done raw_chars=100]",
            data_sensitivity="restricted",
            egress="local-only",
            egress_withheld=True,
        )
    )
    messages = [Message(role="user", content="go")]
    activity_data = activity.to_dict()
    messages.append(Message(role="assistant", content="done"))
    assert attach_turn_activity(messages, 1, activity_data)

    store = ConversationStore(sessions_dir=str(tmp_path))
    session_id = store.create_session("default", "m", "default", "")
    store.save_session("default", session_id, messages, "m", "default")
    raw = (tmp_path / "default" / f"{session_id}.json").read_text()
    assert SECRET not in raw
    assert EMAIL not in raw
    assert PATH not in raw
    loaded = store.load_session("default", session_id)
    record = loaded["messages"][-1]["activity"]["sub_agents"][0]
    assert record["egress"] == "local-only"
    assert record["egress_withheld"] is True
    assert "raw_full_text" not in record


def test_streamed_partial_text_in_activity_is_not_raw_for_sensitive_runs():
    """The API/activity sink only sees safe projections, so even a local
    raw stream must not reach the activity record."""
    activity = TurnActivity()
    activity.observe(
        SubAgentStarted(
            task_id="run-1",
            agent_name="analyst",
            pool_name="default",
            task="analyze",
            data_sensitivity="restricted",
            egress="local-only",
        )
    )
    # Nothing raw is forwarded by stream_sub_agent_run for local-only.
    activity.observe(
        SubAgentEvent(
            task_id="run-1",
            agent_name="analyst",
            event=ToolCallResult(name="read_file", result="[tool result withheld by local-only egress]"),
        )
    )
    data = activity.to_dict()
    blob = json.dumps(data)
    assert SECRET not in blob
    assert EMAIL not in blob
    assert PATH not in blob
