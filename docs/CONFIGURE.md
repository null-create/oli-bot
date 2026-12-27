# Configuration

oli is configured via `AppConfig` in `oli_bot/config.py`, a `pydantic-settings` `BaseSettings` subclass. Settings can be overridden with `OLI_*` environment variables or a `.env` file beside the package (the repository root for a source checkout). `SettingsManager` resolves `~/.config/oli/settings.json` and exposes the same values through `/config` and `GET/PUT /v1/config`.

## Precedence

Settings are resolved in this order (highest wins):

1. Explicit constructor kwargs (used by `SettingsManager` to overlay JSON)
2. `~/.config/oli/settings.json` (edited via `/config` at runtime)
3. `OLI_*` environment variables (or a loaded `.env`)
4. SDK-standard env vars (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `HUGGINGFACE_API_KEY`, `HF_TOKEN`)
5. Declared defaults

Empty API-key strings in `settings.json` are treated as unset and fall through to the env layer, so saving a blank key via `/config` does not clobber a real `.env` secret.

If `~/.config/oli/settings.json` does not exist, it is auto-created on first load from `AppConfig`, including environment overrides and declared defaults. Values baked in at creation time then take precedence over later `.env` edits (per the ordering above).

## Settings

The table lists defaults from `DEFAULT_SETTINGS`, which `SettingsManager` uses for missing settings keys. A newly created settings file is instead serialized from `AppConfig` (including environment overrides). Where those sources differ, both values are shown. `SETTINGS_FLAT_MAP` in `oli_bot/settings.py` is the authoritative list of API/UI keys.

