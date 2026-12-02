# oli

```text
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣀⣄⣀⡀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠐⣶⣾⣿⣿⣿⣿⣿⣶⡆⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⢰⡏⢤⡎⣿⣿⢡⣶⢹⣧⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⣶⣶⣇⣸⣷⣶⣾⣿⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⢨⣿⣿⣿⢟⣿⣿⣿⣿⣿⣧⡀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⣿⡏⣿⣿⣿⣿⣿⣿⣿⣿⡄⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⣿⣿⣿⣜⠿⣿⣿⣿⣿⣿⣿⣿⡄⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠐⣷⣿⡿⣷⣮⣙⠿⣿⣿⣿⣿⣿⡄⠀
⠀⠀⠠⢄⣀⡀⠀⠀⠀⠀⠀⠈⠫⡯⢿⣿⣿⣿⣶⣯⣿⣻⣿⣿⠀
⠀⠀⠤⢆⠆⠈⠉⠳⠤⣄⡀⠀⠀⠀⠙⢻⣿⣿⠿⠿⠿⢻⣿⠙⠇
⠠⠤⠀⣉⣁⣢⣄⣀⣀⣤⣿⠷⠦⠤⣠⡶⠿⣟⠀⠀⠀⠀⠻⡀⠀
⠀⠀⠔⠋⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀⠃⠃⠉⠉⠛⠛⠿⢷⡶⠀⠀

            ░██████   ░██ ░██
          ░██    ░██  ░██
          ░██     ░██ ░██ ░██
          ░██     ░██ ░██ ░██
          ░██     ░██ ░██ ░██
          ░██    ░██  ░██ ░██
            ░██████   ░██ ░██
```

A lightweight, terminal-based AI agent harness for local-first, vendor-agnostic setups: bundled/drop-in personas with scoped tool sets, MCP extensibility, and configurable agent pools the root agent can delegate to at runtime.

## Features

- **Declarative sub-agent pooling (optional)** — with `--use-pool`, the root agent can fan tasks out concurrently to vendor-agnostic sub-agents defined in an optional [agents.yaml](agents.yaml) file via a `dispatch` tool. Each pool entry binds a model _and_ a backend, so dispatch decisions are also compute-location decisions — a frontier model can plan while sensitive work stays on a local model, or a local root can fan out to faster remote SLMs for latency-sensitive tool calls.
- **Agent profiles** — drop-in system prompts with permission manifests, base-profile inheritance, and auto-generated profiles via `/profile create`. Bundled profiles: `default`, `coder`, `reviewer`, `editor`, `writer`, `planner`, `researcher`, `analyst`.
- **Rich built-in tool set** — file ops, shell access, web search/fetch, Wikipedia/GitHub search, a unified arXiv tool (search, metadata, full-text parsing, PDF download), task tracking, reasoning scratchpad, notebook, interactive user-question modals, and more. Sandbox-locked with shell allowlists, SSRF protection, and sensitive-file gating.
- **Permission system** — write operations and sensitive reads require user approval. Session grants, workspace scoping, and profile-level allow/deny lists.
- **OpenAI-compatible API server** — run the same agent harness behind `/v1/models` and `/v1/chat/completions` (streaming + non-streaming) so any workflow that speaks the OpenAI wire protocol (the `openai` Python SDK, curl, or plain REST) can drive the agent.
- **Voice mode (optional, experimental)** — `/voice` toggles a hands-free mic → STT → LLM → TTS loop (faster-whisper, Piper TTS, WebRTC VAD) for the TUI. Fully local; requires the `voice` extras and a downloaded Piper model.
- **Live context counter** — the TUI status bar shows a tiktoken-backed context-size snapshot (`ctx N tok`) that updates on submit, after thinking blocks, after each tool result, and at the end of every turn, so you can see how close the conversation is to the model's window before the next request.
- **Multi-backend support** — Ollama, OpenAI, HuggingFace (remote or local), and Transformers (local GPU/CPU). Switch at runtime. Backend retries/timeout settings are honored uniformly, and empty model responses are retried once before producing an actionable error instead of a misleading "backend unavailable" message.
- **MCP integration** — add stdio or HTTP MCP servers at runtime for custom tools. HTTP servers can authenticate with a static API token or OAuth 2.1 (set `OLI_USE_OAUTH=true`, or toggle it under `/config`).

