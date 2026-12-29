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

- **Declarative sub-agent pooling (optional)** — with `--use-pool`, the root agent can fan tasks out concurrently to vendor-agnostic sub-agents defined in an optional [agents.yaml](agents.yaml) file via a `dispatch` tool. Each pool entry binds a model _and_ a backend, so dispatch decisions are also compute-location decisions — a frontier model can plan while sensitive work stays on a local model, or a local root can fan out to faster remote SLMs for latency-sensitive tool calls. Per-agent `data_sensitivity` / `egress` policies govern both what tools a sub-agent may use and what may flow back into the root: `redact-on-return` strips secrets/PII/paths, `local-only` returns a receipt, and sensitive agents lose network tools automatically.
- **Agent profiles** — drop-in system prompts with permission manifests, base-profile inheritance, and auto-generated profiles via `/profile create`. Bundled profiles: `default`, `coder`, `reviewer`, `editor`, `writer`, `planner`, `researcher`, `analyst`.
- **Rich built-in tool set** — file ops (PDFs are detected and converted to Markdown on read), shell access, web search/fetch, Wikipedia/GitHub search, a unified arXiv tool (search, metadata, full-text parsing, PDF download), task tracking, reasoning scratchpad, notebook, interactive user-question modals, and more. Sandbox-locked with shell allowlists, SSRF protection, and sensitive-file gating.
- **Permission system** — write operations and sensitive reads require user approval. Session grants, workspace scoping, and profile-level allow/deny lists.
- **OpenAI-compatible API server** — run the same `service/` agent harness used by the TUI behind `/v1/models` and `/v1/chat/completions` (streaming + non-streaming) so any workflow that speaks the OpenAI wire protocol (the `openai` Python SDK, curl, or plain REST) can drive the agent. Runtime construction, turns, persistence, and dispatch are shared rather than duplicated.
- **Voice mode (optional, experimental)** — `/voice` toggles a hands-free mic → STT → LLM → TTS loop (faster-whisper, Piper TTS, WebRTC VAD) for the TUI. Fully local; requires the `voice` extras and a downloaded Piper model.
- **Compact tool activity** — tool calls in the TUI are grouped into a collapsible counter (`(N tool calls)`) that grows during a response; expand it to inspect each call's status and timing.
- **Crash-safe session activity** — tool calls, tool results, and model thinking are checkpointed incrementally into the session file with atomic writes, so shutting down mid-turn keeps the activity captured so far instead of losing it; an explicit interrupt still rolls the partial turn back. Reopening a session restores the thinking alongside tool traffic.
- **Live context counter** — the TUI status bar shows a tiktoken-backed context-size snapshot (`ctx N tok`) that updates on submit, after thinking blocks, after each tool result, and at the end of every turn, so you can see how close the conversation is to the model's window before the next request.
- **Multi-backend support** — Ollama, OpenAI, HuggingFace (remote or local), and Transformers (local GPU/CPU). Switch at runtime. Backend retries/timeout settings are honored uniformly, and empty model responses are retried once before producing an actionable error instead of a misleading "backend unavailable" message.
- **MCP integration** — add stdio or HTTP MCP servers at runtime for custom tools. HTTP servers can authenticate with a static API token or OAuth 2.1 (set `OLI_USE_OAUTH=true`, or toggle it under `/config`).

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

## Installation

Requires Python 3.11+. Install the package (this adds the `oli` and
`oli-server` entry points to your PATH):

```bash
pip install -e .        # editable dev install
```

For local Transformers inference (including vision models), install the
optional runtime stack:
`pip install -e '.[transformers]'`.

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
| `editor`     |   ✅   |   ✅   |  ❌  | Proofreading, grammar, prose, creative edits |
| `writer`     |   ✅   |   ✅   |  ✅  | Docs, READMEs, changelogs, prose             |
| `planner`    |   ✅   |   ✅   |  ✅  | Roadmaps, task decomposition, saved plans    |
| `researcher` |   ❌   |   ✅   |  ✅  | Web research with structured JSON output     |
| `analyst`    |   ❌   |   ✅   | ✅\* | Cross-source claim extraction and analysis   |

