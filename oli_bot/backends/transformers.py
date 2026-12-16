from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import threading
from abc import ABC, abstractmethod
from contextlib import nullcontext
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from ..config import configs
from ..models import (
    ImageAttachment,
    Message,
    ModelResponse,
    TextChunk,
    ThinkingChunk,
    ToolCall,
    ToolCallChunk,
    Usage,
    UsageChunk,
)

from .base import (
    MAX_TOKENS,
    TEMPERATURE,
    TOOL_CALL_PARSE_ERROR,
    ModelBackend,
    StreamEvent,
    estimate_tokens,
    parse_tool_arguments,
)
from .messages import _format_messages
from .streaming import _StreamingThinkParser

logger = logging.getLogger(__name__)


class _Mode(ABC):
    """Templating/loading interface shared by text and multimodal models."""

    name = "base"

    @abstractmethod
    def load(
        self, backend: "TransformersBackend", model_id: str
    ) -> Tuple[Any, Any, Any]:
        """Return ``(model, tokenizer, processor)`` for ``model_id``."""

    @abstractmethod
    def encode(
        self,
        backend: "TransformersBackend",
        messages: List[Message],
        tools: Optional[List[Dict]],
    ) -> Dict[str, Any]:
        """Render ``messages`` into a tensor batch for ``model.generate``."""


class _TextMode(_Mode):
    name = "text"

    def load(self, backend, model_id):
        from transformers import AutoModelForCausalLM, AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(model_id)
        model = AutoModelForCausalLM.from_pretrained(
            model_id,
            device_map=backend._device_map(),
            dtype=backend._resolved_dtype(),
        )
        return model, tokenizer, None

    def encode(self, backend, messages, tools):
        formatted = _format_messages(
            messages, stringify_arguments=False, image_style="none"
        )
        encoded = _apply_template(
            backend._tokenizer,
            formatted,
            tools,
            label="tokenizer chat template",
        )
        return backend._to_device(encoded)


class _MultimodalMode(_Mode):
    name = "multimodal"

    def load(self, backend, model_id):
        from transformers import AutoModelForMultimodalLM, AutoProcessor

        processor = AutoProcessor.from_pretrained(model_id)
        model = AutoModelForMultimodalLM.from_pretrained(
            model_id,
            device_map=backend._device_map(),
            dtype=backend._resolved_dtype(),
        )
        tokenizer = getattr(processor, "tokenizer", None)
        return model, tokenizer, processor

    def encode(self, backend, messages, tools):
        from PIL import Image as PILImage

        formatted = _format_messages(
            messages, stringify_arguments=False, image_style="none"
        )
        conversation: List[Dict[str, Any]] = []
        for source, rendered in zip(messages, formatted):
            msg = {
                "role": rendered["role"],
                "content": _content_parts(source, rendered, PILImage),
            }
            for key in ("tool_calls", "name", "tool_call_id"):
                if rendered.get(key):
                    msg[key] = rendered[key]
            conversation.append(msg)

        encoded = _apply_template(
            backend._processor,
            conversation,
            tools,
            label="processor chat template",
        )
        return backend._to_device(encoded)


def _content_parts(
    message: Message, rendered: Dict[str, Any], pil_image: Any
) -> List[Dict[str, Any]]:
    """Build HuggingFace content blocks, decoding attached image bytes to PIL."""
    parts: List[Dict[str, Any]] = []
    for attachment in message.images or []:
        if not attachment.data:
            logger.warning(
                "Skipping image attachment with empty data in multimodal message"
            )
            continue
        try:
            image = pil_image.open(io.BytesIO(attachment.data)).convert("RGB")
        except Exception as exc:
            logger.warning(
                "Could not decode attached image for multimodal model: %s", exc
            )
            continue
        parts.append({"type": "image", "image": image})

    # ``_format_messages(..., image_style="none")`` adds a text-only vision
    # placeholder; for the processor path we want the original text plus the
    # real image blocks above.
    text = message.content or ""
    parts.append({"type": "text", "text": text})
    return parts