## Roadmap / areas of active exploration

These aren't shipped yet, but they're the directions we think are the most genuinely differentiated, and where we're focusing next:

- **Pool-scoped permissions.** Extend the permission manifest so dispatch itself is a permissioned action — a profile could require approval before it's allowed to hand work to a given pool entry, and manifests could declare which other profiles they're allowed to dispatch to at all.
- **Sensitivity-aware routing.** A per-agent `data_sensitivity` / `egress` field in `agents.yaml` (e.g. `local-only`, `redact-on-return`, `unrestricted`) that governs not just where a task runs, but what's allowed to flow back into a remote root's context — the actual enforcement mechanism behind the "frontier root, local subagent" privacy pattern.
- **Per-dispatch cost/latency telemetry.** A `/pool stats` command surfacing spend and time by agent over a session, useful specifically because oli's pools are expected to mix free local models with paid remote ones.

## Installation

Requires Python 3.11+. Install the package (this adds the `oli` and
`oli-server` entry points to your PATH):

```bash
pip install -e .        # editable dev install
# or, from PyPI once published:
pip install oli-bot
```

## Quick start

```bash
# Run (defaults to Ollama with offline mode on)
oli

# Run with OpenAI
OLI_BACKEND=openai OLI_OPENAI_API_KEY=sk-... oli

# Run with a profile
oli --profile researcher
```

### Bundled profiles

| Profile      | Write? | Shell? | Web? | Best for                                     |
| ------------ | :----: | :----: | :--: | -------------------------------------------- |
| `default`    |   ✅   |   ✅   |  ✅  | General-purpose tasks                        |
| `coder`      |   ✅   |   ✅   |  ✅  | Software development end-to-end              |
| `reviewer`   |   ❌   |   ✅   |  ❌  | Code review, quality analysis                |
| `editor`     |   ✅   |   ❌   |  ❌  | Proofreading, grammar, prose, creative edits |
| `writer`     |   ✅   |   ❌   |  ✅  | Docs, READMEs, changelogs, prose             |
| `planner`    |   ✅   |   ❌   |  ✅  | Roadmaps, task decomposition, saved plans    |
| `researcher` |   ❌   |   ❌   |  ✅  | Web research with structured JSON output     |
| `analyst`    |   ❌   |   ❌   |  ✅  | Cross-source claim extraction and analysis   |

See [docs/PROFILES.md](docs/PROFILES.md) for the full manifest schema, permission layering, and how to create your own.

### CLI flags

| Flag                   | Description                                                                                                                                        |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--model`              | Model to use (inherits from server config if available)                                                                                            |
| `--url`                | API endpoint URL (defaults to Ollama `http://localhost:11434`)                                                                                     |
| `--profile`            | Agent profile to load on startup. If omitted, reads `session.default_profile` from `settings.json` (set via `/config`), falling back to `default`. |
| `--resume-last`        | Resume the most recent session on startup (mutually exclusive with `-s`/`--load-session`)                                                          |
| `-s`, `--load-session` | Load a specific session by UUID on startup (mutually exclusive with `--resume-last`)                                                               |
| `--dry-run`            | Start in dry-run mode                                                                                                                              |
| `--offline`            | Force offline mode ON (already the default)                                                                                                        |
| `--no-offline`         | Start with offline mode OFF                                                                                                                        |
| `--verify-offline`     | Startup diagnostic -- warn if outbound calls are configured                                                                                        |
| `--use-pool`           | Enable agent pooling (root agent can dispatch tasks to sub-agents in [agents.yaml](agents.yaml))                                                   |

