# API Server

The API server lives in the [`oli_bot/api/`](../oli_bot/api/) package (a FastAPI
app factory in `app.py`, route modules in `routers/`, plus `harness.py`,
`runner.py`, `session_service.py`, `errors.py`, `convert.py`, and `deps.py`).
[`oli_bot/api_server.py`](../oli_bot/api_server.py) is a compatibility shim that
re-exports the same public surface as the historical single module. The server
owns the agent harness used by the TUI's private subprocess and exposes it over
an OpenAI-compatible REST API plus a stateful WebSocket. Any client that speaks the OpenAI wire protocol — the `openai` Python
SDK, `curl`, or a custom HTTP client — can drive the full tool-calling agent,
including built-in tools, MCP servers, profiles, and modes.

## Quick start

The `oli-server` console script starts the server:

```bash
oli-server
```

On startup it prints a banner with the resolved backend, model, mode, profile,
URL, and where the bearer token came from. By default it listens on
`127.0.0.1:9734` (loopback only).

## Authentication

**Every route except `GET /health` requires a bearer token.** A shell-capable
agent reachable without one is a remote code execution surface, so the server
is loopback-only and token-gated by default. If you are upgrading from an
earlier release, existing clients will start receiving `401`.

### Where the token comes from

1. `OLI_API_TOKEN` in the environment — the way to pin a known token for
   containers, process managers, or scripts. Pass it by environment, never on
   a command line, which would leak through `ps`.
2. `~/.config/oli/api_token` (mode `0600`), read when the env var is unset.
3. Otherwise a random token is generated on first start and written to that
   file, so a manually started `oli-server` works without configuration.

The startup banner reports the source (`auth  bearer token from
~/.config/oli/api_token`), never the token itself, and the token is never
written to a log.

### HTTP clients

Send `Authorization: Bearer <token>`:

```bash
curl http://localhost:9734/v1/models -H "Authorization: Bearer $OLI_API_TOKEN"
```

The OpenAI Python SDK takes it as its `api_key`:

```python
import os

from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:9734/v1",
    api_key=os.environ["OLI_API_TOKEN"],
)
```

### WebSocket clients (browsers)

Browsers cannot set request headers on a WebSocket handshake, so the token
travels in the subprotocol list as `oli.token.<token>`:

```javascript
const ws = new WebSocket(`ws://localhost:9734/v1/chat`, [`oli.token.${token}`]);
```

The server echoes that subprotocol back, as RFC 6455 requires. Non-browser
clients may equally send `Authorization: Bearer <token>` on the handshake.

### Origin validation

Cross-origin requests are refused for both HTTP and WebSocket. A request with
an `Origin` header that is not allowed receives `403 Origin not allowed`; a
request with **no** `Origin` at all (curl, the SDK, the TUI) is not a
cross-site browser request and proceeds to the token check.

Allowed origins are:

- Same-origin loopback on the server's own port
  (`http://localhost:9734`, `http://127.0.0.1:9734`, `http://[::1]:9734`).
- Anything listed in `api_server.allowed_origins`
  (`OLI_API_ALLOWED_ORIGINS`, comma-separated), e.g.
  `https://ui.example.com`.

Note that listing an origin only makes the `Origin` check pass. The server does
not send CORS response headers, so a browser page on another origin can open a
**WebSocket** (handshakes are not subject to CORS) but cannot call the HTTP
routes with `fetch()` from that page. Serve a browser UI from the same origin as
the API, or proxy it, if it needs REST access.

### Fail-closed

An unset token never means "no auth": the server refuses every request when
it has no token configured. Loopback binding, token auth, and the Origin check
are independent layers — exposing the server with `--host 0.0.0.0` disables
only the first.

## Server configuration

The server uses the same `AppConfig` as the TUI (see
[CONFIGURE.md](CONFIGURE.md)) for backend, model, offline/dry-run, and profile
settings. The server-specific fields are:

