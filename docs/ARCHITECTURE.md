# Oli-Bot Architecture & Diagrams

## System Architecture

```mermaid
flowchart TD
    User["User Terminal<br/>(Textual TUI Application)"]
    Chat["chat.py (Textual client)<br/>- User input and commands<br/>- Markdown rendering<br/>- Session UI"]
    Service["service/ (shared harness)<br/>- ServiceRuntime construction/state<br/>- TurnRunner lifecycle/persistence<br/>- Single dispatch handler"]
    AgentNode["Agent (agent.py)<br/>- Process user input<br/>- Generate tool calls<br/>- Aggregate results<br/>- Maintain context"]
    Tools["Tool Manager (tools/*)<br/>- read_file<br/>- write_file<br/>- run_command<br/>- websearch<br/>- arxiv (search/metadata/read/download)<br/>- notebook<br/>- dispatch"]
    Perm["Permission System<br/>(mcp_client.py + profiles/perm)<br/>- Validate actions<br/>- Grant/deny<br/>- Session tracking<br/>- Audit logging<br/>- Workspace scope"]
    Backend["Backend Abstraction (backend.py)<br/>- Unified interface<br/>- Streaming aggregation<br/>- Tool call parsing<br/>- Token management"]
    Ollama["Ollama (Local)"]
    OpenAI["OpenAI (Remote)"]
    HF["HuggingFace (Remote/Local)"]
    TUI["TUI Display<br/>- Markdown rendering<br/>- Streaming updates<br/>- Status indicators"]
    SessionStore["Session Persistence<br/>~/.config/oli/sessions/<br/>(JSON + metadata)"]

    Private["PrivateServer subprocess<br/>loopback port + random token"]
    API["oli-server API<br/>REST + stateful WS /v1/chat"]

    User --> Chat -->|"OliClient: REST commands + WS frames"| API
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
    Proc["agent.py: Process Message<br/>- Add to conversation history<br/>- Generate system prompt<br/>- Format for LLM"]
    Stream["backend.py: Stream LLM Response<br/>- Connect to backend (Ollama/OpenAI)<br/>- Stream tokens<br/>- Buffer tool calls"]
    Tok["Display tokens in TUI"]
    ParseCalls["Parse Tool Calls<br/>- Extract function calls<br/>- Validate schema"]
    PermCheck["Permission Check (permissions.py)<br/>- Tool enabled in profile?<br/>- Workspace boundary OK?<br/>- User approval needed?"]
    DenyErr["Error"]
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
    PermCheck -->|"DENY"| DenyErr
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
    PC["Permission Check (3-layer model)"]
    PL["Profile Level<br/>manifests<br/>allow/deny"]
    SL["Session Level<br/>Runtime<br/>approvals"]
    TLC["Tool-Level Checks<br/>- SSRF validation (web tools)<br/>- Shell allowlist (shell tool)<br/>- Sensitive files blocklist<br/>- Workspace boundary check<br/>- Path traversal detection"]
    PassFail{"PASS or FAIL?"}
    FailDeny["Deny tool call, warn user"]
    Need["Need approval?<br/>(e.g., write file)"]
    Prompt["Prompt User"]
    Grant["GRANT"]
    PromptDeny["DENY"]
    ExecGate["EXECUTE"]
    ExecTool["Execute Tool<br/>Get Result"]

    TC --> PC
    PC --> PL
    PC --> SL
    PL --> TLC
    SL --> TLC
    TLC --> PassFail
    PassFail -->|FAIL| FailDeny
    PassFail -->|PASS| Need
    Need -->|Yes| Prompt
    Need -->|No| ExecGate
    Prompt -->|Yes| Grant
    Prompt -->|No| PromptDeny
    Grant --> ExecTool
    PromptDeny --> ExecTool
    ExecGate --> ExecTool
```

---

## Backend Selection Logic

```mermaid
flowchart TD
    subgraph Priority["Backend Selection (Priority Order)"]
        P1["1. Command-line flag<br/>python chat.py --backend openai"]
        P2["2. Environment variable<br/>OLI_BACKEND=openai"]
        P3["3. .env file<br/>OLI_BACKEND=ollama"]
        P4["4. Config file (~/.config/oli/settings.json)<br/>backend = transformers"]
        P5["5. Session setting (if resuming)<br/>Load from session metadata"]
        P6["6. Default (Ollama)<br/>http://localhost:11434"]
        P1 -->|if unset| P2
        P2 -->|if unset| P3
        P3 -->|if unset| P4
        P4 -->|if unset| P5
        P5 -->|if unset| P6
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
        Raw["Raw event stream<br/>kept in SubAgentRun<br/>for local TUI"]
    end

    subgraph Return["Return boundary"]
        Policy{"egress policy"}
        SafeText["Safe projection<br/>- dispatch result<br/>- API/WS frames<br/>- activity record<br/>- session JSON"]
        Redact["redact-on-return:<br/>header + redacted text<br/>(secrets/PII/paths)"]
        Receipt["local-only:<br/>receipt, withheld=true"]
        Free["unrestricted:<br/>full text"]
        Policy --> Free
        Policy --> Redact
        Policy --> Receipt
    end

    KeepLocal --> Backend
    KeepAll --> Backend
    Backend --> Raw
    Raw --> Policy
    Free --> SafeText
    Redact --> SafeText
    Receipt --> SafeText
```