Running with no session flags always starts a new session. On exit, the app
prints a hint (`Resume this session with: -s <uuid> or --resume-last`) so you
can pick up where you left off.

### In-app commands

| Command                                                  | Description                                                                              |
| -------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `/help`                                                  | Show help                                                                                |
| `/models [name]`                                         | Pick or switch to a model                                                                |
| `/model large\|small`                                    | Switch between configured large/small model tiers                                        |
| `/model set-large\|set-small <name>`                     | Set per-server large/small model and switch                                              |
| `/config`                                                | Open the configuration screen                                                            |
| `/context`                                               | Show current server, model, profile                                                      |
| `/servers add\|list\|remove\|default\|switch\|use-model` | Manage API endpoints                                                                     |
| `/mcp add\|list\|edit\|remove`                           | Manage MCP servers                                                                       |
| `/mode [ask\|agent\|chat\|plan]`                         | Switch mode (ask=read-only, agent=all tools, chat=no tools, plan=research + save a plan) |
| `/profile list\|load\|create`                            | Manage agent profiles                                                                    |
| `/sessions list\|switch\|delete\|rename\|purge`          | Manage conversation sessions                                                             |
| `/workspace list\|set\|unset`                            | Manage workspace directory                                                               |
| `/offline`                                               | Toggle offline mode                                                                      |
| `/dry-run`                                               | Toggle dry-run mode                                                                      |
| `/voice`                                                 | Toggle voice mode (mic → STT → LLM → TTS)                                                |
| `/clear`                                                 | Clear the conversation                                                                   |
| `/home`                                                  | Return to the home screen                                                                |
| `Ctrl+Q` / `Ctrl+L` / `Ctrl+C`                           | Quit / Clear / Copy last message                                                         |
| `Ctrl+I`                                                 | Interrupt the current response; the prompt is restored to the input box                  |

## Interrupting a response

Press `Ctrl+I` (the only interrupt key) while the assistant is streaming or running tools to stop the turn. The partial response stays on screen marked `(interrupted)`, the originating user message is removed from history, and its text is restored to the input box so you can edit and resubmit. Shell commands started by the turn are killed, and a delegated `dispatch` fan-out is cancelled rather than left running in the background.

On terminals without the Kitty keyboard protocol, `Ctrl+I` arrives as `Tab` (both are byte `0x09`). While a response is active both spellings interrupt; when nothing is running, `Tab` still drives autocomplete and focus navigation.

> The Transformers backend cannot currently be interrupted mid-generation: its synchronous `TextIteratorStreamer` loop only observes cancellation once the current generation finishes. Local Transformers runs therefore stop at the next checkpoint, not instantly. Ollama, OpenAI, and HuggingFace backends cancel promptly.

## Voice mode (experimental)

`/voice` toggles a hands-free loop: listen on the mic (WebRTC VAD auto-detects speech/silence), transcribe with faster-whisper, send the text through the normal chat pipeline, then speak the response back with Piper TTS. Everything runs locally — no network calls.

Install the extras and the PortAudio system library (required to build `pyaudio`):

```bash
# macOS
brew install portaudio

# linux
sudo apt-get install portaudio19

pip install -e '.[voice]'
```

Download a Piper voice model (one-time):

```bash
wget https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx
wget https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json
export OLI_VOICE_PIPER_MODEL=/path/to/en_US-lessac-medium.onnx
```

Type `/voice` again (or `Ctrl+Q` to quit the app) to exit voice mode — the mic loop is interrupted immediately rather than waiting for the current recording to time out. All voice settings are configurable via env vars, `.env`, or the `/config` screen. See [docs/CONFIGURE.md](docs/CONFIGURE.md) for the full table.

## Documentation