| Setting (env var)                         | Default     | Description                                                                  |
| ----------------------------------------- | ----------- | ---------------------------------------------------------------------------- |
| `api_host` (`OLI_API_HOST`)               | `127.0.0.1` | Bind address. Loopback by default; `0.0.0.0` exposes it to other machines     |
| `api_port` (`OLI_API_PORT`)               | `9734`      | Listen port                                                                  |
| `api_profile` (`OLI_API_PROFILE`)         | `default`   | Profile the API server loads at startup (independent of the TUI's `OLI_DEFAULT_PROFILE`) |
| `api_mode` (`OLI_API_MODE`)               | `agent`     | Mode: `agent` / `ask` / `chat` / `plan`                                      |
| `api_allowed_origins` (`OLI_API_ALLOWED_ORIGINS`) | `""` | Comma-separated browser origins allowed to call the API, on top of loopback  |
| `api_permission_mode` (`OLI_API_PERMISSION_MODE`) | `prompt` | WebSocket permission policy: `prompt` or `auto`; REST always auto-approves |
| `api_permission_timeout` (`OLI_API_PERMISSION_TIMEOUT`) | `120.0` | Seconds before a WebSocket permission prompt denies; `0` waits indefinitely |

The token is not a settings field: it lives in `OLI_API_TOKEN` or the
`api_token` file described above.

`oli-server` accepts flags that **override** `settings.json` and the env:

```bash
oli-server --host 0.0.0.0 --port 9000
oli-server --model llama3.1 --url http://localhost:11434 --profile coder
oli-server --dry-run --no-offline --use-pool
```

`--model`, `--url`, `--profile`, `--dry-run`, `--offline`, `--no-offline`, and
`--use-pool` are applied before the runtime is constructed. An explicit `--url`
also takes precedence over the active saved host in `hosts.json`. With no URL
flag, the saved active host still wins over the default settings URL.

Flags exist because `settings.json` takes precedence over `OLI_*` env vars;
when a saved `api_server.host` would silently beat an environment override (for
example inside a container with a volume-mounted config), only a flag is
guaranteed to win. `--host 0.0.0.0` logs and prints a warning.

Examples:

```bash
OLI_API_TOKEN=secret OLI_API_PORT=9000 OLI_API_MODE=ask oli-server
```

or via the `api_server` section of `~/.config/oli/settings.json`:

```json
{
  "api_server": {
    "host": "127.0.0.1",
    "port": 9000,
    "profile": "researcher",
    "mode": "ask",
    "allowed_origins": "https://ui.example.com"
  }
}
```

Backend selection itself still comes from `OLI_*` / `settings.json`; the flags
above override its model, URL, profile, and runtime gates.

## Typed Python client and private server

`oli_bot.client.OliClient` is an async, UI-independent client for the WebSocket
and management APIs. `oli_bot.server.PrivateServer` owns a loopback-only child
process, a random bearer token, and its log. The token is passed through the
child environment, never its command line. stdin is detached, stdout/stderr go
to `~/.config/oli/logs/private-server.log` by default, and startup waits for
`/health`. Stopping the context kills the child's process group, including MCP
subprocesses; unexpected child exits and parent interpreter exit have cleanup
hooks as well.

```python
import asyncio
from oli_bot.server import PrivateServer

async def main():
    async with PrivateServer(model="llama3.1", offline=True) as server:
        async with server.client() as client:
            turn_id = await client.send("Hello")
            async for event in client.events():
                if event.turn_id != turn_id:
                    continue  # ignore late frames from an older turn
                if event.type == "text_chunk":
                    print(event.text, end="")
                elif event.type == "permission_request":
                    await client.respond_permission(event.data["id"], "deny")
                elif event.type == "question_request":
                    await client.respond_question(event.data["id"], None)
                elif event.type == "done":
                    break

asyncio.run(main())
```

`send` returns a locally assigned turn ID and permits one active turn per
connection. `events()` has one consumer. The client also exposes `interrupt`,
`load`, `clear`, `respond_permission`, `respond_question`, `collect`, and typed
methods for status, mode/model/server, config, profile, session, MCP, workspace,
offline, and dry-run operations. `PrivateServer(..., cwd=...)` defaults to the
caller's current directory so the server derives its default workspace there.

The Textual TUI uses this client/private-server path exclusively. It owns
rendering and interaction only; the subprocess owns the agent, tools, backend,
MCP children, and persisted sessions. Mutating typed-client REST requests send
`X-Oli-Session-ID` with the selected session. The server loads that conversation
inside the mutation's process-wide lock, preventing stale snapshots and
cross-client history overwrites. Read-only requests do not require the header.

## Architecture

- **Stateless REST** — every `POST /v1/chat/completions` request carries the full
  `messages` history and is answered with a complete completion, mirroring real
  OpenAI semantics. The server does not persist conversation state between
  requests.
- **Shared service runtime** — `ServiceRuntime` (in `oli_bot/service/runtime.py`)
  builds the single process-private `Agent`, backend, tool registrations, MCP
  wiring, profile, optional pool, upstream server selection and stores once (by
  `main()` or the app lifespan's `init_state()`). The TUI reaches this runtime
  through its private server rather than constructing it in-process.
  `TurnRunner` owns turn execution and history/persistence;
  this package only translates its events to REST/SSE/WebSocket frames.
- **Serialized runs** — the shared `Agent` is not concurrent-safe, so in-flight
  `Agent.process()` runs are serialized process-wide with an `asyncio.Lock` held
  across `await` points. Concurrent requests queue. (A threading lock would not
  work: it is per-thread reentrant, and all coroutines sharing the event loop
  run on the same thread.)
- **Permission handling** — REST has no interactive channel, so its confirm
  callback auto-defaults to `"session"` for every scope. Those grants last for
  the server process, not just the individual REST request. The stateful WebSocket does have a channel, so
  it prompts the client by default (`permission_request` → `permission_response`)
  and denies on timeout. Offline mode and dry-run gating from `AppConfig` still
  apply unchanged on both surfaces. Set `OLI_API_PERMISSION_MODE=auto` to restore
  auto-approval for WebSocket clients too. A permission timeout of `0` waits
  indefinitely; interrupt and disconnect still cancel and deny the pending call.
  The `builtin__question` tool uses the same connection's `question_request` /
  `question_response` channel in both permission modes.

## Endpoints

### `GET /health`

Liveness probe. Returns `{"status": "ok"}`.

### `GET /v1/models`

Lists the single active model.

```bash
curl http://localhost:9734/v1/models -H "Authorization: Bearer $OLI_API_TOKEN"
```

```json
{
  "object": "list",
  "data": [
    {
      "id": "oli-bot-<model>",
      "object": "model",
      "created": 1730000000,
      "owned_by": "oli"
    }
  ]
}
```

### `POST /v1/chat/completions`

Non-streaming completion:

```bash
curl http://localhost:9734/v1/chat/completions \
  -H "Authorization: Bearer $OLI_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "gpt-4o",
    "messages": [{"role": "user", "content": "List the files in this repo"}]
  }'
```

Request body mirrors the OpenAI schema. `model` is accepted but optional; the
server always uses its configured model. Recognized fields:

- `messages` (required) — array of `{role, content, name?}` messages
- `stream` — `true` for SSE streaming
- `temperature`, `max_tokens`, `max_completion_tokens`, `top_p`, `stop`, `n` —
  accepted for compatibility (the agent loop applies its own config-driven
  sampler defaults)

`content` may be a plain string **or** a list of parts for multimodality:

```json
{
  "messages": [
    {
      "role": "user",
      "content": [
        { "type": "text", "text": "What is in this image?" },
        {
          "type": "image_url",
          "image_url": { "url": "data:image/png;base64,iVBORw0KGgo=..." }
        }
      ]
    }
  ]
}
```

`image_url` parts with `data:` URIs become `ImageAttachment`s and ride through the
tool loop for vision-capable backends. Non-`data:` image URLs degrade to a
textual `[image: <url>]` placeholder.

Non-streaming response:

```json
{
  "id": "chatcmpl-<hex>",
  "object": "chat.completion",
  "created": 1730000000,
  "model": "gpt-4o",
  "choices": [
    {
      "index": 0,
      "message": { "role": "assistant", "content": "The repo contains ..." },
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 18,
    "completion_tokens": 42,
    "total_tokens": 60
  }
}
```

`usage` is the summed per-call usage reported by the backend for the whole
agent run (prompt + completion across every tool-loop round). When the backend
reports no counts, it falls back to a completion-only `~chars/4` estimate.

**Errors** are returned in OpenAI format with HTTP 500:

```json
{
  "error": {
    "message": "The agent produced no response.",
    "type": "server_error",
    "code": "empty_response"
  }
}
```

A failed run (backend error, tool error, empty reply) surfaces as
`code: "agent_error"`; an empty completion uses `code: "empty_response"`.

#### Streaming

Set `"stream": true`. The server returns `text/event-stream` SSE:

```bash
curl -N http://localhost:9734/v1/chat/completions \
  -H "Authorization: Bearer $OLI_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"stream": true, "messages": [{"role": "user", "content": "hi"}]}'
```

```
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}

data: {"id":"chatcmpl-...","choices":[{"index":0,"delta":{"content":"Hello"}}]}

...

data: {"id":"chatcmpl-...","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

Streaming errors cannot change the HTTP status (the stream has already begun), so
a failed run emits one final SSE frame whose payload is `{"error": {...}}` before
`data: [DONE]`.

#### OpenAI Python SDK

```python
import os

from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:9734/v1",
    api_key=os.environ["OLI_API_TOKEN"],
)

resp = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Explain the tool loop"}],
)
print(resp.choices[0].message.content)
```

Streaming works unchanged:

```python
stream = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Count to ten"}],
    stream=True,
)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

