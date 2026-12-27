# Oli-Bot Architecture & Diagrams

## System Architecture

```mermaid
flowchart TD
    User["User Terminal<br/>(Textual TUI Application)"]
    Chat["Textual frontend (chat.py)<br/>- User input and commands<br/>- Markdown rendering<br/>- Session UI"]
    Service["service/ (shared harness)<br/>- ServiceRuntime construction/state<br/>- TurnRunner lifecycle/persistence<br/>- Single dispatch handler"]
    AgentNode["Agent (agent.py)<br/>- Process user input<br/>- Generate tool calls<br/>- Aggregate results<br/>- Maintain context"]
    Tools["Tool Manager (tools/*)<br/>- read_file<br/>- write_file<br/>- run_command<br/>- websearch<br/>- arxiv (search/metadata/read/download)<br/>- notebook<br/>- dispatch"]
    Perm["Permission System<br/>(tools/permissions.py + sessions.py + profiles/)<br/>- Profile/session/workspace gates<br/>- Offline and dry-run checks"]
    Backend["Backend Abstraction (backends/)<br/>- Unified interface<br/>- Streaming aggregation<br/>- Tool call parsing<br/>- Token management"]
    Ollama["Ollama (Local)"]
    OpenAI["OpenAI (Remote)"]
    HF["HuggingFace (Remote/Local)"]
    TUI["TUI Display<br/>- Markdown rendering<br/>- Streaming updates<br/>- Status indicators"]
    SessionStore["Session Persistence<br/>~/.config/oli/sessions/<br/>(JSON + metadata)"]

    Private["PrivateServer subprocess<br/>loopback port + random token"]
    API["oli-server API<br/>REST + stateful WS /v1/chat"]

    Chat --> Private
    User --> Chat
    Chat -->|"OliClient: REST commands + WS frames"| API
    Private -->|"spawn + supervise"| API
    API --> Service --> AgentNode
    AgentNode --> Tools
    AgentNode --> Perm
    Tools --> Backend
    Backend --> Ollama
    Backend --> OpenAI
    Backend --> HF
    API -->|"text/tool/permission/question/sub-agent frames"| Chat
    Chat --> TUI
    Service -->|"session JSON"| SessionStore
```

---

## Private client/server path

The Textual TUI uses this path exclusively. It starts and supervises a private
loopback-only `oli-server`; it does not construct a second local agent/runtime.

```mermaid
flowchart LR
    Frontend["Textual frontend<br/>chat.py + commands.py + stream.py<br/>OliClient"]
    Private["PrivateServer<br/>free loopback port + random token<br/>health wait + process-group cleanup"]
    API["oli-server subprocess<br/>FastAPI REST + WS /v1/chat"]
    Runtime["ServiceRuntime / TurnRunner<br/>shared agent, tools, MCP, sessions"]
    Log["private-server.log<br/>child stdout + stderr"]

    Frontend -->|"typed REST commands"| API
    Frontend -->|"authenticated WebSocket frames"| API
    Private -->|"spawn + environment token"| API
    Private --> Log
    API --> Runtime
    API -->|"text/tool/permission/question/sub-agent frames"| Frontend
```

`ClientEvent.turn_id` is local to the client and lets the frontend ignore late
frames from an interrupted turn. Inner sub-agent `done` frames carry `task_id`
and do not clear the root turn ID. The server remains the sole owner of the
agent, tool execution, workspace, MCP children, and persisted sessions.

The WebSocket `load` action rebinds a connection to a saved session without
erasing it; `clear` remains destructive. Root `done` is emitted after session
persistence, so the TUI can immediately reload authoritative history and usage.
Startup and reconnect pump events while awaiting `loaded`/`cleared`
acknowledgements, avoiding a single-consumer deadlock.

For management mutations, `OliClient` sends `X-Oli-Session-ID`. The server
creates a lazy connection-scoped `ServiceOperations` facade and loads that
session only after acquiring the process turn lock. This lets mode, profile,
session, and server commands preserve the latest socket-persisted history
without sharing mutable conversation state between WebSocket clients.