| Document                                       | Contents                                                                                  |
| ---------------------------------------------- | ----------------------------------------------------------------------------------------- |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)   | Architectural overview of the application, permission, configurations, and more           |
| [docs/API_SERVER.md](docs/API_SERVER.md)       | Running the `oli-server` REST/WebSocket API, endpoints, config, and examples              |
| [docs/CONFIGURE.md](docs/CONFIGURE.md)         | Full configuration reference, settings precedence, sessions, workspace                    |
| [docs/TOOLS.md](docs/TOOLS.md)                 | Built-in tools, permission system, security, dry-run/offline modes, truncation, write cap |
| [docs/BACKENDS.md](docs/BACKENDS.md)           | Backend setup (Ollama, OpenAI, HuggingFace, Transformers), model tier switching           |
| [docs/PROFILES.md](docs/PROFILES.md)           | Profile structure, manifests, built-in profiles, creating and loading profiles            |
| [docs/AGENT_POOLING.md](docs/AGENT_POOLING.md) | Agent pooling configuration, parsing, and usage                                           |
| [docs/SECURITY.md](docs/SECURITY.md)           | Security precedence and settings                                                          |

## Docker

The Compose file runs the OpenAI-compatible API server in a container. The API server runs its own independent agent instance and does not connect to any separate TUI agent.

**Start the API server:**

```bash
docker-compose up --build
```