### `WS /v1/chat`

A stateful WebSocket for real-time browser UIs. The server maintains a
per-connection `messages` history in the active upstream server's session
namespace (with a legacy `default` fallback for embedders that install a bare
agent without `ServiceRuntime`), so a client sends each next user turn as
`{"content": "...", "session_id": "..."}` and receives every `AgentEvent` back
as a typed JSON frame. `{"action": "load", "session_id": "..."}` replaces the
per-connection history from a saved session without erasing it and replies with
`loaded`; `{"action": "clear"}` resets and persists empty history.
`{"action": "interrupt"}` cancels the in-flight turn: the server emits an
`interrupted` frame followed by `done`, and rolls the partial user turn back out
of the history so the client can resubmit it. Root `done` is sent only after
session persistence completes, so an immediate `GET /v1/sessions/{id}` observes
the completed turn.

The server sends a `{"type": "connected"}` frame on accept, then one frame per
inbound message:

| Frame type            | Payload                                                        |
| --------------------- | -------------------------------------------------------------- |
| `text_chunk`          | `{"text": "..."}` — streamed assistant text                    |
| `thinking`            | `{"text": "..."}` — model reasoning block                      |
| `tool_call_executing` | `{"name": "...", "parameters": {...}}`                         |
| `tool_call_result`    | `{"name": "...", "result": "..."}`                             |
| `assistant_response`  | `{"content": "..."}` — final assembled assistant text          |
| `token_count`         | `{"prompt_tokens", "completion_tokens", "total_tokens", "estimated", "phase"}` — live context snapshot (`phase` is `prompt`/`thinking`/`round`/`tool_result`/`final`) |
| `usage`               | `{"prompt_tokens": ..., "completion_tokens": ..., ...}`        |
| `error`               | `{"message": "..."}`                                           |
| `interrupted`         | `{"full_text": "..."}` — partial text when a turn is interrupted |
| `done`                | `{"full_text": "...", "interrupted": true?}` — run finished     |
| `loaded`              | `{"session_id": "..."}` — non-destructive rebind reply         |
| `cleared`             | `{}` — history reset (reply to `action: clear`)                |
| `permission_request`  | `{"id", "description", "options", "default", "timeout"}` — reply required |
| `permission_timeout`  | `{"id"}` — the prompt timed out and resolved to deny           |
| `question_request`    | `{"id", "questions"}` — reply required for `builtin__question` |
| `sub_agent_started`   | `{"task_id", "agent_name", "pool_name", "task", "data_sensitivity", "egress"}` |
| `sub_agent_progress`  | `{"task_id", "agent_name", "activity", "status"}`              |
| `sub_agent_completed` | `{"task_id", "agent_name", "status", "full_text", "todos", "data_sensitivity", "egress", "egress_withheld", "redactions"}` |
| `todo`                | `{"todos": [...]}` (root) or with `task_id`/`agent_name`/`data_sensitivity`/`egress` (sub) |