## Data Flow Diagram

```mermaid
flowchart TD
    Input(["User Input"])
    Parse["chat.py: Parse Input<br/>- Command vs. message<br/>- Session context lookup"]
    CmdQ{"Is it a command?<br/>(/help, /config, etc.)"}
    ExecCmd["Execute Command Handler"]
    DispCmd["Display Result"]
    Proc["service/turns.py + agent.py: Process Message<br/>- Add to conversation history<br/>- Generate system prompt<br/>- Format for LLM"]
    Stream["backends/: Stream LLM Response<br/>- Connect to backend (Ollama/OpenAI)<br/>- Stream tokens<br/>- Buffer tool calls"]
    Tok["Display tokens in TUI"]
    ParseCalls["Parse Tool Calls<br/>- Extract function calls<br/>- Validate schema"]
    PermCheck["Permission Check (permissions.py)<br/>- Tool enabled in profile?<br/>- Workspace boundary OK?<br/>- User approval needed?"]
    DenyErr["Return error to agent"]
    Route["tools/manager.py<br/>Route to tool"]
    Exec["tools/*.py<br/>Execute tool<br/>(files, shell, web)"]
    Agg["Aggregate Result<br/>into context"]
    ContQ{"Continue Loop?"}
    Final["Store Result<br/>Save Session<br/>Display Final Response"]

    Input --> Parse --> CmdQ
    CmdQ -->|Yes| ExecCmd --> DispCmd
    CmdQ -->|No| Proc --> Stream
    Stream --> Tok
    Stream --> ParseCalls
    ParseCalls --> PermCheck
    PermCheck -->|"DENY"| DenyErr --> Agg
    PermCheck -->|"GRANT"| Route
    Route --> Exec
    Exec --> Agg
    Agg --> ContQ
    ContQ -->|"YES (repeat from Stream LLM Response)"| Stream
    ContQ -->|NO| Final
```

## Permission Flow Diagram

```mermaid
flowchart TD
    TC(["Tool Call Generated by Agent"])
    Registry{"Registered tool?"}
    Unknown["Return unknown-tool error"]
    Profile{"Profile manifest allows?"}
    ProfileDeny["Return profile-denied error"]
    Session{"Workspace/sensitive prompt required?"}
    Prompt["TUI modal or WebSocket permission_request"]
    Decision{"User decision"}
    Deny["Return permission-denied error"]
    Offline{"Offline mode blocks network tool?"}
    OfflineDeny["Return offline-denied error"]
    Dry{"Dry-run covers destructive action?"}
    Preview["Return dry-run preview"]
    Execute["Execute tool and truncate result"]

    TC --> Registry
    Registry -->|No| Unknown
    Registry -->|Yes| Profile
    Profile -->|No| ProfileDeny
    Profile -->|Yes| Session
    Session -->|Yes| Prompt --> Decision
    Decision -->|Deny| Deny
    Decision -->|Once/session| Offline
    Session -->|No| Offline
    Offline -->|Yes| OfflineDeny
    Offline -->|No| Dry
    Dry -->|Yes| Preview
    Dry -->|No| Execute
```

Structural SSRF and shell-command validation also applies inside the relevant tool handlers. REST auto-approves required prompts with process-lifetime `session` grants; WebSocket clients prompt by default.

---

## Backend Selection Logic

```mermaid
flowchart TD
    subgraph Priority["Backend Selection (Priority Order)"]
        P1["1. Declared defaults"]
        P2["2. SDK-standard environment<br/>(supported fallback fields)"]
        P3["3. OLI_* environment + .env"]
        P4["4. ~/.config/oli/settings.json"]
        P5["5. Explicit constructor kwargs<br/>and CLI runtime overrides"]
        P1 -->|"overridden by"| P2
        P2 -->|"overridden by"| P3
        P3 -->|"overridden by"| P4
        P4 -->|"overridden by"| P5
    end
    subgraph Supported["Supported Backends"]
        B1["ollama - Local via HTTP"]
        B2["openai - OpenAI API"]
        B3["huggingface - HF Inference API"]
        B4["transformers - Local HF models"]
    end
```

