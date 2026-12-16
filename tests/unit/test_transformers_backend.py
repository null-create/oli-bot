"""Hermetic tests for the local Transformers backend.

No model weights, network access, or Torch installation are needed: the Auto
classes, tokenizer/processor, and model are fakes installed in ``sys.modules``.
"""

from __future__ import annotations

import asyncio
import json
import queue
import sys
import threading
import time
import types
from contextlib import contextmanager
from typing import Any

import pytest

from oli_bot.backends import TransformersBackend
from oli_bot.backends.base import TOOL_CALL_PARSE_ERROR
from oli_bot.models import (
    ImageAttachment,
    Message,
    TextChunk,
    ThinkingChunk,
    ToolCallChunk,
    UsageChunk,
)


class FakeTensor:
    def __init__(self, values, shape=None):
        self.values = values
        self.shape = shape or (1, len(values))

    def __len__(self):
        return self.shape[-1]

    def __getitem__(self, key):
        if isinstance(key, slice):
            return FakeTensor(self.values[key], (len(self.values[key]),))
        return self.values[key]


class FakeTokenizer:
    def __init__(self, *, calls=None, parse_response=None, response_template=None):
        self.calls = calls if calls is not None else []
        self.pad_token_id = 0
        self.eos_token_id = 2
        self.unk_token_id = 1
        self.pad_token = "<pad>"
        self.eos_token = "</s>"
        self.response_template = response_template
        self._parse_response = parse_response
        self.decoded_prefix = "PREFIX:"

    def convert_tokens_to_ids(self, token):
        return {"<|im_end|>": 3, "<|eot_id|>": 4, "<|end|>": 5}.get(token, 1)

    def decode(self, tokens, skip_special_tokens=True):
        return self.decoded_prefix

    def apply_chat_template(self, conversation, **kwargs):
        self.calls.append((conversation, kwargs))
        n = len(conversation)
        return {
            "input_ids": FakeTensor([1] * n),
            "attention_mask": FakeTensor([1] * n),
        }

    def parse_response(self, text, *, prefix=None, tools=None):
        if self._parse_response is None:
            raise AttributeError("no response_template")
        return self._parse_response(text, prefix=prefix, tools=tools)


class FakeProcessor:
    def __init__(self, tokenizer=None, calls=None):
        self.tokenizer = tokenizer or FakeTokenizer()
        self.calls = calls if calls is not None else []
        self.pad_token_id = 0

    def decode(self, tokens, skip_special_tokens=True):
        return self.tokenizer.decode(tokens, skip_special_tokens=skip_special_tokens)

    def apply_chat_template(self, conversation, **kwargs):
        self.calls.append((conversation, kwargs))
        return {
            "input_ids": FakeTensor([1] * len(conversation)),
            "attention_mask": FakeTensor([1] * len(conversation)),
            "pixel_values": FakeTensor([0.5, 0.25], shape=(1, 2)),
        }


class FakeModel:
    def __init__(
        self, *, output_tokens=None, device="cpu", streamer=None, result_len=0
    ):
        self.device = device
        self.calls = []
        self.streamer = streamer
        self.output_tokens = output_tokens or []
        self.result_len = result_len
        self.generation_config = types.SimpleNamespace(eos_token_id=None)
        self.stopped = False

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        streamer = kwargs.get("streamer")
        if streamer is not None:
            criteria = kwargs.get("stopping_criteria") or []
            for token in self.output_tokens:
                if any(bool(c(kwargs["input_ids"], None)) for c in criteria):
                    self.stopped = True
                    break
                streamer.text_queue.put(token)
                time.sleep(0.02)
            if self.result_len:
                return [FakeTensor([1] * self.result_len, shape=(1, self.result_len))]
            return None
        tokens = self.output_tokens or [11, 12]
        return [FakeTensor(tokens, shape=(1, len(tokens)))]


class FakeStreamer:
    def __init__(self, tokenizer, **kwargs):
        self.text_queue = queue.Queue()
        self.stop_signal = None

    def __iter__(self):
        while True:
            value = self.text_queue.get()
            if value is self.stop_signal:
                break
            yield value


class FakeStoppingCriteria:
    def __init__(self):
        self.generated = 0

    def __call__(self, input_ids, scores=None, **kwargs):
        return True


class FakeStoppingCriteriaList(list):
    pass


@contextmanager
def _no_grad():
    yield


@pytest.fixture
def fake_libs(monkeypatch):
    """Install minimal fake torch/transformers modules for the test."""
    torch = types.ModuleType("torch")
    torch.float16 = "float16"
    torch.bfloat16 = "bfloat16"
    torch.float32 = "float32"
    torch.bool = "bool"
    torch.no_grad = _no_grad
    torch.full = lambda shape, value, **kwargs: bool(value)
    torch.cuda = types.SimpleNamespace(
        is_available=lambda: False, empty_cache=lambda: None
    )

    transformers = types.ModuleType("transformers")
    transformers.__path__ = []
    transformers.TextIteratorStreamer = FakeStreamer

    generation = types.ModuleType("transformers.generation")
    generation.__path__ = []
    stopping = types.ModuleType("transformers.generation.stopping_criteria")
    stopping.StoppingCriteria = FakeStoppingCriteria
    stopping.StoppingCriteriaList = FakeStoppingCriteriaList
    transformers.generation = generation
    generation.stopping_criteria = stopping

    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    monkeypatch.setitem(sys.modules, "transformers.generation", generation)
    monkeypatch.setitem(
        sys.modules, "transformers.generation.stopping_criteria", stopping
    )
    return transformers