#### Permissions

By default (`api_server.permission_mode = "prompt"`), a permission-gated tool
sends:

```json
{
  "type": "permission_request",
  "data": {
    "id": "perm-…",
    "description": "Write to /path/file.txt",
    "options": ["once", "session", "deny"],
    "default": "deny",
    "timeout": 120.0
  }
}
```

The client replies with:

```json
{"action": "permission_response", "id": "perm-…", "decision": "once"}
```

`once` allows just this call, `session` grants the scope for the rest of the
server process, and `deny` (the timeout default) returns a permission error to
the model. An unknown/expired `id` or an invalid decision produces an `error`
frame. Set `OLI_API_PERMISSION_MODE=auto` to skip prompts entirely. The pending
prompt holds the process-wide agent lock, so all other turns queue until the
client answers or the timeout elapses. Set `api_server.permission_timeout` to
`0` (or `OLI_API_PERMISSION_TIMEOUT=0`) to wait indefinitely; the request frame
then contains `"timeout": null`. Interrupt and disconnect still cancel and deny
the pending request.

#### Questions

When the model calls `builtin__question`, the server sends:

```json
{
  "type": "question_request",
  "data": {
    "id": "question-…",
    "questions": [
      {
        "question": "Which environment?",
        "options": ["Staging", "Production"],
        "recommended": "Production"
      }
    ]
  }
}
```

