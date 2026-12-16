# Task: fix the Transformers backend

## Goal
In `null-create/oli-bot`, make `oli_bot/backends/transformers.py` work correctly for local LLMs loaded with either `AutoModelForCausalLM` (text) or `AutoModelForMultimodalLM` (text + images).

Reviewed at commit `c513367` by reading the code. Nothing was executed against a model. Re-check findings against the current HEAD.

## Read first
- `AGENTS.md`, `docs/BACKENDS.md`
- `oli_bot/backends/{transformers,base,messages,streaming,factory}.py`
- `oli_bot/models.py` (`Message`, `ImageAttachment`)
- `oli_bot/agent.py` (how tool calls are appended to history)
- `oli_bot/chat.py` (`_switch_model`, backend switching)

## Problems, in priority order

### P0: multimodal and correctness
1. **Images never reach the model.** `_append_image_placeholder_text` replaces them with a note saying vision is unsupported.
2. **The processor is bypassed.** `_encodable()` prefers `processor.tokenizer` for templating. Multimodal mode must template with the processor. Its `apply_chat_template` defaults to `tokenize=False` (checked in 5.27.1), so pass `tokenize=True`.
3. **Image tensors are dropped.** Both generate paths pass only `input_ids` and `attention_mask`. Pass the whole encoded batch (`**encoded`).
4. **Model switching is ignored after first load.** The TUI assigns `backend.model = name`, but `_loaded` stays `True`. `generate(model=...)` is also ignored, which affects the small model used for lightweight calls.
5. **Tool arguments are double-encoded.** `agent.py` stores `arguments` as a JSON string and the formatter runs `json.dumps` on it again.

### P1: loading and runtime
6. `_dtype == "balanced"` is passed as a dtype. It is a `device_map` value. Remove it from the dtype branch.
7. `AutoModelForMultimodalLM` is imported unconditionally. Import it only in the multimodal branch. `pyproject.toml` lists `transformers>=4.40` in base dependencies but `>=5.17` in the `transformers` extra; reconcile these (and the `Dockerfile` pin).
8. The `ImportError` message omits `accelerate` and `torchvision`. Point to `pip install '.[transformers]'`.
9. Loading, `generate`, and streamer iteration all block the event loop.
10. No lock around load or generate. Cancelling a stream leaves the generation thread running.
11. `stream_generate` hardcodes `TEMPERATURE`; it has no temperature parameter in the base interface.

### P2: tools and output
12. Only `<tool_call>{json}</tool_call>` is parsed. Other model formats are missed.
13. Raw tool-call markup streams to the user as `TextChunk`.
14. Tool history is flattened into text, and tool results become `user` messages.
15. An empty system message is always injected, which can override a template's default or be rejected.
16. `finish_reason` is always `"stop"`. Non-streaming `generate` leaves `<think>` blocks in `content`.
17. Streaming usage is estimated although exact token counts are obtainable.

## Implementation plan
1. **Separate the two modes** behind a small interface (`load`, `encode(messages, tools)`, `tokenizer`). Share generation, streaming, and parsing.
2. **Text mode:** `AutoTokenizer` + `AutoModelForCausalLM`.
3. **Multimodal mode:** `AutoProcessor` + `AutoModelForMultimodalLM`. Build every message's `content` as a list:
   ```python
   parts = [{"type": "image", "image": PIL.Image.open(io.BytesIO(a.data)).convert("RGB")}
            for a in (m.images or []) if a.data]
   parts.append({"type": "text", "text": m.content or ""})
   ```
   Use `processor.tokenizer` for EOS/pad IDs and the streamer.
4. **History:** reuse `_format_messages(messages)` from `messages.py`, which returns dict arguments and keeps `tool` roles. Adapt content per mode. If a template rejects native tool fields, fall back to the current flattening. In text mode keep the image placeholder.
5. **Reload on change:** track the loaded model ID. If the requested one differs, release the old model and load the new one, under a lock.
6. **Async:** run load and generate in a worker thread, bridge the streamer to an `asyncio.Queue`, and stop generation with a `StoppingCriteria` backed by a `threading.Event`.
7. **Tool parsing:** evaluate the tokenizer's `parse_response` (present in 5.27.1; depends on the model shipping a `response_template`). Keep the current parser as fallback.

## Constraints
- Keep the constructor, the `ModelBackend` signatures, and the `is_multi_model` setting. Auto-detection is out of scope.
- Keep `torch` and `transformers` imports lazy.
- Yield `UsageChunk` last.
- Keep malformed tool calls surfacing as `TOOL_CALL_PARSE_ERROR`.
- Do not change other backends.

## Tests and acceptance
Add hermetic unit tests with fake model, tokenizer, and processor (no downloads). The existing parser tests in `tests/unit/test_backend_stream_flush_extra.py` build the backend with `__new__`, so update that helper if you add attributes.

- [ ] Each mode loads the correct Auto classes
- [ ] Multimodal `generate()` receives `pixel_values` when an image is attached
- [ ] Text-only turns work in both modes
- [ ] Changing the model reloads it
- [ ] Tool arguments round-trip as dicts
- [ ] The event loop stays responsive and cancellation stops generation
- [ ] Tool markup does not appear in streamed text
- [ ] `pytest tests/unit tests/integration` passes
- [ ] `docs/BACKENDS.md` and `AGENTS.md` reflect the changes, including `is_multi_model`

Finish with a manual smoke test using one small text model and one small vision model, and report anything you could not verify.