| Setting                      | Default                                | Env var                        | Description                                                                                                                                       |
| ---------------------------- | -------------------------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `backend`                    | `ollama`                               | `OLI_BACKEND`                  | Backend: `ollama`, `openai`, `huggingface`, `transformers`                                                                                        |
| `openai_api_key`             | `""`                                   | `OLI_OPENAI_API_KEY`           | OpenAI API key                                                                                                                                    |
| `openai_base_url`            | `https://api.openai.com/v1`            | `OLI_OPENAI_BASE_URL`          | OpenAI-compatible base URL                                                                                                                        |
| `openai_model`               | `gpt-5` (new file: `""`)               | `OLI_OPENAI_MODEL`             | OpenAI large model                                                                                                                                |
| `openai_small_model`         | `gpt-5-mini` (new file: `""`)          | `OLI_OPENAI_SMALL_MODEL`       | OpenAI small model                                                                                                                                |
| `openai_optional_headers`    | `{}`                                   | `OLI_OPENAI_OPTIONAL_HEADERS`  | Optional JSON headers included in OpenAI-compatible requests                                                                                      |
| `openai_vision_style`        | `openai`                               | `OLI_OPENAI_VISION_STYLE`      | Vision content-block style: `openai` (default `image_url`) or `bedrock` (Bedrock-native `image` blocks for Kong/LiteLLM proxies fronting Bedrock) |
| `openai_responses_enabled`   | `false`                                | `OLI_OPENAI_RESPONSES_ENABLED` | Use the OpenAI Responses API (`/v1/responses`) instead of Chat Completions for the OpenAI backend                                             |
| `ollama_base_url`            | `http://localhost:11434`               | `OLI_OLLAMA_BASE_URL`          | Ollama server URL                                                                                                                                 |
| `ollama_model`               | `""` (new file: `ollama`)              | `OLI_OLLAMA_MODEL`             | Ollama large model                                                                                                                                |
| `ollama_small_model`         | `""`                                   | `OLI_OLLAMA_SMALL_MODEL`       | Ollama small model                                                                                                                                |
| `ollama_context_window`      | `8192`                                 | `OLI_OLLAMA_CONTEXT_WINDOW`    | Ollama context-window size (`AppConfig` field: `ollama_ctx_size`)                                                                                  |
| `huggingface_base_url`       | `https://api-inference.huggingface.co` | `OLI_HUGGINGFACE_BASE_URL`     | HuggingFace Inference base URL                                                                                                                    |
| `huggingface_model`          | `""`                                   | `OLI_HUGGINGFACE_MODEL`        | HuggingFace large model                                                                                                                           |
| `huggingface_small_model`    | `""`                                   | `OLI_HUGGINGFACE_SMALL_MODEL`  | HuggingFace small model                                                                                                                           |
| `huggingface_api_key`        | `""`                                   | `OLI_HUGGINGFACE_API_KEY`      | HuggingFace API key                                                                                                                               |
| `huggingface_remote`         | `false`                                | `OLI_HUGGINGFACE_REMOTE`       | Use remote HF Inference API (`true`) or local server (`false`)                                                                                    |
| `transformers_model`         | `""`                                   | `OLI_TRANSFORMERS_MODEL`       | Model name or local path for the Transformers backend                                                                                             |
| `transformers_small_model`   | `""`                                   | `OLI_TRANSFORMERS_SMALL_MODEL` | Small-model tier for lightweight Transformers calls (falls back to `transformers_model`)                                                          |
| `transformers_device`        | `"auto"`                               | `OLI_TRANSFORMERS_DEVICE`      | Device: `auto`, `cuda`, or `cpu`                                                                                                                  |
| `transformers_dtype`         | `"auto"`                               | `OLI_TRANSFORMERS_DTYPE`       | Data type: `auto`, `float16`, `bfloat16`, `float32`                                                                                               |
| `transformers_is_multi_model`| `false`                                | `OLI_TRANSFORMERS_IS_MULTI_MODEL` | Load via `AutoProcessor` + `AutoModelForMultimodalLM` so attached images become `pixel_values`                                                 |
| `use_agent_pool`             | `false`                                | `OLI_USE_AGENT_POOL`           | Enable agent pooling (`--use-pool`); root agent can dispatch tasks to agents.yaml sub-agents                                                      |
| `agent_pool_size`            | `5`                                    | `OLI_AGENT_POOL_SIZE`          | Max agents allowed per pool in agents.yaml                                                                                                        |
| `agents_yaml`                | `""`                                   | `OLI_AGENTS_YAML`              | Explicit path to agents.yaml for pooling (empty = auto-locate: package dir, repo root, `~/.config/oli`)                                          |
| `egress_trusted_hosts`       | `""`                                   | `OLI_EGRESS_TRUSTED_HOSTS`     | Comma-separated hosts/URLs treated as trusted (not remote) for sub-agent egress. RFC1918 IPs are not trusted automatically                      |
| `egress_redactors`           | `secrets,pii,paths`                    | `OLI_EGRESS_REDACTORS`         | Comma-separated redactor set: `secrets`, `pii`, `paths`, optional `entropy`                                                                       |
| `egress_max_chars`           | `4000`                                 | `OLI_EGRESS_MAX_CHARS`         | Max chars in the returned payload for `redact-on-return` agents                                                                                   |
| `egress_scan_max_chars`      | `2000000`                              | `OLI_EGRESS_SCAN_MAX_CHARS`    | Max chars scanned for redaction; larger payloads fail closed to a receipt                                                                         |
| `egress_audit_enabled`       | `true`                                 | `OLI_EGRESS_AUDIT_ENABLED`     | Write metadata-only NDJSON audit records for sub-agent egress decisions                                                                           |
| `max_tokens`                 | `2048`                                 | `OLI_MAX_TOKENS`               | Max tokens per generation, applied to streaming and non-streaming calls alike                                                                     |
| `temperature`                | `0.7`                                  | `OLI_TEMPERATURE`              | Model temperature                                                                                                                                 |
| `max_retries`                | `3`                                    | `OLI_MAX_RETRIES`              | Retries after the initial request on transient API failures (429/5xx, timeouts, connection errors); shared by OpenAI/HuggingFace/Ollama           |
| `retry_delay`                | `1.0`                                  | `OLI_RETRY_DELAY`              | Delay between transient retries (seconds)                                                                                                         |
| `request_timeout`            | `30.0`                                 | `OLI_REQUEST_TIMEOUT`          | Per-attempt HTTP connect/write/pool timeout; streaming reads use `stream_timeout` / `first_chunk_timeout` instead                                 |
| `max_messages`               | `100`                                  | `OLI_MAX_MESSAGES`             | Auto-prune chat history when message count exceeds this                                                                                           |
| `max_tool_iterations`        | `25`                                   | `OLI_MAX_TOOL_ITERATIONS`      | Max tool-calling rounds per response                                                                                                              |
| `stream_timeout`             | `300.0`                                | `OLI_STREAM_TIMEOUT`           | Seconds of inactivity before a streaming response times out                                                                                       |
| `first_chunk_timeout`        | `600.0`                                | `OLI_FIRST_CHUNK_TIMEOUT`      | Seconds to wait for the first answer chunk (text/tool call); thinking deltas and usage do not consume this grace period                           |
| `model_filters`              | `""`                                   | `OLI_MODEL_FILTERS`            | Comma-separated model name exclusion filters                                                                                                      |
| `truncation_max_chars_small` | `4000`                                 | `OLI_TRUNCATION_SMALL`         | Max chars for tool results under the small model tier                                                                                             |
| `truncation_max_chars_large` | `100000`                               | `OLI_TRUNCATION_LARGE`         | Max chars for tool results under the large model tier                                                                                             |
| `max_write_chars`            | `100000`                               | `OLI_MAX_WRITE_CHARS`          | Max characters accepted by the `write_file` tool (also advertised in its description)                                                            |
| `dry_run`                    | `false`                                | `OLI_DRY_RUN`                  | Preview destructive actions without executing                                                                                                     |
| `offline_mode`               | `true`                                 | `OLI_OFFLINE_MODE`             | Block network access for web tools and MCP servers                                                                                                |
| `use_oauth`                  | `false`                                | `OLI_USE_OAUTH`                | Use OAuth 2.1 (PKCE + dynamic client registration) for HTTP MCP servers added without an API token                                                |
| `log_file`                   | `logs/backend.ndjson`                  | `OLI_LOG_FILE`                 | Path for NDJSON backend log file                                                                                                                  |
| `log_level`                  | `INFO`                                 | `OLI_LOG_LEVEL`                | In-panel debug-result detail; NDJSON file logging itself remains at `DEBUG`                                                                       |
| `profiles_dir`               | `profiles`                             | `OLI_PROFILES_DIR`             | Settings/API path field; the runtime currently loads built-in profiles from `oli_bot/profiles/`                                                   |
| `logs_dir`                   | `logs`                                 | `OLI_LOGS_DIR`                 | Directory for API attachment files                                                                        |
| `default_profile`            | `default`                              | `OLI_DEFAULT_PROFILE`          | Profile loaded on TUI startup when `--profile` is not passed; set persistently via `/config` → Session & Workspace                                |
| `session_auto_save`          | `true`                                 | —                              | Session form/API setting; current turn persistence is managed by `TurnRunner`                                                                     |
| `session_resume_prompt`      | `true`                                 | —                              | Legacy session form/API setting; current startup does not display a resume prompt                                                                 |
| `workspace_max_workspaces`   | `20`                                   | —                              | Settings form/API value; `WorkspaceManager` currently uses its own constant of 20                                                                |
| `voice_whisper_model`        | `base`                                 | `OLI_VOICE_WHISPER_MODEL`      | faster-whisper model size: `tiny`/`base`/`small`/`medium`/`large`                                                                                 |
| `voice_piper_model`          | `en_US-lessac-medium.onnx`             | `OLI_VOICE_PIPER_MODEL`        | Path to the local Piper TTS `.onnx` model file                                                                                                    |
| `voice_sample_rate`          | `16000`                                | `OLI_VOICE_SAMPLE_RATE`        | Mic sample rate in Hz (required by WebRTC VAD)                                                                                                    |
| `voice_frame_duration_ms`    | `30`                                   | `OLI_VOICE_FRAME_DURATION_MS`  | VAD frame size; must be `10`, `20`, or `30`                                                                                                       |
| `voice_vad_aggressiveness`   | `2`                                    | `OLI_VOICE_VAD_AGGRESSIVENESS` | WebRTC VAD aggressiveness `0`–`3`; higher rejects more noise                                                                                      |
| `voice_silence_timeout_ms`   | `800`                                  | `OLI_VOICE_SILENCE_TIMEOUT_MS` | Stop recording after this much consecutive silence                                                                                                |
| `voice_max_record_seconds`   | `15`                                   | `OLI_VOICE_MAX_RECORD_SECONDS` | Hard cap on a single recording                                                                                                                    |
| `api_host`                   | `127.0.0.1`                            | `OLI_API_HOST`                 | `oli-server` bind address. Loopback by default; set `0.0.0.0` to expose it (the server still requires a bearer token)                             |
| `api_port`                   | `9734`                                 | `OLI_API_PORT`                 | `oli-server` listen port                                                                                                                          |
| `api_profile`                | `default`                              | `OLI_API_PROFILE`              | Profile loaded by `oli-server`                                                                                                                    |
| `api_mode`                   | `agent`                                | `OLI_API_MODE`                 | Agent mode for `oli-server` (`agent`, `ask`, `plan`, `chat`)                                                                                      |
| `api_allowed_origins`        | `""`                                   | `OLI_API_ALLOWED_ORIGINS`      | Comma-separated browser origins allowed to call the API, on top of same-origin loopback requests                                                  |
| `api_permission_mode`        | `prompt`                               | `OLI_API_PERMISSION_MODE`      | WebSocket permission policy: `prompt` asks the client; `auto` keeps the legacy auto-approve behaviour. REST always auto-approves.                 |
| `api_permission_timeout`     | `120.0`                                | `OLI_API_PERMISSION_TIMEOUT`   | Seconds to wait for a WebSocket `permission_response` before denying; `0` waits indefinitely until response, interrupt, or disconnect              |