Reply with a string answer, an object/array of per-question answers, or `null`
to decline:

```json
{"action": "question_response", "id": "question-…", "answers": {"Which environment?": "Production"}}
```

Question prompts are available in both `prompt` and `auto` permission modes.
They have no timeout; interrupt or disconnect cancels the pending question and
returns a declined/error tool result to the model.

Sub-agent activity is relayed live while a `dispatch` tool call is in flight:
frames carry the same shape as above (`text_chunk`, `tool_call_executing`,
…) with `task_id` and `agent_name` attached so the client can demux by run.
`todo` frames are emitted whenever `builtin__todowrite` updates a task list —
the root list has no `task_id`; a sub-agent's list adds `task_id`/`agent_name`
plus its egress metadata.

Non-unrestricted sub-agents (`redact-on-return` / `local-only`, derived from
`data_sensitivity`/`egress` in `agents.yaml`) never stream raw text over the
API. Their `sub_agent_*` frames and `todo` frames carry only the redacted
projection or the receipt (`egress_withheld: true`), and the completed frame's
`redactions` map reports counts by redactor. The same policy governs the root
tool result returned to the model, the TUI sub-agent viewer, and the turn
activity persisted in session JSON. Non-unrestricted runs do not expose raw
output to the client.

Example client:

```python
import asyncio
import json
import os

import websockets

TOKEN = os.environ["OLI_API_TOKEN"]

async def main():
    # A non-browser client can use the bearer header on the handshake.
    async with websockets.connect(
        "ws://localhost:9734/v1/chat",
        additional_headers={"Authorization": f"Bearer {TOKEN}"},
    ) as ws:
        print(await ws.recv())  # {"type": "connected", ...}
        await ws.send(json.dumps({"content": "List the todos"}))
        while True:
            frame = json.loads(await ws.recv())
            if frame["type"] == "done":
                break
            if frame["type"] == "text_chunk":
                print(frame["data"]["text"], end="")
            elif frame["type"] == "permission_request":
                prompt = frame["data"]
                print("\nPERMISSION:", prompt["description"])
                await ws.send(json.dumps({
                    "action": "permission_response",
                    "id": prompt["id"],
                    "decision": "deny",  # or "once" / "session"
                }))
            elif frame["type"] == "error":
                print("ERROR:", frame["data"]["message"])
    # clear with: await ws.send(json.dumps({"action": "clear"}))
    # interrupt with: await ws.send(json.dumps({"action": "interrupt"}))

asyncio.run(main())
```

