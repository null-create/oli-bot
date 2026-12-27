# Backends

oli supports four model backends, selected via the `backend` setting (`OLI_BACKEND` env var):

| Backend        | Description                                            |
| -------------- | ------------------------------------------------------ |
| `ollama`       | Local Ollama server (default)                          |
| `openai`       | OpenAI API or any OpenAI-compatible endpoint           |
| `huggingface`  | HuggingFace Inference API (remote) or TGI/vLLM (local) |
| `transformers` | Local model inference via HuggingFace `transformers`   |

## Output-token cap

Every backend's `generate()` and `stream_generate()` accept a `max_tokens` cap. `Agent` passes the live `config.max_tokens` (set via `OLI_MAX_TOKENS`, `settings.json`, or `/config`) on each streaming round, so the value actually bounds a single generation — important for large tool calls like `write_file`, whose `content` argument is generated as output tokens. When `max_tokens` is omitted (`None`), Ollama/Transformers fall back to the import-time `MAX_TOKENS` default and OpenAI-compatible APIs use the provider default.

If generation is cut off mid-tool-call, the `arguments` JSON is truncated. Backends parse it leniently (`tool_call_from_raw`) and set `ToolCall.parse_error`; the agent returns that error as the tool result so the model can retry with a smaller payload instead of the run failing.

## Streaming lifecycle, retries, and empty responses

Every `stream_generate()` implementation emits `UsageChunk` **last** and the agent treats it as terminal: once usage arrives it stops waiting for the provider to close the SSE socket. This prevents a lingering connection from turning a complete answer into a timeout.

`request_timeout`, `max_retries`, and `retry_delay` are applied by the shared `call_with_retries()` helper to request initiation on OpenAI, Ollama, and HuggingFace. Only transient failures (connect failures, timeouts, 429/5xx) are retried; 400s and `CancelledError` are not. OpenAI's own SDK retry loop is disabled so there is one retry policy. `request_timeout` bounds connect/write/pool waits; long streaming reads are governed by `first_chunk_timeout` / `stream_timeout` instead.

`first_chunk_timeout` now waits for the first **answer** chunk (non-empty text or a tool call). Thinking deltas and trailing usage do not consume the grace period, so reasoning-only prefixes no longer truncate long tool-heavy rounds. If a stall happens after answer data has already arrived, the agent finalizes with the collected output rather than discarding it.

A successful HTTP round can still yield no text and no tool calls (reasoning-only output, output-token limits, refusals, provider hiccups). The agent retries such a round once; if it is still empty it emits an explicit `Error` — "Model '…' returned an empty response (no text or tool calls) — The backend is reachable; retry … or check max_tokens/context limits" — followed by `Done(full_text="")`. The TUI no longer blames backend availability for this case. The Responses API stream also falls back to parsing `response.completed.output` when no deltas arrived, and raises on incomplete/refusal-only completions.

Ollama sends `num_ctx` (not the legacy `n_ctx`) on both streaming and non-streaming paths, and accumulates streamed tool calls by position so split argument fragments produce one `ToolCallChunk`.

## Ollama

Connects to a local Ollama server. Default URL: `http://localhost:11434`.

| Setting              | Default                  | Env var                  |
| -------------------- | ------------------------ | ------------------------ |
| `ollama_base_url`    | `http://localhost:11434` | `OLI_OLLAMA_BASE_URL`    |
| `ollama_model`       | `""` (`DEFAULT_SETTINGS`) / `ollama` (new file/`AppConfig`) | `OLI_OLLAMA_MODEL`       |
| `ollama_small_model` | `""`                     | `OLI_OLLAMA_SMALL_MODEL` |

Multiple upstream servers can be configured via `/servers` and persisted to `~/.config/oli/hosts.json`. Switch between them with `/servers switch <name>`.

## OpenAI

Works with the OpenAI API or any compatible endpoint (Azure, local proxies, etc.).

| Setting                    | Default                     | Env var                        |
| -------------------------- | --------------------------- | ------------------------------ |
| `openai_api_key`           | `""`                        | `OLI_OPENAI_API_KEY`           |
| `openai_base_url`          | `https://api.openai.com/v1` | `OLI_OPENAI_BASE_URL`          |
| `openai_model`             | `gpt-5` (`DEFAULT_SETTINGS`) / `""` (new file/`AppConfig`) | `OLI_OPENAI_MODEL`             |
| `openai_small_model`       | `gpt-5-mini` (`DEFAULT_SETTINGS`) / `""` (new file/`AppConfig`) | `OLI_OPENAI_SMALL_MODEL`       |
| `openai_optional_headers`  | `{}`                      | `OLI_OPENAI_OPTIONAL_HEADERS`  |
| `openai_vision_style`      | `openai`                    | `OLI_OPENAI_VISION_STYLE`      |
| `openai_responses_enabled` | `false`                     | `OLI_OPENAI_RESPONSES_ENABLED` |