> The `/config` screen renders every setting above, and `GET/PUT /v1/config`
> exposes the same flat field names for browser clients.

## Quick examples

```bash
# Override settings via env vars
OLI_MAX_MESSAGES=200 OLI_MAX_TOOL_ITERATIONS=10 oli

# Use a .env file
echo 'OLI_BACKEND=openai' >> .env
echo 'OLI_OPENAI_API_KEY=sk-...' >> .env
oli

# Edit settings at runtime
/config   # opens the TUI configuration screen
```

> **`OLI_AGENTS_YAML`** maps to the `agents_yaml` config field — settable via
> the env var, a `.env` line, `settings.json` under `model_params.agents_yaml`,
> or the `/config` screen. When it is empty, the pool config is auto-located
> (in order) beside the oli package, at the repo root, in the current working
> directory, or at `~/.config/oli/agents.yaml` — see
> [AGENT_POOLING.md](AGENT_POOLING.md).

## Egress / sub-agent routing

These settings control the return boundary for sub-agents that declare a
`data_sensitivity` / `egress` policy in `agents.yaml` (see
[AGENT_POOLING.md](AGENT_POOLING.md)):

- `egress_trusted_hosts` accepts a CSV of hostnames (`gpu-box`) or URLs
  (`http://10.0.0.5:11434`). A backend matching this list is classified as
  trusted rather than remote; loopback is always local. RFC1918 addresses are
  not trusted implicitly.
