"""Shared backend retry/timeout helper.

These tests keep the retry policy explicit: transient failures are retried,
bad requests and cancellation are not, and ``request_timeout`` bounds each
individual request attempt without swallowing Ctrl+I.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from oli_bot.backends.base import call_with_retries
from oli_bot.config import configs


@pytest.mark.asyncio
async def test_transient_failure_is_retried(monkeypatch):
    monkeypatch.setattr(configs, "max_retries", 2)
    monkeypatch.setattr(configs, "retry_delay", 0.0)
    attempts = 0

    async def flaky():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("connection reset")
        return "ok"

    assert await call_with_retries(flaky) == "ok"
    assert attempts == 2


@pytest.mark.asyncio
async def test_bad_request_is_not_retried(monkeypatch):
    monkeypatch.setattr(configs, "max_retries", 3)
    attempts = 0

    async def bad_request():
        nonlocal attempts
        attempts += 1
        raise httpx.HTTPStatusError(
            "400 Bad Request",
            request=httpx.Request("POST", "https://example.test"),
            response=httpx.Response(400),
        )

    with pytest.raises(httpx.HTTPStatusError):
        await call_with_retries(bad_request)
    assert attempts == 1


@pytest.mark.asyncio
async def test_cancellation_is_never_swallowed(monkeypatch):
    monkeypatch.setattr(configs, "max_retries", 3)

    async def cancelled():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await call_with_retries(cancelled)


@pytest.mark.asyncio
async def test_request_timeout_bounds_each_attempt(monkeypatch):
    monkeypatch.setattr(configs, "max_retries", 1)
    monkeypatch.setattr(configs, "retry_delay", 0.0)
    attempts = 0

    async def slow():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.sleep(1)
        return "ok"

    assert await call_with_retries(slow, timeout=0.01) == "ok"
    assert attempts == 2