By default the backend targets Chat Completions (`POST /v1/chat/completions`). Set
`openai_responses_enabled: true` (or `OLI_OPENAI_RESPONSES_ENABLED=true`) to use
the Responses API (`POST /v1/responses`) instead; tool calling, usage accounting,
and streaming are supported on both paths. Providers that only expose one of the
two wire formats must be configured with the matching flag.

`openai_vision_style` controls how the `view_image` tool serializes attachments for the OpenAI backend:

- `openai` (default) — standard `{"type": "image_url", "image_url": {"url": "data:..."}}` blocks. Works with native OpenAI, Azure OpenAI, LiteLLM, DeepSeek, Groq, OpenRouter, etc.
- `bedrock` — Bedrock-native `{"image": {"format": "png|jpeg|gif|webp", "source": {"bytes": "<base64>"}}}` blocks. Use when the OpenAI-compatible endpoint is actually a proxy fronting AWS Bedrock and the translator does not map `image_url` correctly (surfaces as `ContentBlock ... must set one of the following keys: text, image, toolUse, ...` 400s).

## HuggingFace

Supports two modes controlled by `huggingface_remote`:

- **Remote** (`huggingface_remote: true`) -- HuggingFace Inference API, requires `huggingface_api_key`.
- **Local** (`huggingface_remote: false`) -- connect to a TGI or vLLM server via `huggingface_base_url`.

| Setting                   | Default                                | Env var                       |
| ------------------------- | -------------------------------------- | ----------------------------- |
| `huggingface_base_url`    | `https://api-inference.huggingface.co` | `OLI_HUGGINGFACE_BASE_URL`    |
| `huggingface_model`       | `""`                                   | `OLI_HUGGINGFACE_MODEL`       |
| `huggingface_small_model` | `""`                                   | `OLI_HUGGINGFACE_SMALL_MODEL` |
| `huggingface_api_key`     | `""`                                   | `OLI_HUGGINGFACE_API_KEY`     |
| `huggingface_remote`      | `false`                                | `OLI_HUGGINGFACE_REMOTE`      |

## Transformers

Runs models locally via the HuggingFace `transformers` library with lazy model loading, GPU/CPU support, and tool calling. Requires `transformers>=5.17`, `torch>=2.15`, `accelerate`, and (for vision models) `torchvision`; install with `pip install '.[transformers]'`. A GPU is recommended but CPU is supported.

Two modes are selected with `transformers_is_multi_model`:

- **Text** (`false`, default) — `AutoTokenizer` + `AutoModelForCausalLM`; attached images fall back to a text placeholder.
- **Multimodal** (`true`) — `AutoProcessor` + `AutoModelForMultimodalLM`; each message is templated as content blocks, and attached bytes are decoded to PIL images so `apply_chat_template(..., tokenize=True)` produces `pixel_values` alongside `input_ids`. The full encoded batch is passed to `generate()`.

Both modes reuse the chat-completions history formatter, so `role=tool` messages and assistant `tool_calls` stay native when the template accepts them. Templates that reject native tool fields fall back to the legacy flattened text form once. Tool arguments are never double-encoded: JSON-string arguments from history are decoded to dicts before rendering. When a model ships a tokenizer `response_template`, `parse_response()` is used first (with the prompt as `prefix=`); the `<tool_call>{...}</tool_call>` parser remains the fallback and still surfaces malformed calls as `TOOL_CALL_PARSE_ERROR`. Tool markup is filtered out of streamed text before it reaches the UI.

Changing the active model (TUI `/model ...`, or a per-call `generate(model=...)` for the small-model tier) unloads the previous model and reloads the requested one under a lock. Model loading and generation run in worker threads; streaming is bridged through an `asyncio.Queue`, and an event-backed `StoppingCriteria` stops the generation thread at the next token when a turn is interrupted. Streaming usage uses exact counts from the returned token IDs (or the stopping criteria) and falls back to an estimate only when neither is available. `finish_reason` is `tool_calls` when a tool call was parsed, otherwise `stop`.

| Setting                       | Default  | Env var                            |
| ----------------------------- | -------- | ---------------------------------- |
| `transformers_model`          | `""`     | `OLI_TRANSFORMERS_MODEL`           |
| `transformers_small_model`    | `""`     | `OLI_TRANSFORMERS_SMALL_MODEL`     |
| `transformers_device`         | `"auto"` | `OLI_TRANSFORMERS_DEVICE`          |
| `transformers_dtype`          | `"auto"` | `OLI_TRANSFORMERS_DTYPE`           |
| `transformers_is_multi_model` | `false`  | `OLI_TRANSFORMERS_IS_MULTI_MODEL`  |

- `transformers_device`: `auto` (lets `accelerate` pick), `cuda`, or `cpu`.
- `transformers_dtype`: `auto`, `float16`, `bfloat16`, or `float32`. `balanced` is accepted as a legacy `device_map` value and is never passed as a dtype.

## Model tier switching

Every backend supports a large/small model pair. At runtime:

- `/model large` or `/model small` -- switch between tiers
- `/model set-large <name>` or `/model set-small <name>` -- persist per-server model selection

See [CONFIGURE.md](CONFIGURE.md) for the full configuration reference.