def _text_backend(model="text-model", **kwargs):
    return TransformersBackend(model=model, **kwargs)


def test_text_mode_loads_auto_causal_lm(fake_libs):
    calls = {}
    tokenizer = FakeTokenizer()

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name):
            calls["tokenizer"] = name
            return tokenizer

    class AutoModelForCausalLM:
        @staticmethod
        def from_pretrained(name, **kwargs):
            calls["model"] = (name, kwargs)
            return FakeModel()

    fake_libs.AutoTokenizer = AutoTokenizer
    fake_libs.AutoModelForCausalLM = AutoModelForCausalLM

    backend = _text_backend()
    backend._ensure_loaded()

    assert calls["tokenizer"] == "text-model"
    assert calls["model"][0] == "text-model"
    assert backend._mode.name == "text"
    assert not hasattr(fake_libs, "AutoModelForMultimodalLM")


def test_multimodal_mode_loads_processor_and_multimodal_model(fake_libs):
    calls = {}
    processor = FakeProcessor()

    class AutoProcessor:
        @staticmethod
        def from_pretrained(name):
            calls["processor"] = name
            return processor

    class AutoModelForMultimodalLM:
        @staticmethod
        def from_pretrained(name, **kwargs):
            calls["model"] = (name, kwargs)
            return FakeModel()

    fake_libs.AutoProcessor = AutoProcessor
    fake_libs.AutoModelForMultimodalLM = AutoModelForMultimodalLM

    backend = _text_backend(model="vision-model", is_multi_model=True)
    backend._ensure_loaded()

    assert calls["processor"] == "vision-model"
    assert calls["model"][0] == "vision-model"
    assert backend._mode.name == "multimodal"
    assert backend._tokenizer is processor.tokenizer


@pytest.mark.asyncio
async def test_multimodal_generate_passes_pixel_values(fake_libs, monkeypatch):
    class FakePILImage:
        def open(self, fp):
            return self

        def convert(self, mode):
            assert mode == "RGB"
            return self

    monkeypatch.setattr("PIL.Image.open", FakePILImage().open, raising=False)
    processor = FakeProcessor()
    model = FakeModel()

    class AutoProcessor:
        @staticmethod
        def from_pretrained(name):
            return processor

    class AutoModelForMultimodalLM:
        @staticmethod
        def from_pretrained(name, **kwargs):
            return model

    fake_libs.AutoProcessor = AutoProcessor
    fake_libs.AutoModelForMultimodalLM = AutoModelForMultimodalLM

    backend = _text_backend(model="vision-model", is_multi_model=True)
    message = Message(
        role="user",
        content="what is this?",
        images=[ImageAttachment(data=b"fake-png", media_type="image/png")],
    )
    response = await backend.generate(None, [message])

    assert "pixel_values" in model.calls[0]
    assert processor.calls[0][0][0]["content"][0]["type"] == "image"
    assert response.finish_reason == "stop"
    assert response.usage.prompt_tokens == 1


@pytest.mark.asyncio
async def test_text_only_turns_work_in_both_modes(fake_libs):
    for multi in (False, True):
        tokenizer = FakeTokenizer()
        processor = FakeProcessor(tokenizer=tokenizer)

        class AutoTokenizer:
            @staticmethod
            def from_pretrained(name):
                return tokenizer

        class AutoProcessor:
            @staticmethod
            def from_pretrained(name):
                return processor

        class AutoModelForCausalLM:
            @staticmethod
            def from_pretrained(name, **kwargs):
                return FakeModel(output_tokens=[1, 2])

        class AutoModelForMultimodalLM:
            @staticmethod
            def from_pretrained(name, **kwargs):
                return FakeModel(output_tokens=[1, 2])

        fake_libs.AutoTokenizer = AutoTokenizer
        fake_libs.AutoProcessor = AutoProcessor
        fake_libs.AutoModelForCausalLM = AutoModelForCausalLM
        fake_libs.AutoModelForMultimodalLM = AutoModelForMultimodalLM

        backend = _text_backend(model=f"m-{multi}", is_multi_model=multi)
        response = await backend.generate(None, [Message(role="user", content="hello")])
        assert response.content == "PREFIX:"
        assert response.finish_reason == "stop"
        assert response.error == ""


def test_changing_model_reloads_it(fake_libs):
    loaded = []
    tokenizer = FakeTokenizer()

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name):
            return tokenizer

    class AutoModelForCausalLM:
        @staticmethod
        def from_pretrained(name, **kwargs):
            loaded.append(name)
            return FakeModel()

    fake_libs.AutoTokenizer = AutoTokenizer
    fake_libs.AutoModelForCausalLM = AutoModelForCausalLM

    backend = _text_backend(model="first")
    backend._ensure_loaded()
    backend._ensure_loaded("second")

    assert loaded == ["first", "second"]
    assert backend._loaded_model_id == "second"
    assert backend.model == "second"


