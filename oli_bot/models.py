from enum import Enum

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from .profiles.schema import ProfileManifest
from .profiles.permissions import ProfilePermissionEnforcer


@dataclass
class ImageAttachment:
    """In-memory image attached to a Message. Not persisted to session JSON."""

    data: bytes
    media_type: str
    source_description: str = ""
    width: Optional[int] = None
    height: Optional[int] = None


@dataclass
class Message:
    role: str
    content: str
    tool_calls: Optional[List[Dict]] = None
    name: Optional[str] = None
    timestamp: Optional[str] = None
    tool_call_id: Optional[str] = None
    images: Optional[List[ImageAttachment]] = None
    # Serialized turn activity (thinking text, tool-call results and timings).
    # Set by the API/TUI layer on the message that closes a turn so a
    # reopened session can rebuild the same view the live UI showed. Never
    # sent to the model — backends build their payload field by field.
    activity: Optional[Dict[str, Any]] = None


@dataclass
class ToolCall:
    id: str = ""
    name: str = ""
    description: str = ""
    parameters: Dict[str, Any] = field(default_factory=dict)
    # Set when the model's streamed ``arguments`` JSON could not be parsed
    # (typically because generation hit the output-token limit mid-call). The
    # agent surfaces this as a tool result instead of executing the call, so
    # the model can retry with a smaller payload.
    parse_error: Optional[str] = None


@dataclass
class Usage:
    """Token counts for a single model call.

    ``estimated`` is True when any count was derived heuristically (e.g. the
    transformers/stream fallback) rather than reported by the provider.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class ModelResponse:
    content: str
    tool_calls: Optional[List[ToolCall]] = None
    finish_reason: str = "stop"
    error: str = ""
    usage: Optional[Usage] = None


@dataclass
class TextChunk:
    text: str


@dataclass
class ThinkingChunk:
    text: str


@dataclass
class MCPServerConfig:
    name: str
    transport: str = "stdio"
    command: str = ""
    args: List[str] = field(default_factory=list)
    env: Optional[Dict[str, str]] = None
    url: str = ""
    api_token: Optional[str] = None


@dataclass
class ToolCallChunk:
    tool_calls: List[ToolCall]


@dataclass
class UsageChunk:
    usage: Usage


@dataclass
class ToolCallExecuting:
    name: str
    parameters: Dict[str, Any]


@dataclass
class ToolCallResult:
    name: str
    result: str


@dataclass
class AssistantResponse:
    content: str


@dataclass
class StreamChunk:
    text: str


@dataclass
class Error:
    message: str


@dataclass
class Done:
    full_text: str
    # Serialized activity for the turn that just finished, if any.
    activity: Optional[Dict[str, Any]] = None


@dataclass
class UsageEvent:
    """Cumulative token usage for a single agent run (one user turn)."""

    usage: Usage


@dataclass
class TokenCount:
    """Live snapshot of the tokens the next/current request will send.

    ``phase`` identifies the checkpoint that produced the snapshot:
    ``prompt`` (user submitted), ``thinking`` (a thinking block finished),
    ``round`` (provider usage for a completed model call), ``tool_result``
    (a tool result was appended), or ``final`` (turn complete).
    """

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated: bool
    phase: str


@dataclass
class SubAgentStarted:
    """Emitted when a sub-agent run begins."""

    task_id: str
    agent_name: str
    pool_name: str
    task: str
    data_sensitivity: str = "public"
    egress: str = "unrestricted"


@dataclass
class SubAgentProgress:
    """Emitted on meaningful sub-agent activity changes."""

    task_id: str
    agent_name: str
    activity: str
    status: str  # "running" | "done" | "error"


@dataclass
class SubAgentCompleted:
    """Emitted when a sub-agent run finishes."""

    task_id: str
    agent_name: str
    status: str  # "done" | "error"
    full_text: str
    # Most recent todo list written by the sub-agent, if any.
    todos: List[dict] = field(default_factory=list)
    data_sensitivity: str = "public"
    egress: str = "unrestricted"
    egress_withheld: bool = False
    redactions: Dict[str, int] = field(default_factory=dict)


@dataclass
class SubAgentEvent:
    """Wraps a raw inner sub-agent event with the owning run's identity.

    Carried over the WebSocket so clients can demux live sub-agent activity
    (streaming text, thinking, tool calls) by ``task_id``.
    """

    task_id: str
    agent_name: str
    event: Any


@dataclass
class ProfileData:
    system_prompt: str
    manifest: ProfileManifest
    permission_enforcer: ProfilePermissionEnforcer


@dataclass
class HostConfig:
    name: str
    url: str
    active: bool = False
    default_model: Optional[str] = None
    large_model: Optional[str] = None
    small_model: Optional[str] = None
    registered_models: Dict[str, str] = field(default_factory=dict)


@dataclass
class TodoItem:
    """Represents a single todo item with content, status, and priority."""

    content: str
    status: str  # pending, in_progress, completed, cancelled
    priority: str  # high, medium, low


@dataclass
class TodoListState:
    """Current state of the agent's todo list with computed counts.

    Used for rendering the todo widget in the TUI. Provides a clean snapshot
    of all items and their status breakdown.
    """

    items: List[TodoItem] = field(default_factory=list)
    last_updated: str = ""
    total_count: int = 0
    pending_count: int = 0
    in_progress_count: int = 0
    completed_count: int = 0
    cancelled_count: int = 0


@dataclass
class SubAgentRun:
    """Live record of a single dispatched sub-agent run.

    ``events`` collects every ``AgentEvent`` yielded by the sub-agent's
    ``Agent.process()`` in arrival order so the TUI can replay / render the
    work in real time. ``status`` is one of ``running``, ``done``, ``error``.
    ``todos`` holds the most recent todo list written by the sub-agent via
    ``builtin__todowrite``; the tree node UI reflects this in real time.

    Egress fields:
    - ``raw_full_text`` retains the local/raw final text for TUI display.
    - ``egress_text`` is the safe text that may cross into dispatch result,
      API frames, and persisted activity.
    """

    task_id: str
    agent_name: str
    task: str
    pool_name: str = "default"
    status: str = "running"
    activity: str = ""
    events: List[Any] = field(default_factory=list)
    full_text: str = ""
    started_at: str = ""
    todos: List[dict] = field(default_factory=list)
    data_sensitivity: str = "public"
    egress: str = "unrestricted"
    task_sensitivity: str = ""
    raw_full_text: str = ""
    egress_text: str = ""
    egress_withheld: bool = False
    redactions: Dict[str, int] = field(default_factory=dict)
    # Internal, non-serialized handle to the resolved EgressConfig. Used by
    # local sinks (e.g. the API todo relay) to sanitize metadata consistently
    # with the agent that produced it.
    egress_config: Any = field(default=None, repr=False, compare=False)


class AgentRole(Enum):
    SEARCH = "search"
    READ = "read"
    WRITE = "write"
    PLAN = "plan"


class ChatCompletionMessage(BaseModel):
    role: str
    content: Any = ""
    name: Optional[str] = None


class ChatCompletionRequest(BaseModel):
    model: Optional[str] = None
    messages: List[ChatCompletionMessage]
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    stream: Optional[bool] = False
    top_p: Optional[float] = None
    n: Optional[int] = None
    stop: Optional[Any] = None