`stream_sub_agent_run()` folds the raw stream into a `SubAgentRun` (local
display only), emits safe `SubAgentStarted`/`SubAgentProgress`/`SubAgentCompleted`
events to the API queue, and returns the safe text used by
`run_agent_dispatch()`. Todos, progress labels, tool parameters/results,
errors, and partial streamed text all pass through the same policy. Pre-dispatch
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
    GenCall["Agent generates tool call:<br/>{'tool': 'builtin__read_file',<br/>'parameters': {'file_path': '/path/to/file.txt'}}"]
    Dispatch["tools/manager.py<br/>Dispatch to handler"]
    LoadH["Load handler module"]
    Exists{"Exists?"}
    ErrNF["Return error<br/>'Tool not found'"]
    Perm["Permission Check<br/>- Profile allows tool?<br/>- Session grant exists?<br/>- Tool-level checks pass?"]
    ErrPerm["Return error<br/>'Permission denied'"]
    Val["Validate Parameters<br/>- Schema validation<br/>- Type checking<br/>- Required fields"]
    ErrVal["Return error<br/>'Invalid parameters'"]
    Run["Execute Tool Function<br/>- Run implementation<br/>- Capture output<br/>- Handle errors"]
    Fmt["Format Result<br/>- Convert to string<br/>- Truncate if needed<br/>- Sanitize sensitive data"]
    Ret(["Return result to Agent"])

    GenCall --> Dispatch
    Dispatch --> Exists
    Dispatch --> LoadH
    Exists -->|Yes| Perm
    Exists -->|No| ErrNF
    Perm -->|Allowed| Val
    Perm -->|Denied| ErrPerm
    Val -->|Valid| Run
    Val -->|Invalid| ErrVal
    Run --> Fmt --> Ret
```

---

## Workspace Scoping

```mermaid
flowchart TD
    W["Workspace: /home/user/project<br/>(Set via /workspace set /home/user/project)"]
    Check["All file operations checked"]
    OK["Allowed Paths<br/>✅ /home/user/project/file.txt<br/>✅ /home/user/project/data/input.csv<br/>✅ /home/user/project/../project/file.txt<br/>(normalized to within workspace)"]
    Bad["Denied Paths<br/>❌ /etc/passwd<br/>❌ /home/user/private/secret.key<br/>❌ /home/user/project/../../etc/hosts<br/>(resolves outside workspace)<br/>❌ ~/.ssh/id_rsa<br/>(sensitive file)"]

    W --> Check
    Check --> OK
    Check --> Bad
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
    Profiles["profiles/ (custom)"]
    A1["my-analyst/"]
    A1J["profile.json"]
    A1S["SKILLS.md"]
    A1A["AGENTS.md"]
    R1["my-researcher/"]
    R1J["profile.json"]
    R1S["SKILLS.md"]
    R1A["AGENTS.md"]

    Root --> Settings
    Root --> Hosts
    Root --> Sessions
    Sessions --> S1
    Sessions --> S2
    Sessions --> S3
    Root --> Profiles
    Profiles --> A1
    A1 --> A1J
    A1 --> A1S
    A1 --> A1A
    Profiles --> R1
    R1 --> R1J
    R1 --> R1S
    R1 --> R1A
```

---

## Textual TUI Component Hierarchy

```mermaid
flowchart TD
    App["App (ChatApp)<br/>- Main Textual application<br/>- Event loop management<br/>- Screen stack"]
    Primary["PrimaryScreen"]
    ModeBar["ModeBar"]
    ConfigModal["ConfigModal"]
    Palette["Command Palette"]
    ChatDisp["Chat Display (scrollable)"]
    UserInput["User Input (editable)"]
    StatusBar["Status Bar (info)"]
    ContextDisp["Context Display (model/profile)"]

    App --> Primary
    App --> ModeBar
    App --> ConfigModal
    App --> Palette
    Primary --> ChatDisp
    Primary --> UserInput
    Primary --> StatusBar
    Primary --> ContextDisp
```

---

## Useful Architecture Patterns

| Pattern             | Usage                | Location         |
| ------------------- | -------------------- | ---------------- |
| **Factory**         | Backend creation     | backend.py       |
| **Strategy**        | Tool implementations | tools/\*.py      |
| **Observer**        | Textual events       | views.py         |
| **Builder**         | Config precedence    | settings.py      |
| **Adapter**         | Backend interface    | backends/        |
| **Registry**        | Tool management      | tools/manager.py |
| **Template Method** | Agent processing     | agent.py         |

---

## Deployment Architecture

```mermaid
flowchart TD
    subgraph dev["Local Development"]
        U1["User"] --> T1["Terminal"] --> C1["chat.py"] --> O1["Ollama (local)"]
    end
    subgraph team["Team with Pool"]
        Us["Users"] --> RootT["chat.py (root)"]
        RootT --> An["Analyst (OpenAI)"]
        RootT --> Se["Search (TF)"]
        RootT --> Co["Coder (Local)"]
    end
    subgraph docker["Docker Container"]
        Cont["Container"] --> C3["chat.py"]
        C3 --> OA["OpenAI API"]
        C3 --> HFInf["HF Inference API"]
    end
    subgraph hybrid["Hybrid (Local + Cloud)"]
        U4["User"] --> R4["chat.py (Ollama root)"]
        R4 --> Quick["Quick tasks (GPT)"]
        R4 --> Slow["Slow tasks (HF)"]
        R4 --> Loc["Local analysis"]
    end
```

This comprehensive architecture reference provides a complete understanding of how oli-bot components interact, data flows through the system, and key decision points in execution paths.