---

## Agent Pooling Architecture

```mermaid
flowchart TD
    Root["Root Agent<br/>- Received user task<br/>- Decides dispatch plan<br/>- Aggregates results"]
    Load["Load agents.yaml"]
    Dispatch["builtin__dispatch<br/>(tool call)"]
    Analyst["Analyst Agent<br/>Local Ollama"]
    Searcher["Searcher Agent<br/>OpenAI gpt-4"]
    Coder["Coder Agent<br/>Remote HF"]
    Agg["Results aggregated<br/>(execute in parallel)<br/>- Analyst result: {...}<br/>- Searcher result: {...}<br/>- Coder result: {...}"]
    RootProc["Root agent processes results"]
    Final["Return final response to user"]

    Root -->|"Can dispatch?"| Load
    Root -->|Yes| Dispatch
    Dispatch --> Analyst
    Dispatch --> Searcher
    Dispatch --> Coder
    Analyst -->|execute in parallel| Agg
    Searcher -->|execute in parallel| Agg
    Coder -->|execute in parallel| Agg
    Agg --> RootProc --> Final
```

### Egress / sensitivity-aware boundary

Each delegate entry resolves an `EgressConfig` at pool build time from its
`data_sensitivity`, `egress`, and backend trust zone. The boundary applies on
both sides of the sub-agent run:

```mermaid
flowchart LR
    subgraph Ingress["Ingress (tools handed to sub-agent)"]
        All["All tool definitions<br/>(built-ins + MCP)"]
        Filt{"requires network restriction?<br/>(local-only or<br/>confidential/restricted)"}
        KeepLocal["Keep local stdio MCP<br/>+ non-network built-ins"]
        KeepAll["Keep full tool set"]
        All --> Filt
        Filt -->|yes| KeepLocal
        Filt -->|no| KeepAll
    end

    subgraph Run["Sub-agent execution"]
        Backend["Model backend<br/>(must be local/trusted<br/>for confidential/restricted)"]
        Events["Sub-agent event stream<br/>sanitized before return"]
    end

    subgraph Return["Return boundary"]
        Policy{"egress policy"}
        SafeText["Safe projection<br/>- dispatch result<br/>- API/WS frames and TUI viewer<br/>- activity record<br/>- session JSON"]
        Redact["redact-on-return:<br/>header + redacted text<br/>(secrets/PII/paths)"]
        Receipt["local-only:<br/>receipt, withheld=true"]
        Free["unrestricted:<br/>full text"]
        Policy --> Free
        Policy --> Redact
        Policy --> Receipt
    end

    KeepLocal --> Backend
    KeepAll --> Backend
    Backend --> Events
    Events --> Policy
    Free --> SafeText
    Redact --> SafeText
    Receipt --> SafeText
```