A browser cannot set handshake headers, so it passes the token in the
subprotocol list instead — see [Authentication](#authentication):

```javascript
const ws = new WebSocket(`ws://localhost:9734/v1/chat`, [`oli.token.${token}`]);
```

An unauthenticated or bad-Origin handshake is closed with code `1008`
(`Unauthorized` / `Origin not allowed`) before any frame is sent.

Invalid JSON payloads, non-object payloads, and empty messages are answered with
`{"type": "error", "data": {"message": "..."}}` and the connection stays open.

### Command and runtime operations

The management API exposes the TUI's shared command operations without importing
the TUI. All mutations acquire the same process-wide lock as an active turn.
Operations that change global agent/runtime state reject a `session_id` query
parameter with HTTP 400 instead of silently applying to the wrong conversation.
The typed Python client instead identifies its selected conversation with the
`X-Oli-Session-ID` header on mutating requests. The server validates that ID in
the active upstream namespace and returns a lazy session-scoped facade; history
is loaded only after the mutation acquires the process turn lock. This is the
mechanism the TUI uses to preserve its latest WebSocket-persisted turn across
management commands while keeping different clients' histories isolated.

| Method and path | Operation |
| --- | --- |
| `GET /v1/status` | Backend, server, model/tier, mode, profile/version, workspace, offline/dry-run, session, and token context |
| `GET /v1/agents` | List configured agent pools and their effective backend/profile settings |
| `PUT /v1/mode` | Set `agent`, `ask`, `plan`, or `chat` mode after sanitizing tool history |
| `GET /v1/model/available` | List models from the active backend, applying configured filters |
| `PUT /v1/model` | Select the active model (`{"model": "..."}`) |
| `PUT /v1/model/tier` | Select the `large` or `small` tier |
| `PUT /v1/model/tier/{tier}` | Set and select a tier's model |
| `GET/POST /v1/model/registry` | List or add a friendly model registration |
| `DELETE /v1/model/registry/{name}` | Remove a model registration |
| `GET/POST /v1/servers` | List or validate/add an upstream server |
| `DELETE /v1/servers/{name}` | Remove an upstream server |
| `PUT /v1/servers/{name}/switch` | Save the current session and switch server namespace |
| `PUT /v1/servers/{name}/default` | Select the default server |
| `PUT /v1/servers/{name}/model` | Set a server's default model |
| `PUT /v1/offline`, `PUT /v1/dry-run` | Set (`{"enabled": bool}`) or toggle runtime gates |
| `GET /v1/offline/verify` | Report outbound web/MCP configuration warnings |
| `GET /v1/profiles` | List profiles and manifest summaries |
| `PUT /v1/profiles/{name}` | Select a profile process-wide |
| `PUT /v1/profiles/{name}/mcp/{server}` | Allow an MCP server's tools in a profile manifest |
| `POST /v1/profiles` | Generate and save a profile with the active model |
| `GET/POST /v1/sessions` | List sessions or create a fresh one |
| `POST /v1/sessions/clear` | Clear a selected conversation |
| `GET/PUT/DELETE /v1/sessions/{id}` | Inspect, rename, or delete a saved session |
| `POST /v1/sessions/resume-last` | Resume the newest session in the active server namespace |
| `POST /v1/sessions/purge` | Purge all sessions, or one server's sessions with `{"server": "..."}` |
| `PUT /v1/sessions/{id}/switch` | Switch the shared command facade to a saved session |
| `GET/PUT/DELETE /v1/workspace` | Inspect, set, or clear the process-wide workspace |
| `GET /v1/fs/list` | List a directory for the workspace picker |

`GET /v1/status` and `POST /v1/sessions/clear` also accept
`?session_id=<full-id>` to inspect or clear a specific persisted conversation.
Session path IDs remain full IDs; the shared operation layer additionally
supports unique prefixes for TUI-style command use. Deleting the active session
creates a fresh session without recreating the deleted file and returns its ID
as `session_id` alongside `deleted`.

### `GET/PUT /v1/config`

Management endpoints backing the browser UI's settings view. They read and write
`~/.config/oli/settings.json` through the same `SettingsManager` the TUI uses,
translating between the nested settings format and a flat key-per-`AppConfig`-
field shape (`openai_model`, `truncation_max_chars_small`, `api_port`, ...).

`GET /v1/config` returns the current flat config — one key per
`settings.json` leaf, so every setting the TUI's `/config` screen edits is
reachable here (`session_*`, `workspace_max_workspaces`, `ollama_context_window`,
`first_chunk_timeout`, `openai_responses_enabled`, `api_permission_mode`,
`api_permission_timeout`, ...):

```bash
curl http://localhost:9734/v1/config -H "Authorization: Bearer $OLI_API_TOKEN"
```

```json
{
  "backend": "ollama",
  "ollama_model": "llama3.1",
  "temperature": 0.7,
  "api_port": 9734,
  "api_permission_mode": "prompt",
  "api_permission_timeout": 120.0
}
```

`PUT /v1/config` takes a partial flat dict, overlays only the recognized keys
onto the existing settings (so secrets and env-driven values the UI doesn't
touch are preserved), validates them by round-tripping through `AppConfig`, and
persists the result:

```bash
curl -X PUT http://localhost:9734/v1/config \
  -H "Authorization: Bearer $OLI_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"temperature": 0.2, "max_tool_iterations": 10}'
```

On validation failure it returns HTTP 422 with `{"error": {"message":
"Invalid config: ..."}}`.

On the full server, the write is serialized with active turns and rebuilds the
running backend and tool/MCP configuration through `ServiceRuntime.reconfigure()`;
changes therefore take effect without a restart. `GET` reports effective runtime
values, including active server/model-tier overrides, while preserving unrelated
and unknown settings during a partial update.

`api_profile` is the exception: this endpoint only *persists* it. To actually
switch the live agent's profile use `PUT /v1/profiles/{name}` below. Config
updates are process-wide and reject a `session_id` query binding.

### `GET/POST /v1/mcp` and `PUT/DELETE /v1/mcp/{name}`

CRUD for the MCP server configuration persisted to `mcp_servers.json`, backing
the browser UI's MCP server management view. Operates on the shared
`MCPClientManager` (`app.state.agent.mcp_manager`); all responses return the
updated list of server configs.

`GET /v1/mcp` lists the configured servers:

```bash
curl http://localhost:9734/v1/mcp -H "Authorization: Bearer $OLI_API_TOKEN"
```

```json
[
  {
    "name": "github",
    "transport": "stdio",
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-github"],
    "env": { "GITHUB_TOKEN": "..." },
    "url": ""
  }
]
```

`POST /v1/mcp` registers a new server (409 on duplicate name), `DELETE
/v1/mcp/{name}` removes one (404 if unknown), and `PUT /v1/mcp/{name}` updates
the server whose stored `name` matches the path parameter (404 if not found).
Unknown transports, missing `command` for `stdio`, and missing `url` for `http`
return HTTP 422. The request body is the same shape as the list entries above.

```bash
curl -X POST http://localhost:9734/v1/mcp \
  -H "Authorization: Bearer $OLI_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name": "filesystem", "command": "/usr/local/bin/mcp-fs"}'