def _apply_template(
    encodable: Any,
    conversation: List[Dict[str, Any]],
    tools: Optional[List[Dict]],
    *,
    label: str,
) -> Dict[str, Any]:
    kwargs = {
        "tools": tools,
        "tokenize": True,
        "return_tensors": "pt",
        "add_generation_prompt": True,
        "return_dict": True,
    }
    try:
        return encodable.apply_chat_template(conversation, **kwargs)
    except Exception as exc:
        # Some templates don't understand native tool-call/tool-result fields.
        # Retry once with the legacy flattened text form before giving up.
        logger.warning(
            "%s rejected native tool fields (%s); retrying flattened history",
            label,
            exc,
        )
        fallback = _flatten_for_template(conversation)
        return encodable.apply_chat_template(fallback, **kwargs)


def _flatten_for_template(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Legacy text-only history used when a template rejects native tool fields."""
    flattened: List[Dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        content = content or ""
        tool_calls = message.get("tool_calls") or []
        if tool_calls:
            parts = [content] if content else []
            for call in tool_calls:
                fn = call.get("function", call) if isinstance(call, dict) else {}
                args = _argument_value(fn.get("arguments", {}))
                parts.append(
                    "<tool_call>\n"
                    + json.dumps({"name": fn.get("name", ""), "arguments": args})
                    + "\n</tool_call>"
                )
            content = "\n".join(parts).strip()
        elif message.get("role") == "tool":
            name = message.get("name") or "unknown"
            content = f"Tool result for {name}:\n{content}"
        flattened.append({"role": message.get("role", "user"), "content": content})
    return flattened


def _argument_value(raw: Any) -> Any:
    """Normalize tool arguments to a dict without double-encoding JSON."""
    if isinstance(raw, str):
        parsed, error = parse_tool_arguments(raw)
        return parsed if error is None else {}
    if isinstance(raw, dict):
        return raw
    return {}


class _ToolMarkupFilter:
    """Strip tool-call markup from streamed text while it is being generated."""

    _OPEN_RE = re.compile(
        r"<\s*(tool_call|function_call|tool|function)\s*>", re.IGNORECASE
    )

    def __init__(self) -> None:
        self._buffer = ""
        self._in_tool = False
        self._close_tag = ""

    def feed(self, text: str) -> List[str]:
        self._buffer += text
        out: List[str] = []
        while self._buffer:
            if self._in_tool:
                idx = self._buffer.find(self._close_tag)
                if idx == -1:
                    hold = 0
                    for length in range(1, len(self._close_tag)):
                        if self._buffer.endswith(self._close_tag[:length]):
                            hold = length
                            break
                    # Keep the partial closing tag so the next chunk can
                    # complete it; everything before it is tool-call markup.
                    self._buffer = self._buffer[-hold:] if hold else ""
                    break
                self._buffer = self._buffer[idx + len(self._close_tag) :]
                self._in_tool = False
                self._close_tag = ""
                continue

            match = self._OPEN_RE.search(self._buffer)
            if match is None:
                # Hold a possible partial opening tag so `<tool_call>` split
                # across stream chunks never leaks into the UI.
                hold = self._partial_open_suffix(self._buffer)
                emit = len(self._buffer) - hold
                if emit > 0:
                    out.append(self._buffer[:emit])
                    self._buffer = self._buffer[emit:]
                break
            if match.start() > 0:
                out.append(self._buffer[: match.start()])
            self._in_tool = True
            self._close_tag = f"</{match.group(1)}>"
            self._buffer = self._buffer[match.end() :]
        return out

    def flush(self) -> List[str]:
        out = []
        if not self._in_tool and self._buffer:
            out.append(self._buffer)
        self._buffer = ""
        return out

    @staticmethod
    def _partial_open_suffix(text: str) -> int:
        idx = text.rfind("<")
        if idx == -1:
            return 0
        suffix = text[idx:]
        if len(suffix) > 32:
            return 0
        if re.fullmatch(r"</?[A-Za-z_][\w-]*\s*/?\s*>?", suffix):
            return len(suffix)
        return 0


class TransformersBackend(ModelBackend):
    """Local inference with ``AutoModelForCausalLM`` or ``AutoModelForMultimodalLM``.

    Text mode uses ``AutoTokenizer``; multimodal mode templates with
    ``AutoProcessor`` so attached images become ``pixel_values``. Inference is
    offloaded to worker threads and serialized per backend instance, and an
    event-backed ``StoppingCriteria`` lets cancellation halt generation at the
    next token instead of leaving a thread running.
    """

    _TOOL_CALL_OPEN_RE = re.compile(
        r"<\s*(?:tool_call|function_call|tool|function)\s*>", re.IGNORECASE
    )
    _TOOL_CALL_BLOCK_RE = re.compile(
        r"<\s*(tool_call|function_call|tool|function)\s*>.*?<\s*/\s*\1\s*>",
        re.IGNORECASE | re.DOTALL,
    )

    def __init__(
        self,
        model: str = "",
        device: str = "auto",
        dtype: str = "auto",
        is_multi_model: bool = False,
    ):
        self.model = model
        self._is_multi_model = is_multi_model
        self._device = device
        self._dtype = dtype
        self._loaded = False
        self._loaded_model_id: Optional[str] = None
        self._model = None
        self._tokenizer = None
        self._processor = None
        self._eos_token_ids: Optional[List[int]] = None
        self._mode: Optional[_Mode] = None
        self._state_lock = threading.RLock()
        self._async_lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._last_stop_event: Optional[threading.Event] = None

    # -- loading -------------------------------------------------------------

    def _device_map(self) -> str:
        return self._device if self._device != "auto" else "auto"

    def _resolved_dtype(self) -> Any:
        # ``balanced`` is a device_map value, not a dtype. ``auto`` lets the
        # checkpoint's stored dtype win (passing None is the transformers API).
        if self._dtype in ("auto", "balanced"):
            return None
        try:
            import torch
        except ImportError as exc:
            raise ImportError(
                "PyTorch is required to use a non-auto dtype with the "
                "transformers backend. Install with: pip install '.[transformers]'"
            ) from exc
        dtypes = {
            "float16": torch.float16,
            "bfloat16": torch.bfloat16,
            "float32": torch.float32,
        }
        if self._dtype not in dtypes:
            raise ValueError(f"Unsupported datatype: {self._dtype}")
        return dtypes[self._dtype]

    def _release_locked(self) -> None:
        self._model = None
        self._tokenizer = None
        self._processor = None
        self._mode = None
        self._eos_token_ids = None
        self._loaded = False
        self._loaded_model_id = None
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception as exc:
            logger.debug("Could not release Torch CUDA cache: %s", exc)

    def _ensure_loaded(self, requested_model: Optional[str] = None) -> None:
        model_id = requested_model or self.model
        if not model_id:
            raise ValueError("No model specified for the transformers backend")
        with self._state_lock:
            if self._loaded and self._loaded_model_id == model_id:
                return
            if self._loaded:
                logger.info(
                    "Switching transformers model %s -> %s",
                    self._loaded_model_id,
                    model_id,
                )
                self._release_locked()
            try:
                import torch  # noqa: F401  (validates the optional dependency early)
            except ImportError as exc:
                raise ImportError(
                    "The 'transformers', 'torch', 'accelerate', and 'torchvision' "
                    "packages are required for the transformers backend. Install "
                    "them with: pip install '.[transformers]'"
                ) from exc

            mode: _Mode = _MultimodalMode() if self._is_multi_model else _TextMode()
            logger.info(
                "Loading %s model %s (device=%s, dtype=%s)",
                mode.name,
                model_id,
                self._device,
                self._dtype,
            )
            model, tokenizer, processor = mode.load(self, model_id)
            self._model = model
            self._tokenizer = tokenizer
            self._processor = processor
            self._mode = mode
            if self._tokenizer is not None:
                get_pad = getattr(self._tokenizer, "pad_token", None)
                if get_pad is None and getattr(self._tokenizer, "eos_token", None):
                    self._tokenizer.pad_token = self._tokenizer.eos_token
            self._eos_token_ids = self._resolve_eos_token_ids()
            self.model = model_id
            self._loaded_model_id = model_id
            self._loaded = True
            logger.info("Model %s loaded successfully", model_id)

    def _get_async_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock_loop is not loop or self._async_lock is None:
            self._lock_loop = loop
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def _resolve_eos_token_ids(self) -> Optional[List[int]]:
        ids: set[int] = set()
        if self._tokenizer is None:
            return None
        base_eos = getattr(self._tokenizer, "eos_token_id", None)
        if isinstance(base_eos, list):
            ids.update(base_eos)
        elif base_eos is not None:
            ids.add(base_eos)

        gen_config = getattr(self._model, "generation_config", None)
        config_eos = getattr(gen_config, "eos_token_id", None)
        if isinstance(config_eos, list):
            ids.update(config_eos)
        elif config_eos is not None:
            ids.add(config_eos)

        for special in ("<|im_end|>", "<|eot_id|>", "<|end|>"):
            try:
                tok_id = self._tokenizer.convert_tokens_to_ids(special)
            except Exception as exc:
                logger.debug("Could not resolve special token %s: %s", special, exc)
                continue
            if tok_id is not None and tok_id != getattr(
                self._tokenizer, "unk_token_id", None
            ):
                ids.add(tok_id)
        return list(ids) if ids else None

    # -- encoding helpers -----------------------------------------------------

    def _encodable(self) -> Any:
        return self._tokenizer if self._tokenizer is not None else self._processor

    def _to_device(self, encoded: Dict[str, Any]) -> Dict[str, Any]:
        target = getattr(self._model, "device", None)
        if hasattr(encoded, "to") and target is not None:
            encoded = encoded.to(target)
        return dict(encoded)

    def _encode(
        self, messages: List[Message], tools: Optional[List[Dict]]
    ) -> Dict[str, Any]:
        if self._mode is None:
            raise RuntimeError("Transformers backend is not loaded")
        return self._mode.encode(self, messages, tools)

    def _decode_tokens(self, tokens: Any, skip_special_tokens: bool = True) -> str:
        encodable = self._encodable()
        decode = getattr(encodable, "decode", None)
        if decode is None:
            return ""
        try:
            return decode(tokens, skip_special_tokens=skip_special_tokens)
        except TypeError:
            return decode(tokens)

    @staticmethod
    def _token_count(tokens: Any) -> int:
        shape = getattr(tokens, "shape", None)
        if shape:
            return int(shape[1] if len(shape) > 1 else shape[0])
        try:
            return int(len(tokens))
        except TypeError:
            return 0

    @staticmethod
    def _inference_context() -> Any:
        try:
            import torch
        except ImportError:
            return nullcontext()
        return torch.no_grad()

    # -- tool parsing ---------------------------------------------------------

    def _calls_from_parsed(self, parsed: Any) -> List[ToolCall]:
        if not parsed:
            return []
        if isinstance(parsed, dict):
            entries = parsed.get("tool_calls") or []
            if not entries and ("name" in parsed or "function" in parsed):
                entries = [parsed]
        elif isinstance(parsed, list):
            entries = parsed
        else:
            return []

        calls: List[ToolCall] = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function", entry)
            if not isinstance(fn, dict):
                continue
            name = fn.get("name") or entry.get("name") or ""
            raw_args = fn.get("arguments", entry.get("arguments", {}))
            if isinstance(raw_args, str):
                params, error = parse_tool_arguments(raw_args)
            elif isinstance(raw_args, dict):
                params, error = raw_args, None
            else:
                params, error = {}, None
            calls.append(
                ToolCall(
                    id=str(entry.get("id") or f"call_{index}"),
                    name=str(name),
                    description="",
                    parameters=params,
                    parse_error=error,
                )
            )
        return calls

    def _parse_tool_calls(self, text: str) -> List[ToolCall]:
        tool_calls: List[ToolCall] = []
        decoder = json.JSONDecoder()
        for match in self._TOOL_CALL_OPEN_RE.finditer(text):
            start = match.end()
            try:
                data, _ = decoder.raw_decode(text, start)
            except json.JSONDecodeError:
                logger.warning("Failed to parse tool call JSON at pos %d", start)
                name_match = re.search(r'"name"\s*:\s*"([^"]*)"', text[start:])
                if name_match:
                    tool_calls.append(
                        ToolCall(
                            id=f"call_{len(tool_calls)}",
                            name=name_match.group(1),
                            description="",
                            parameters={},
                            parse_error=TOOL_CALL_PARSE_ERROR,
                        )
                    )
                continue
            calls = self._calls_from_parsed(data)
            for call in calls:
                call.id = f"call_{len(tool_calls)}"
                tool_calls.append(call)
        return tool_calls

    @staticmethod
    def _strip_think(text: str) -> str:
        parser = _StreamingThinkParser()
        pieces = parser.feed(text) + parser.flush()
        return "".join(value for kind, value in pieces if kind == "text")

    def _parse_output(
        self, text: str, tools: Optional[List[Dict]], prefix: str = ""
    ) -> Tuple[str, List[ToolCall]]:
        calls: List[ToolCall] = []
        content: Optional[str] = None
        tokenizer = self._tokenizer
        if tools and tokenizer is not None and hasattr(tokenizer, "parse_response"):
            try:
                parsed = tokenizer.parse_response(text, tools=tools, prefix=prefix)
                calls = self._calls_from_parsed(parsed)
                if isinstance(parsed, dict):
                    candidate = parsed.get("content")
                    if isinstance(candidate, str):
                        content = candidate
                    elif isinstance(candidate, list):
                        content = "".join(
                            str(part.get("text", ""))
                            for part in candidate
                            if isinstance(part, dict)
                        )
            except Exception as exc:
                logger.debug(
                    "Tokenizer parse_response unavailable (%s); using XML fallback", exc
                )

        if not calls:
            calls = self._parse_tool_calls(text) if tools else []
        if content is None:
            content = self._TOOL_CALL_BLOCK_RE.sub("", text)
        return self._strip_think(content).strip(), calls

    # -- generation -----------------------------------------------------------

    def _generate_kwargs(
        self,
        encoded: Dict[str, Any],
        max_tokens: int,
        temperature: float,
        streamer: Any = None,
        stopping_criteria: Any = None,
    ) -> Dict[str, Any]:
        use_sample = temperature > 0
        kwargs: Dict[str, Any] = dict(encoded)
        kwargs.update(
            max_new_tokens=max_tokens,
            temperature=temperature if use_sample else None,
            do_sample=use_sample,
            top_p=1.0 if not use_sample else None,
            eos_token_id=self._eos_token_ids,
            pad_token_id=getattr(self._encodable(), "pad_token_id", None),
        )
        if streamer is not None:
            kwargs["streamer"] = streamer
        if stopping_criteria is not None:
            kwargs["stopping_criteria"] = stopping_criteria
        return kwargs

    async def generate(
        self,
        model: Optional[str],
        messages: List[Message],
        tools: Optional[List[Dict]] = None,
        max_tokens: int = MAX_TOKENS,
        temperature: float = TEMPERATURE,
    ) -> ModelResponse:
        stop_event = threading.Event()
        async with self._get_async_lock():
            task = asyncio.create_task(
                asyncio.to_thread(
                    self._generate_sync,
                    model,
                    messages,
                    tools,
                    max_tokens,
                    temperature,
                    stop_event,
                )
            )
            try:
                return await task
            except asyncio.CancelledError:
                stop_event.set()
                task.cancel()
                raise

    def _generate_sync(
        self,
        model: Optional[str],
        messages: List[Message],
        tools: Optional[List[Dict]],
        max_tokens: int,
        temperature: float,
        stop_event: threading.Event,
    ) -> ModelResponse:
        try:
            self._ensure_loaded(model)
            logger.debug(
                "Generating response with %s: model=%s, messages=%s, tools=%s",
                self.__class__.__name__,
                model or self.model,
                messages,
                tools if tools else [],
            )
            encoded = self._encode(messages, tools)
            prefix = self._decode_tokens(
                encoded.get("input_ids"), skip_special_tokens=False
            )
            criteria = self._make_stopping_criteria(
                stop_event, self._token_count(encoded.get("input_ids"))
            )
            kwargs = self._generate_kwargs(
                encoded, max_tokens, temperature, stopping_criteria=criteria[0]
            )
            with self._inference_context():
                output_ids = self._model.generate(**kwargs)
            new_tokens = (
                output_ids[0][self._token_count(encoded.get("input_ids")) :]
                if output_ids is not None
                else []
            )
            text = self._decode_tokens(new_tokens)
            clean, tool_calls = self._parse_output(text, tools, prefix)
            return ModelResponse(
                content=clean,
                tool_calls=tool_calls or None,
                finish_reason="tool_calls" if tool_calls else "stop",
                usage=Usage(
                    prompt_tokens=self._token_count(encoded.get("input_ids")),
                    completion_tokens=self._token_count(new_tokens),
                ),
            )
        except Exception as exc:
            logger.exception("Error in %s.generate: %s", self.__class__.__name__, exc)
            return ModelResponse(
                content="", tool_calls=None, finish_reason="error", error=str(exc)
            )

    def _make_stopping_criteria(
        self, stop_event: threading.Event, prompt_len: int
    ) -> Tuple[Any, Any]:
        """Build an event-backed stopping criteria, returning ``(list, criteria)``."""
        self._last_stop_event = stop_event
        try:
            import torch
            from transformers.generation.stopping_criteria import (
                StoppingCriteria,
                StoppingCriteriaList,
            )
        except Exception as exc:
            logger.debug("StoppingCriteria unavailable: %s", exc)
            return None, None

        count_tokens = self._token_count

        class _EventStoppingCriteria(StoppingCriteria):
            def __init__(self) -> None:
                self.generated = 0

            def __call__(self, input_ids: Any, scores: Any, **kwargs: Any) -> Any:
                stop = stop_event.is_set()
                total = count_tokens(input_ids)
                self.generated = max(self.generated, max(0, total - prompt_len))
                return torch.full(
                    (getattr(input_ids, "shape", [1])[0],),
                    stop,
                    device=getattr(input_ids, "device", None),
                    dtype=torch.bool,
                )

        criteria = _EventStoppingCriteria()
        return StoppingCriteriaList([criteria]), criteria

    async def stream_generate(
        self,
        messages: List[Message],
        tools: Optional[List[Dict]] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[StreamEvent]:
        async with self._get_async_lock():
            await asyncio.to_thread(self._ensure_loaded, None)
            encoded = await asyncio.to_thread(self._encode, messages, tools)
            prefix = self._decode_tokens(
                encoded.get("input_ids"), skip_special_tokens=False
            )
            prompt_len = self._token_count(encoded.get("input_ids"))

            from transformers import TextIteratorStreamer

            streamer = TextIteratorStreamer(
                self._encodable(), skip_prompt=True, skip_special_tokens=True
            )
            stop_event = threading.Event()
            criteria_list, criteria = self._make_stopping_criteria(
                stop_event, prompt_len
            )
            kwargs = self._generate_kwargs(
                encoded,
                max_tokens or MAX_TOKENS,
                configs.temperature,
                streamer=streamer,
                stopping_criteria=criteria_list,
            )

            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[Tuple[str, Any]] = asyncio.Queue()
            gen_error: List[BaseException] = []
            output_ids: List[Any] = []
            stop_signalled = threading.Event()

            def signal_stop() -> None:
                if stop_signalled.is_set():
                    return
                stop_signalled.set()
                stop_event.set()
                try:
                    streamer.text_queue.put(streamer.stop_signal)
                except Exception as exc:
                    logger.debug("Could not signal streamer stop: %s", exc)

            def run_generate() -> None:
                try:
                    with self._inference_context():
                        output_ids.append(self._model.generate(**kwargs))
                except BaseException as exc:
                    gen_error.append(exc)
                finally:
                    signal_stop()

            def run_reader() -> None:
                try:
                    for text in streamer:
                        loop.call_soon_threadsafe(queue.put_nowait, ("chunk", text))
                except BaseException as exc:
                    loop.call_soon_threadsafe(queue.put_nowait, ("error", exc))
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, ("done", None))

            gen_thread = threading.Thread(target=run_generate, daemon=True)
            reader_thread = threading.Thread(target=run_reader, daemon=True)
            gen_thread.start()
            reader_thread.start()

            raw_output = ""
            tool_filter = _ToolMarkupFilter()
            think_parser = _StreamingThinkParser()
            try:
                while True:
                    kind, payload = await queue.get()
                    if kind == "done":
                        break
                    if kind == "error":
                        raise payload
                    raw_output += str(payload)
                    for clean in tool_filter.feed(str(payload)):
                        for think_kind, value in think_parser.feed(clean):
                            if value:
                                yield (
                                    ThinkingChunk(value)
                                    if think_kind == "thinking"
                                    else TextChunk(value)
                                )
                for clean in tool_filter.flush():
                    for think_kind, value in think_parser.feed(clean):
                        if value:
                            yield (
                                ThinkingChunk(value)
                                if think_kind == "thinking"
                                else TextChunk(value)
                            )
                for think_kind, value in think_parser.flush():
                    if value:
                        yield (
                            ThinkingChunk(value)
                            if think_kind == "thinking"
                            else TextChunk(value)
                        )

                if gen_error:
                    raise gen_error[0]

                _, tool_calls = self._parse_output(raw_output, tools, prefix)
                if tool_calls:
                    yield ToolCallChunk(tool_calls)

                completion = 0
                estimated = False
                if output_ids and output_ids[0] is not None:
                    all_tokens = output_ids[0]
                    if isinstance(all_tokens, (list, tuple)):
                        all_tokens = all_tokens[0] if all_tokens else None
                    completion = (
                        max(0, self._token_count(all_tokens) - prompt_len)
                        if all_tokens is not None
                        else 0
                    )
                elif criteria is not None and getattr(criteria, "generated", 0):
                    completion = int(criteria.generated)
                else:
                    completion = estimate_tokens(raw_output)
                    estimated = True
                yield UsageChunk(
                    Usage(
                        prompt_tokens=prompt_len,
                        completion_tokens=completion,
                        estimated=estimated,
                    )
                )
            except asyncio.CancelledError:
                signal_stop()
                raise
            finally:
                signal_stop()
                # Join worker threads in an executor so cleanup never blocks
                # the event loop; bounded in case a model ignores cancellation.
                for thread in (reader_thread, gen_thread):
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(asyncio.to_thread(thread.join, 5.0)),
                            timeout=6.0,
                        )
                    except Exception as exc:
                        logger.debug(
                            "Timed out joining transformers worker thread: %s", exc
                        )


__all__ = ["TransformersBackend"]