`stream_sub_agent_run()` folds the stream into server-side run state, emits safe
`SubAgentStarted`/`SubAgentProgress`/`SubAgentCompleted` events to the API queue,
and returns the safe text used by `run_agent_dispatch()`. Todos, progress labels,
tool parameters/results, errors, and partial streamed text all pass through the
same policy. Only the safe projection reaches the TUI for non-unrestricted runs.
Pre-dispatch
rejections (task `sensitivity` above the agent's level) emit the same safe
lifecycle instead of disappearing. The shared `MCPClientManager` offline flag
is never mutated, so concurrent public and sensitive runs keep independent
tool surfaces.

---

## Live Token Accounting

The agent emits a `TokenCount` snapshot (not a delta) at every point where the
request context changes, so a UI can show the current context size without
waiting for the run to finish. `oli_bot/tokens.py` uses `tiktoken` when it can
resolve an encoding for the active model, falls back to a generic BPE encoding
for unknown/local model names, and finally to the `~chars/4` heuristic; the
`estimated` flag drives the `~` prefix in the TUI.

```mermaid
sequenceDiagram
    participant U as User
    participant T as TUI
    participant A as Agent
    participant B as Backend
    U->>T: submit message
    T->>A: process(messages)
    A-->>T: TokenCount(phase="prompt")
    A->>B: stream_generate()
    B-->>A: ThinkingChunk*
    B-->>A: TextChunk*
    A-->>T: TokenCount(phase="thinking")
    B-->>A: ToolCallChunk*
    A-->>T: ToolCallExecuting / ToolCallResult
    A-->>T: TokenCount(phase="tool_result")
    B-->>A: UsageChunk (exact round usage)
    A-->>T: TokenCount(phase="round")
    A->>B: next round / final stream
    A-->>T: TokenCount(phase="final")
    A-->>T: UsageEvent (cumulative run) + Done
```

`UsageEvent` remains the cumulative billed total for the run (persisted in
session JSON and returned by the REST API); `TokenCount` is the live context
size (rendered in the TUI status bar and relayed as `token_count` WebSocket
frames). `UsageChunk` is the terminal stream event — the agent stops waiting
for the provider to close the socket once it arrives. A round that emits no
answer (neither text nor a tool call) is retried once, then surfaced as an
explicit empty-response `Error` instead of a misleading backend-availability
message.

---

## Voice Mode Loop

`/voice` toggles a background `@work(exclusive=False)` worker (`_run_voice_loop`)
that feeds transcribed text into the same client outgoing queue as typed input.
All audio I/O is blocking and offloaded via `asyncio.to_thread` so the Textual
event loop never stalls. Everything is local — no network calls.

```mermaid
flowchart TD
    V["/voice (typed)"]
    H["_handle_voice()"]
    On["voice OFF → ON:<br/>create VoiceEngine (lazy)<br/>create threading.Event<br/>start _run_voice_loop() as background worker"]
    Off["voice ON → OFF:<br/>set _voice_stop_event"]
    Loop["_run_voice_loop()<br/>(while self._voice_active)"]
    Mount["mount '🎙 Listening…'"]
    Rec["engine.record(stop_event)"]
    StopRet["return None<br/>(stop_event.set() mid-recording,<br/>checked every audio frame)"]
    Widget["remove listening widget"]
    Res{"audio_path or None"}
    Trans["engine.transcribe(audio_path)<br/>(faster-whisper)"]
    Msg["_handle_user_message(text)"]
    Pipe["normal client pipeline<br/>(outgoing queue + server tool loop)"]
    Poll["poll _response_active() until False"]
    Speak["engine.speak(last_assistant_message)<br/>(Piper TTS)"]

    V --> H
    H -->|"voice OFF → ON"| On
    H -->|"voice ON → OFF"| Off
    On --> Loop
    Off -.->|"interrupts recording"| Rec
    Loop --> Mount
    Mount --> Widget
    Mount --> Rec
    Rec --> StopRet
    Rec --> Res
    StopRet --> Res
    Res -->|"None (silence) → loop back"| Loop
    Res -->|audio_path| Trans
    Widget --> Trans
    Trans --> Msg
    Msg --> Pipe
    Pipe --> Poll
    Poll --> Speak
    Speak -->|"loop back to Listening… if still active"| Loop
```

Key points:

- **Immediate interruption** — `VoiceEngine.record()` polls the shared
  `threading.Event` every audio frame, so toggling `/voice` off during an
  in-progress recording returns `None` right away instead of waiting out the
  silence/max-duration timeout (`SILENCE_TIMEOUT_MS` / `MAX_RECORD_SECONDS`).
- **Shares the normal pipeline** — transcribed text is fed through
  `_handle_user_message`, so tool calls, permission prompts, and session
  persistence all behave exactly as they do for typed input.
- **Lazy model loading** — `VoiceEngine.load()` (Whisper, Piper, WebRTC VAD)
  only runs on first activation, keeping TUI startup fast.
- **Also stopped on app exit** — `on_unmount` clears `_voice_active` and sets
  the stop event so a lingering recording doesn't block shutdown.

---

## State Machine: Chat Session

```mermaid
flowchart TD
    Start((Start))
    New["New Session<br/>(or Resume)"]
    Wait["Wait for User Input"]
    Kind{"Input type"}
    Cmd["Command"]
    Msg["Message"]
    Hist["Add to History"]
    Gen["Generate LLM Response<br/>(streaming)"]
    ParseT["Parse Tool Calls<br/>(if any)"]
    HasTools{"Tool calls?"}
    ExecT["Execute Tools"]
    DispR["Display Response"]
    Save["Save Session<br/>Update history"]
    Cont{"Continue loop?"}
    Exit((Exit))
    Closed["Session Closed"]

    Start --> New --> Wait
    Wait --> Kind
    Kind -->|Command| Cmd
    Kind -->|Message| Msg --> Hist --> Gen
    Cmd --> Gen
    Gen --> ParseT --> HasTools
    HasTools -->|Yes| ExecT --> Save
    HasTools -->|No| DispR --> Save
    Save --> Cont
    Cont -->|"Yes (Loop)"| Wait
    Cont -->|No| Exit --> Closed
```

---

## Configuration Precedence (Lowest to Highest)

```mermaid
flowchart TD
    Chain["Configuration Precedence Chain<br/>(Lowest to Highest)"]
    D1["1. Declared defaults<br/>backend = ollama<br/>url = http://localhost:11434"]
    D2["2. SDK-standard environment<br/>$OPENAI_API_KEY / $OPENAI_BASE_URL<br/>$HUGGINGFACE_API_KEY / $HF_TOKEN<br/>(API-key fields only)"]
    D3["3. OLI_* environment + .env<br/>$OLI_BACKEND, $OLI_MODEL,<br/>$OLI_OPENAI_API_KEY, .env lines"]
    D4["4. ~/.config/oli/settings.json<br/>(settings.json beats env; empty API-key<br/>strings fall through to env)"]
    D5["5. Explicit constructor kwargs<br/>AppConfig(...) / Agent(config=...)<br/>(HIGHEST — e.g. persisted model<br/>overrides from /model set-large)"]

    Chain --> D1
    D1 -->|"overridden by"| D2
    D2 -->|"overridden by"| D3
    D3 -->|"overridden by"| D4
    D4 -->|"overridden by"| D5
```

---

## Tool Execution Flow

```mermaid
flowchart TD
    GenCall["Agent generates built-in tool call"]
    Gate["tools/permissions.py<br/>Unified permission gate"]
    Exists{"Registered and allowed?"}
    Err["Return structured error"]
    Run["Execute registered handler<br/>Keyword arguments checked by Python"]
    TypeErr{"Unexpected argument or handler error?"}
    TypeMessage["Return actionable argument error<br/>or execution error"]
    Fmt["Convert result to string<br/>and apply model-tier truncation"]
    Ret(["Return result to Agent"])

    GenCall --> Gate --> Exists
    Exists -->|No| Err --> Ret
    Exists -->|Yes| Run --> TypeErr
    TypeErr -->|Yes| TypeMessage --> Ret
    TypeErr -->|No| Fmt --> Ret
```

MCP tools follow the MCP client's registration and call path rather than this built-in handler registry.

---

## Workspace Scoping

```mermaid
flowchart TD
    W["Workspace: /home/user/project<br/>(Set via /workspace set /home/user/project)"]
    Check{"Read/shell path checked"}
    OK["Inside workspace and not sensitive<br/>✅ /home/user/project/file.txt<br/>✅ /home/user/project/data/input.csv"]
    Prompt["Permission required<br/>⚠ Outside workspace<br/>⚠ Sensitive file or glob pattern"]
    Decision{"Approved?"}
    Allow["Allow once or grant session scope"]
    Deny["Return permission-denied error"]

    W --> Check
    Check -->|Ordinary inside path| OK
    Check -->|Outside or sensitive| Prompt --> Decision
    Decision -->|Yes| Allow
    Decision -->|No| Deny
```

---

## Error Handling Flow

```mermaid
flowchart TD
    Err["Error Occurs in Tool"]
    Type{"Error Type?"}
    UserErr["User Error"]
    ToolErr["Tool Error"]
    SysErr["System Error"]
    Show["Show in chat"]
    Log["Log to backend<br/>ndjson logs"]
    Crash["Crash recovery"]
    Fatal{"Fatal?"}
    Retry["Continue or retry?"]
    Save["Save session<br/>Return error message"]

    Err --> Type
    Type -->|User Error| UserErr --> Show
    Type -->|Tool Error| ToolErr --> Log
    Type -->|System Error| SysErr --> Crash --> Fatal
    Show --> Retry
    Show --> Save
```

---

## Session File Structure

```mermaid
flowchart LR
    Root["~/.config/oli/"]
    Settings["settings.json<br/>Global settings"]
    Hosts["hosts.json<br/>Multi-server config (UpstreamManager)"]
    Sessions["sessions/"]
    S1["550e8400-e29b-41d4.json"]
    S2["6ba7b810-9dad-11d1.json"]
    S3["..."]
    BuiltInProfiles["oli_bot/profiles/<br/>Bundled profiles"]

    Root --> Settings
    Root --> Hosts
    Root --> Sessions
    BuiltInProfiles --> BundledNote["Each profile may contain<br/>AGENTS.md, SKILLS.md, profile.json"]
    Sessions --> S1
    Sessions --> S2
    Sessions --> S3
```

---

## Textual TUI Component Hierarchy

```mermaid
flowchart TD
    App["OliBot (oli_bot/chat.py)<br/>Textual app and client supervisor"]
    Base["Frontend support<br/>chat_base.py + commands.py"]
    Stream["TurnStream / SubAgentFrameReducer<br/>oli_bot/stream.py"]
    Client["OliClient + PrivateServer<br/>client.py + server.py"]
    Log["#chat-log<br/>messages + ToolCallsPanel"]
    Input["#chat-input"]
    Panels["#top-bar + #status-bar<br/>#todo-panel + #sub-agent-tree"]
    Modals["Modal screens<br/>permission/question/config/model/server/session/MCP/workspace"]

    App --> Base
    App --> Stream
    App --> Client
    App --> Log
    App --> Input
    App --> Panels
    App --> Modals
    Stream --> Log
```

---

## Useful Architecture Patterns

| Pattern             | Usage                | Location         |
| ------------------- | -------------------- | ---------------- |
| **Factory**         | Backend creation     | backends/        |
| **Strategy**        | Tool implementations | tools/*.py       |
| **Observer**        | Textual/client events | chat.py, stream.py |
| **Builder**         | Config precedence    | settings.py      |
| **Adapter**         | Backend interface    | backends/        |
| **Registry**        | Tool management      | tools/manager.py |
| **Template Method** | Agent processing     | agent.py         |

---

## Deployment Architecture

```mermaid
flowchart TD
    subgraph local["Local TUI"]
        User["User"] --> TUI["oli Textual frontend"]
        TUI --> Private["PrivateServer"]
        Private --> Server["loopback oli-server"]
        Server --> Backend["Configured model backend"]
    end
    subgraph pool["Optional agent pool"]
        Server --> Root["Root agent"]
        Root --> LocalAgent["Local sub-agent"]
        Root --> RemoteAgent["Remote sub-agent"]
    end
    subgraph docker["Docker"]
        Client["API client"] --> Published["127.0.0.1:9734"]
        Published --> Container["oli-server container"]
        Container --> RemoteBackend["Configured remote/local backend"]
    end
```

The TUI always communicates with its agent through a private loopback server. Standalone API clients use the same REST/WebSocket surface directly. Pool delegates are created inside the server runtime, not as separate frontend processes.