Capabilities above reflect the current `profile.json` allow lists; “Web” means at least one network tool, not every network tool. The analyst can use `fetch` but its manifest denies `websearch` and the other search tools. The planner's prompt says not to modify project files, but its current manifest permits write/edit and shell access—review and tighten that manifest before using it for untrusted work.

See [docs/PROFILES.md](docs/PROFILES.md) for the full manifest schema, permission layering, and how to create your own.

### CLI flags

| Flag                   | Description                                                                                                                                        |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--model`              | Model to use (inherits from server config if available)                                                                                            |
| `--url`                | Backend endpoint URL; overrides the active saved host and settings URL                                                                             |
| `--profile`            | Agent profile to load on startup. If omitted, reads `session.default_profile` from `settings.json` (set via `/config`), falling back to `default`. |
| `--resume-last`        | Resume the most recent session on startup (mutually exclusive with `-s`/`--load-session`)                                                          |
| `-s`, `--load-session` | Load a specific session by UUID on startup (mutually exclusive with `--resume-last`)                                                               |
| `--dry-run`            | Start in dry-run mode                                                                                                                              |
| `--offline`            | Force offline mode ON (already the default)                                                                                                        |
| `--no-offline`         | Start with offline mode OFF                                                                                                                        |
| `--use-pool`           | Enable agent pooling (root agent can dispatch tasks to sub-agents in [agents.yaml](agents.yaml))                                                   |
| `--verify-offline`     | Check configured outbound web/MCP calls after startup                                                                                              |

Startup prints `starting server...` while the private `oli-server` process
boots, then opens the home TUI with the current configs once it is healthy.
Running with no session flags always starts a new session. On exit, the app
prints a hint (`Resume this session with: -s <uuid> or --resume-last`) so you
can pick up where you left off.

### In-app commands

| Command                                              | Description                                                                               |
| ---------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| `/help`                                              | Show help                                                                                 |
| `/models [name]`                                     | Pick or switch to a model                                                                 |
| `/model large\|small`                                | Switch between configured large/small model tiers                                         |
| `/model add\|remove\|list`                           | Manage friendly model registrations                                                       |
| `/model set-large\|set-small <name>`                 | Set per-server large/small model and switch                                               |
| `/config`                                            | Open the configuration screen                                                             |
| `/context`                                           | Show current server, model, profile                                                       |
| `/servers add\|list\|remove\|default\|switch`        | Manage upstream endpoints; use `/servers <name> use-model <model>` to set a default model |
| `/mcp add\|list\|edit\|remove`                       | Manage MCP servers                                                                        |
| `/mode [ask\|agent\|chat\|plan]`                     | Switch mode (ask=read-only, agent=all tools, chat=no tools, plan=research + save a plan)  |
| `/profile list\|load\|create`                        | Manage agent profiles                                                                     |
| `/sessions new\|list\|switch\|delete\|rename\|purge` | Manage conversation sessions                                                              |
| `/workspace list\|set\|unset`                        | Manage workspace directory                                                                |
| `/offline`                                           | Toggle offline mode                                                                       |
| `/dry-run`                                           | Toggle dry-run mode                                                                       |
| `/voice`                                             | Toggle voice mode (mic → STT → LLM → TTS)                                                 |
| `/clear`                                             | Clear the conversation                                                                    |
| `/home`                                              | Return to the home screen                                                                 |
| `Ctrl+Q` / `Ctrl+L` / `Ctrl+C`                       | Quit / Clear / Copy last message                                                          |
| `Ctrl+I`                                             | Interrupt the current response; the prompt is restored to the input box                   |

## Interrupting a response

Press `Ctrl+I` (the only interrupt key) while the assistant is streaming or running tools to stop the turn. The partial response stays on screen marked `(interrupted)`, the originating user message is removed from history, and its text is restored to the input box so you can edit and resubmit. Shell commands started by the turn are killed, and a delegated `dispatch` fan-out is cancelled rather than left running in the background.

On terminals without the Kitty keyboard protocol, `Ctrl+I` arrives as `Tab` (both are byte `0x09`). While a response is active both spellings interrupt; when nothing is running, `Tab` still drives autocomplete and focus navigation.

> The Transformers backend is interruptible: generation runs in a worker thread and an event-backed stopping criterion halts it at the next token after `Ctrl+I`. Model loading and worker-thread cleanup are bounded so the TUI stays responsive.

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

## Docker

The Compose file runs the OpenAI-compatible API server in a container. The API server runs its own independent agent instance and does not connect to any separate TUI agent.

**Start the API server:**

```bash
docker-compose up --build
```

The API server listens on `127.0.0.1:9734` — published loopback-only on the host — mounts
the config and log volumes to persist state across restarts, and requires a bearer token on
every route except `GET /health`. Set `OLI_API_TOKEN` (or read the generated
`~/.config/oli/api_token` inside the container volume) and send
`Authorization: Bearer <token>`. See [docs/API_SERVER.md](docs/API_SERVER.md#authentication)
for the full client picture, including the WebSocket subprotocol a browser uses.

## Roadmap / areas of active exploration

These aren't shipped yet, but they're the directions we think are the most genuinely differentiated, and where we're focusing next:

- **Pool-scoped permissions.** Extend the permission manifest so dispatch itself is a permissioned action — a profile could require approval before it's allowed to hand work to a given pool entry, and manifests could declare which other profiles they're allowed to dispatch to at all.
- **Egress follow-ups.** Sensitivity-aware routing now enforces per-agent ingress tool filtering and return redaction/withholding. Open follow-ups: destination-aware (rather than absolute) return semantics, withheld-output artifacts, per-pool defaults, root-level egress config, and opt-in raw digests in the audit trail.
- **Per-dispatch cost/latency telemetry.** A `/pool stats` command surfacing spend and time by agent over a session, useful specifically because oli's pools are expected to mix free local models with paid remote ones.

## Development

```bash
pip install -e '.[dev]'
pytest
```

Tests live in two hermetic suites: **unit** under `tests/unit/` (fast, no I/O:
sub-agent scaffolding, config env-var precedence, session round-trip and
cross-client isolation, permission matrix, truncation boundaries, security and
markup regressions, OpenAI-style tool-call flushing, typed-client frame
demultiplexing, in-process API `TestClient` routes) and **integration** under
`tests/integration/` (slow, scriptable real wire server on a real localhost
port, including real Textual TUI + private-server streaming, resume/session
switching, and interruption):

| tier | wire                      | real HTTP/SSE | real MCP server                                     | real subprocess                                                     |
| ---- | ------------------------- | ------------- | --------------------------------------------------- | ------------------------------------------------------------------- |
| 1    | mock wire (openai/ollama) | yes           | –                                                   | –                                                                   |
| 2    | mock wire                 | yes           | stdio + streamable-HTTP (real `mcp` SDK subprocess) | –                                                                   |
| 3    | mock wire                 | yes           | yes                                                 | real `run_command`/`git`/file handlers over real tools              |
| 4    | mock wire                 | yes           | yes                                                 | real `oli-server` process (`python -m oli_bot.api`) boots + streams |

Run the fast tier first with `pytest tests/unit`, then the full gate with
`pytest tests/unit tests/integration`. All tiers scrub stray `OLI_*`/SDK env
vars at import time (`tests/integration/conftest.py` re-scrubs again for the
subprocess tier) so every run is hermetic; integration cases that need the
`sio`/`http` MCP subprocesses or a live `oli-server` are marker-gated
(`@pytest.mark.integration`, `-m process` for tier 4).

## License

This project is licensed under the GNU General Public License v3.0 or later. See [LICENSE](/LICENCE) for details.