- `egress_redactors` selects deterministic scanners used by
  `redact-on-return`: `secrets`, `pii`, `paths`, and optionally `entropy`.
  Unknown redactor names are rejected.
- `egress_max_chars` caps the returned payload after redaction;
  `egress_scan_max_chars` caps the input scan and fails closed (receipt-only)
  when exceeded.
- `egress_audit_enabled` writes metadata-only NDJSON audit records
  (session/task/agent/policy/backend zone/decision/character and redaction
  counts) — never raw payloads.

```bash
OLI_EGRESS_TRUSTED_HOSTS="gpu-box,http://10.0.0.5:11434" \
OLI_EGRESS_REDACTORS="secrets,pii,paths" \
oli --use-pool
```

## Sessions

Conversations are automatically saved as JSON under `~/.config/oli/sessions/<server>/`. Startup without session flags creates a new session in the fresh private server. Use `--resume-last` to resume the newest session for the active server or `--load-session <uuid>` to load a specific one. Manage sessions at runtime via `/sessions`.

The profile loaded at startup is determined by this priority order:

1. `--profile <name>` CLI flag (always wins when provided)
2. `session.default_profile` in `~/.config/oli/settings.json` (set via `/config` → **Session & Workspace**)
3. `OLI_DEFAULT_PROFILE` environment variable
4. Hardcoded fallback: `default`

## Workspace

The workspace controls which paths read tools can access without permission. Defaults to the current working directory on startup. Manage at runtime:

- `/workspace set <path>` -- set the workspace directory
- `/workspace unset` -- clear workspace (read tools always prompt)
- `/workspace list` -- browse recent workspaces

Recent workspaces are persisted to `~/.local/share/oli/workspaces.json`.