def test_tool_arguments_round_trip_as_dicts(fake_libs):
    tokenizer = FakeTokenizer()

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name):
            return tokenizer

    class AutoModelForCausalLM:
        @staticmethod
        def from_pretrained(name, **kwargs):
            return FakeModel()

    fake_libs.AutoTokenizer = AutoTokenizer
    fake_libs.AutoModelForCausalLM = AutoModelForCausalLM

    backend = _text_backend()
    backend._ensure_loaded()
    message = Message(
        role="assistant",
        content="",
        tool_calls=[
            {
                "id": "1",
                "type": "function",
                "function": {"name": "write_file", "arguments": '{"path":"a.txt"}'},
            }
        ],
    )
    backend._encode([message], tools=[])

    formatted = tokenizer.calls[0][0]
    assert formatted[0]["tool_calls"][0]["function"]["arguments"] == {"path": "a.txt"}


def test_tool_markup_filter_hides_markup():
    backend = _text_backend()
    raw = 'before <tool_call>{"name":"do","arguments":{"a":1}}</tool_call> after'
    text, calls = backend._parse_output(raw, tools=[{"name": "do"}])
    assert text == "before  after"
    assert calls[0].parameters == {"a": 1}
    assert "tool_call" not in text


def test_malformed_tool_arguments_surface_parse_error():
    tokenizer = FakeTokenizer(
        parse_response=lambda text, **kwargs: {
            "content": "",
            "tool_calls": [
                {"function": {"name": "do", "arguments": '{"a":'}},
            ],
        }
    )
    backend = _text_backend()
    backend._tokenizer = tokenizer

    _, calls = backend._parse_output(
        "<tool_do>truncated</tool_do>", tools=[{"name": "do"}]
    )

    assert calls[0].parse_error == TOOL_CALL_PARSE_ERROR
    assert calls[0].parameters == {}


@pytest.mark.asyncio
async def test_event_loop_responsive_and_cancellation_stops_generation(fake_libs):
    tokenizer = FakeTokenizer()

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name):
            return tokenizer

    def parse_response(text, *, prefix=None, tools=None):
        return {
            "content": text.replace("<tool_call>", "").split("</tool_call>")[0],
            "tool_calls": [],
        }

    tokenizer._parse_response = parse_response

    model = FakeModel(output_tokens=[f"chunk-{i} " for i in range(40)])

    class AutoModelForCausalLM:
        @staticmethod
        def from_pretrained(name, **kwargs):
            return model

    fake_libs.AutoTokenizer = AutoTokenizer
    fake_libs.AutoModelForCausalLM = AutoModelForCausalLM

    backend = _text_backend()
    backend._ensure_loaded()

    events = []

    async def collect():
        async for event in backend.stream_generate(
            [Message(role="user", content="go")]
        ):
            events.append(event)

    consumer = asyncio.create_task(collect())
    await asyncio.sleep(0.08)
    assert any(isinstance(e, TextChunk) for e in events)
    assert backend._last_stop_event is not None

    # The event loop kept running while generation was in a worker thread.
    ticks = 0
    for _ in range(10):
        await asyncio.sleep(0.005)
        ticks += 1
    assert ticks == 10

    stop_event = backend._last_stop_event
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert stop_event.is_set()
    await asyncio.sleep(0.05)
    assert model.stopped


@pytest.mark.asyncio
async def test_stream_hides_tool_markup_and_reports_exact_usage(fake_libs):
    tokenizer = FakeTokenizer()

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name):
            return tokenizer

    class AutoModelForCausalLM:
        @staticmethod
        def from_pretrained(name, **kwargs):
            return FakeModel()

    fake_libs.AutoTokenizer = AutoTokenizer
    fake_libs.AutoModelForCausalLM = AutoModelForCausalLM

    backend = _text_backend()
    backend._ensure_loaded()
    backend._model = FakeModel(result_len=6)

    pieces = [
        "before ",
        "<tool_call",
        '>{"name":"do",',
        '"arguments":{"a":1}}</tool_c',
        "all>",
        " after",
    ]

    class ChunkedStreamer(FakeStreamer):
        def __iter__(self):
            for piece in pieces:
                yield piece

    fake_libs.TextIteratorStreamer = ChunkedStreamer
    events = [
        event
        async for event in backend.stream_generate(
            [Message(role="user", content="go")], tools=[{"name": "do"}]
        )
    ]

    texts = [e.text for e in events if isinstance(e, TextChunk)]
    calls = [e for e in events if isinstance(e, ToolCallChunk)]
    usage = [e for e in events if isinstance(e, UsageChunk)]

    assert "".join(texts) == "before  after"
    assert calls[0].tool_calls[0].parameters == {"a": 1}
    assert usage[-1].usage.completion_tokens == 5
    assert usage[-1].usage.estimated is False
    assert isinstance(events[-1], UsageChunk)