The API server listens on `localhost:9734` (the compose file sets it via the repo's `.env`), mounts `./oli_bot/profiles` and `~/.config/oli` to persist state across restarts, and is ready to accept OpenAI-compatible chat completions requests.

**Run the TUI agent locally (optional):**

```bash
oli
```

The TUI agent is a separate, interactive terminal interface. It has its own independent agent instance and does not interact with the containerized API server. Use this if you prefer an interactive terminal session instead of or in addition to the API.

## API server

The agent harness can be exposed over an OpenAI-compatible REST API, so existing Python SDKs and HTTP callers can drive it without the TUI:

```bash
# From source (editable install)
oli-server

# Or configure endpoint via env
OLI_API_HOST=0.0.0.0 OLI_API_PORT=9734 oli-server
```

It listens on `0.0.0.0:9734` by default (override with `OLI_API_HOST`/`OLI_API_PORT`) and serves:

| Endpoint                                          | Description                                                                                 |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `GET /v1/models`                                  | List the active model                                                                       |
| `POST /v1/chat/completions`                       | Non-streaming chat completion                                                               |
| `POST /v1/chat/completions` with `"stream": true` | Server-sent-event (SSE) streaming completion                                                |
| `WS /v1/chat`                                     | Stateful WebSocket — per-connection history, relays every agent event as a typed JSON frame |
| `GET /health`                                     | Liveness probe                                                                              |

REST conversations are **stateless** (like real OpenAI): each `/v1/chat/completions` request carries its full message history. The server holds a single process-private `Agent` instance (backend, tool registrations, MCP wiring) shared across requests, and serializes concurrent in-flight requests in-process. Because a stateless REST request has no interactive channel to prompt at permission time, REST auto-allows permission scopes for the current request; offline and dry-run gating from `AppConfig` still apply.

The `WS /v1/chat` WebSocket is the stateful counterpart for real-time browser UIs: the server keeps a per-connection `messages` history, so a client sends each next turn as `{"content": "..."}` and receives every `AgentEvent` back as a typed JSON frame (`text_chunk`/`thinking`/`tool_call_executing`/`tool_call_result`/`assistant_response`/`usage`/`error`/`done`), plus `sub_agent_started`/`sub_agent_progress`/`sub_agent_completed` and `todo` frames for delegated runs and live task lists. Unlike REST, the WebSocket **prompts for permission** by default: the server sends a `permission_request` frame and waits for `{"action": "permission_response", "id": ..., "decision": "once"|"session"|"deny"}` (120 s timeout → deny). Set `OLI_API_PERMISSION_MODE=auto` to restore the legacy auto-approve behaviour. `{"action": "clear"}` resets the history; `{"action": "interrupt"}` cancels the in-flight turn (the server emits `interrupted` then `done`, and rolls the partial user turn back out of history). See [docs/API_SERVER.md](docs/API_SERVER.md) for the full frame reference.

### curl

```bash
# List models
curl http://localhost:9734/v1/models

# Non-streaming completion
curl -X POST http://localhost:9734/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "minimax-m3:cloud", "messages": [{"role": "user", "content": "Hello"}]}'

# Streaming completion
curl -N -X POST http://localhost:9734/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "minimax-m3:cloud", "stream": true, "messages": [{"role": "user", "content": "Count to three"}]}'
```

### Python (`openai` SDK)

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:9734/v1", api_key="not-needed")

resp = client.chat.completions.create(
    model="minimax-m3:cloud",
    messages=[{"role": "user", "content": "What can you do?"}],
)
print(resp.choices[0].message.content)

# Streaming
stream = client.chat.completions.create(
    model="minimax-m3:cloud",
    messages=[{"role": "user", "content": "Write a short poem"}],
    stream=True,
)
for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

The `openai` SDK needs an `api_key`; pass a placeholder — the server does not require one.

### API configuration

| Env var                     | Default   | Description                                                       |
| --------------------------- | --------- | ----------------------------------------------------------------- |
| `OLI_API_HOST`              | `0.0.0.0` | Bind address                                                      |
| `OLI_API_PORT`              | `9734`    | Listen port                                                       |
| `OLI_API_PROFILE`           | `default` | Agent profile to load                                             |
| `OLI_API_MODE`              | `agent`   | Agent mode (`agent`, `ask`, `plan`, `chat`)                       |
| `OLI_API_PERMISSION_MODE`   | `prompt`  | WebSocket permission policy: `prompt` (ask the client) or `auto`  |
| `OLI_API_PERMISSION_TIMEOUT`| `120`     | Seconds to wait for a WebSocket permission reply before denying   |

`max_tokens` / `temperature` request fields are accepted but best-effort: the agent tool loop reads them from `AppConfig` (configured via `OLI_*` env or `settings.json`).

## Development

```bash
pip install -e '.[dev]'
pytest
```

Tests live in two hermetic suites: **unit** under `tests/unit/` (fast, no I/O,
~397 cases: sub-agent scaffolding, config env-var precedence, session
round-trip, permission matrix, truncation boundaries, security regressions,
OpenAI-style tool-call flushing, in-process API `TestClient` routes) and
**integration** under `tests/integration/` (slow, scriptable real wire server
on a real localhost port):

| tier | wire                      | real HTTP/SSE | real MCP server                                          | real subprocess                                                     |
| ---- | ------------------------- | ------------- | -------------------------------------------------------- | ------------------------------------------------------------------- |
| 1    | mock wire (openai/ollama) | yes           | –                                                        | –                                                                   |
| 2    | mock wire                 | yes           | MSQL stdio + streamable-HTTP (real `mcp` SDK subprocess) | –                                                                   |
| 3    | mock wire                 | yes           | yes                                                      | real `run_command`/`git`/file handlers over real tools              |
| 4    | mock wire                 | yes           | yes                                                      | real `oli-server` process (`python -m oli_bot.api`) boots + streams |

Run the fast tier first with `pytest tests/unit`, then the full gate with
`pytest tests/unit tests/integration`. All tiers scrub stray `OLI_*`/SDK env
vars at import time (`tests/integration/conftest.py` re-scrubs again for the
subprocess tier) so every run is hermetic; integration cases that need the
`sio`/`http` MCP subprocesses or a live `oli-server` are marker-gated
(`@pytest.mark.integration`, `-m process` for tier 4).

## License

This project is licensed under the GNU General Public License v3.0 or later. See the LICENSE file for details.
