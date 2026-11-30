from __future__ import annotations

import json
import logging
from typing import AsyncIterator, Dict, List, Optional

from huggingface_hub import AsyncInferenceClient, ChatCompletionOutput

from ..models import (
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
    ModelBackend,
    StreamEvent,
    call_with_retries,
    estimate_tokens,
    tool_call_from_raw,
)
from .messages import _format_messages, _format_tools
from .streaming import _StreamingThinkParser

logger = logging.getLogger(__name__)


class HuggingFaceBackend(ModelBackend):
    """HuggingFace Inference backend using the official huggingface_hub SDK.

    When ``remote`` is True the client connects to the HuggingFace Inference
    API (requires a valid ``api_key``).  When False (the default) it connects
    to a local inference server at ``base_url`` (e.g. TGI, vLLM).
    """

    def __init__(
        self,
        model: str,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        # A local inference server only needs ``base_url``; the hosted API
        # needs both a model id and an API key. Passing ``self.model`` as the
        # client's base_url was wrong whenever a real model id was supplied
        # (it made the SDK treat "meta-llama/..." as a URL).
        if not model and not base_url:
            raise ValueError("A model id or base_url is required")
        if not base_url and not api_key:
            raise ValueError(
                "An api_key is required when connecting to the remote "
                "HuggingFace Inference API"
            )
        self.model = model or base_url
        self.api_key = api_key
        self.base_url = base_url
        # The SDK treats ``base_url`` as an alias for ``model`` and rejects
        # both at once. Prefer the local URL when one is configured so the
        # client doesn't accidentally target the hosted API with a local
        # model id; ``create(model=...)`` still carries the model name.
        self.client = AsyncInferenceClient(
            base_url=base_url or model, api_key=api_key
        )

    def set_base_url(self, url: str) -> None:
        self.base_url = url
        self.client = AsyncInferenceClient(base_url=url, api_key=self.api_key)

    async def generate(
        self,
        model: Optional[str],
        messages: List[Message],
        tools: Optional[List[Dict]] = None,
        max_tokens: int = MAX_TOKENS,
        temperature: float = TEMPERATURE,
    ) -> ModelResponse:
        active_model = model or self.model
        logger.debug(
            "Generating response with %s: model=%s, messages=%s, tools=%s",
            self.__class__.__name__,
            active_model,
            messages,
            tools if tools else [],
        )
        try:
            response: ChatCompletionOutput = await call_with_retries(
                self.client.chat.completions.create,
                model=active_model,
                messages=_format_messages(messages, stringify_arguments=True),
                tools=_format_tools(tools) if tools else [],
                tool_choice="auto" if tools else "none",
                max_tokens=max_tokens,
                temperature=temperature,
            )
            message = response.choices[0].message
            tool_calls = []
            if message.tool_calls:
                tool_calls = [
                    ToolCall(
                        id=tc.id or f"call_{i}",
                        name=tc.function.name,
                        description=tc.function.description or "",
                        parameters=json.loads(tc.function.arguments or "{}"),
                    )
                    for i, tc in enumerate(message.tool_calls)
                ]
            usage = None
            usage_field = getattr(response, "usage", None)
            if (
                usage_field is not None
                and getattr(usage_field, "prompt_tokens", None) is not None
            ):
                usage = Usage(
                    prompt_tokens=usage_field.prompt_tokens,
                    completion_tokens=getattr(usage_field, "completion_tokens", 0) or 0,
                )
            else:
                usage = Usage(
                    prompt_tokens=estimate_tokens(
                        json.dumps(_format_messages(messages, stringify_arguments=True))
                    ),
                    completion_tokens=estimate_tokens(message.content or ""),
                    estimated=True,
                )
            return ModelResponse(
                content=message.content or "",
                tool_calls=tool_calls or None,
                finish_reason=response.choices[0].finish_reason or "stop",
                usage=usage,
            )
        except Exception as e:
            logger.exception(
                "Error in %s.generate: %s", self.__class__.__name__, str(e)
            )
            return ModelResponse(content="", tool_calls=None, finish_reason="error")

    async def stream_generate(
        self,
        messages: List[Message],
        tools: Optional[List[Dict]] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[StreamEvent]:
        try:
            stream = await call_with_retries(
                self.client.chat.completions.create,
                model=self.model,
                messages=_format_messages(messages, stringify_arguments=True),
                tools=_format_tools(tools or []),
                tool_choice="auto" if tools else "none",
                stream=True,
                **({"max_tokens": max_tokens} if max_tokens else {}),
            )
            tool_calls_acc: Dict[int, dict] = {}
            flushed = False
            parser = _StreamingThinkParser()
            streamed_text = ""
            chunk_usage = None
            async for chunk in stream:
                chunk_usage = getattr(chunk, "usage", None) or chunk_usage
                if chunk.choices and chunk.choices[0].delta:
                    delta = chunk.choices[0].delta
                    reasoning = getattr(delta, "reasoning_content", None)
                    if reasoning:
                        yield ThinkingChunk(reasoning)
                    if delta.content:
                        streamed_text += delta.content
                        for kind, text in parser.feed(delta.content):
                            if text:
                                yield (
                                    ThinkingChunk(text)
                                    if kind == "thinking"
                                    else TextChunk(text)
                                )
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            idx = tc.index
                            if idx not in tool_calls_acc:
                                tool_calls_acc[idx] = {
                                    "id": tc.id or f"call_{idx}",
                                    "name": "",
                                    "arguments": "",
                                }
                            if tc.function:
                                if tc.function.name:
                                    tool_calls_acc[idx]["name"] = tc.function.name
                                if tc.function.arguments:
                                    tool_calls_acc[idx][
                                        "arguments"
                                    ] += tc.function.arguments
                finish_reason = (
                    chunk.choices[0].finish_reason if chunk.choices else None
                )
                if (
                    finish_reason in ("tool_calls", "stop")
                    and tool_calls_acc
                    and not flushed
                ):
                    for data in tool_calls_acc.values():
                        logger.debug(
                            "HuggingFace raw tool call: id=%s name=%s arguments=%s",
                            data["id"],
                            data["name"],
                            data["arguments"],
                        )
                    tool_calls = [
                        tool_call_from_raw(data["id"], data["name"], data["arguments"])
                        for data in tool_calls_acc.values()
                    ]
                    yield ToolCallChunk(tool_calls)
                    flushed = True

            for kind, text in parser.flush():
                if text:
                    yield ThinkingChunk(text) if kind == "thinking" else TextChunk(text)

            if tool_calls_acc and not flushed:
                for data in tool_calls_acc.values():
                    logger.debug(
                        "HuggingFace raw tool call (fallback flush): id=%s name=%s arguments=%s",
                        data["id"],
                        data["name"],
                        data["arguments"],
                    )
                tool_calls = [
                    tool_call_from_raw(data["id"], data["name"], data["arguments"])
                    for data in tool_calls_acc.values()
                ]
                yield ToolCallChunk(tool_calls)

            if chunk_usage is not None:
                usage = Usage(
                    prompt_tokens=getattr(chunk_usage, "prompt_tokens", 0) or 0,
                    completion_tokens=getattr(chunk_usage, "completion_tokens", 0) or 0,
                )
            else:
                usage = Usage(
                    prompt_tokens=estimate_tokens(
                        json.dumps(_format_messages(messages, stringify_arguments=True))
                    ),
                    completion_tokens=estimate_tokens(streamed_text),
                    estimated=True,
                )
            yield UsageChunk(usage)
        except Exception as e:
            logger.exception(
                "Error in %s.stream_generate: %s", self.__class__.__name__, str(e)
            )
            raise


__all__ = ["HuggingFaceBackend"]