```

### `GET /v1/profiles` and `PUT /v1/profiles/{name}`

Lists the agent profiles found in the profiles directory and selects which one
the shared agent runs as. Backs the browser UI's profile chip in the status bar
(click `:: default` to pick a persona) and mirrors the TUI's `/profile list` and
`/profile load <name>` commands.

`GET /v1/profiles` returns one entry per profile directory, each with its
manifest metadata and an `active` flag that is true for exactly one of them:

```bash
curl http://localhost:9734/v1/profiles -H "Authorization: Bearer $OLI_API_TOKEN"
```

```json
[
  {
    "name": "coder",
    "active": true,
    "description": "",
    "version": "0.1.0",
    "default_model_tier": "large",
    "allow_tools": ["builtin__*"],
    "deny_tools": []
  }
]
```

A profile whose manifest can't be resolved (e.g. a circular `base` chain) is
still listed, with its `description` set to `unavailable: <reason>` and empty
metadata, so one bad directory doesn't break the menu.

`PUT /v1/profiles/{name}` makes that profile active and returns the same summary
shape with `active: true`:

```bash
curl -X PUT http://localhost:9734/v1/profiles/coder \
  -H "Authorization: Bearer $OLI_API_TOKEN"
```

The swap is serialized on the same process-wide lock as the chat endpoints, so a
profile never changes mid-stream, and it takes effect on the next turn — the
agent reads its system prompt from the loaded profile per turn rather than
caching it at construction, so no restart is needed. The selection is written to
`settings.json` under `api_server.profile`, so a restart resumes on the same
profile and a plain `PUT /v1/config {"api_profile": ...}` is unnecessary. An
unknown name returns HTTP 404 with the usual `{"error": {"message": ...}}` body
and leaves the active profile untouched.

Note the agent is a process-global singleton, so a switch applies to **every**
connected client, not just the one that requested it. The shared command facade
saves the old history and clears its current messages, matching the TUI's
`/profile load`; this does not rewrite other clients' independent WebSocket
histories. Use `{"action": "clear"}` on `/v1/chat` when a particular connection
also needs a clean slate.

## Behavior notes

- **Workspace** — the agent's workspace defaults to the process CWD unless the
  CWD is a sensitive path (see `is_sensitive_path` in
  [`sessions.py`](../oli_bot/sessions.py)). REST requests auto-approve file and
  shell tools that touch paths outside the workspace; WebSocket clients receive
  a `permission_request` instead (unless `api_permission_mode = "auto"`). Both
  surfaces still respect offline/dry-run gating.
- **Modes** — `ask` exposes only built-in read-only tools (no MCP tools),
  `plan` exposes built-in research/planning tools plus MCP tools, `agent`
  exposes all available tools, and `chat` offers no tools. The mode also shapes
  the system prompt, as in the TUI.
- **Profiles** — `PUT /v1/profiles/{name}` mutates the single shared `Agent`, so
  the new system prompt and tool permissions apply process-wide from the next
  turn on, across every open WebSocket and in-flight request queue. There is no
  per-session profile isolation.
- **Concurrency** — requests are serialized on a process-wide lock; there is no
  horizontal multiplexing. For concurrent consumers, run multiple `oli-server`
  processes.
- **Interrupts** — `{"action": "interrupt"}` cancels the in-flight turn, kills
  shell subprocesses started by it, and cancels a delegated `dispatch` fan-out.
  The partial user turn is rolled back and the client receives `interrupted`
  followed by `done` (`interrupted: true`). The local Transformers backend uses
  an event-backed stopping criterion to halt generation at the next token.
- **Logging** — the server writes NDJSON to `AppConfig.log_file` via the shared
  logger in [`logger.py`](../oli_bot/logger.py).
