"""Focused tests for the central Gemini retry policy (no provider calls)."""
from __future__ import annotations

import asyncio

import pytest

from ai.gemini_client import GeminiClient
from ai.schemas import LLMExtraction
from ai_test_support import test_settings
import app.conversational_ai.llm.gemini_client as gemini_client


class _Raw:
    usage_metadata = {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}


def _success_extraction():
    return {
        "raw": _Raw(),
        "parsed": LLMExtraction(intent="general_conversation"),
        "parsing_error": None,
    }


def _sync_factory(outcomes):
    calls = []

    class Chain:
        def __init__(self, schema):
            self.schema = schema
            self.invoke_calls = 0

        def invoke(self, messages):
            self.invoke_calls += 1
            calls.append(self.schema)
            outcome = outcomes[min(self.invoke_calls - 1, len(outcomes) - 1)]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    class Model:
        def with_structured_output(self, schema, include_raw=False):
            assert include_raw is True
            assert schema is LLMExtraction
            return Chain(schema)

    return (lambda *args, **kwargs: Model()), calls


def _async_factory(outcomes):
    calls = []

    class Chain:
        def __init__(self, schema):
            self.schema = schema
            self.ainvoke_calls = 0

        async def ainvoke(self, messages):
            self.ainvoke_calls += 1
            calls.append(self.schema)
            outcome = outcomes[min(self.ainvoke_calls - 1, len(outcomes) - 1)]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    class Model:
        def with_structured_output(self, schema, include_raw=False):
            assert include_raw is True
            assert schema is LLMExtraction
            return Chain(schema)

    return (lambda *args, **kwargs: Model()), calls


@pytest.mark.parametrize("attempt,ceiling", [(0, 0.4), (1, 0.8), (2, 1.5), (5, 1.5)])
def test_retry_delay_is_equal_jitter_within_bounded_window(monkeypatch, attempt, ceiling):
    observed = []

    def middle_uniform(low, high):
        observed.append((low, high))
        return (low + high) / 2

    monkeypatch.setattr(gemini_client.random, "uniform", middle_uniform)
    delay = gemini_client._retry_delay_seconds(attempt)
    floor = ceiling / 2
    assert observed == [(0.0, pytest.approx(floor))]
    assert delay == pytest.approx((floor + ceiling) / 2)

    monkeypatch.setattr(gemini_client.random, "uniform", lambda low, high: low)
    assert gemini_client._retry_delay_seconds(attempt) == pytest.approx(floor)

    monkeypatch.setattr(gemini_client.random, "uniform", lambda low, high: high)
    assert gemini_client._retry_delay_seconds(attempt) == pytest.approx(ceiling)


def test_sync_retry_sleep_uses_jittered_delay_helper(monkeypatch):
    factory, calls = _sync_factory(
        [RuntimeError("503 UNAVAILABLE high demand"), _success_extraction()]
    )
    monkeypatch.setattr(gemini_client, "_retry_delay_seconds", lambda attempt: 0.123)
    sleeps = []
    monkeypatch.setattr(gemini_client.time, "sleep", sleeps.append)

    client = GeminiClient(test_settings(gemini_max_retries=1), model_factory=factory)
    result = client.extract("Hello", context={}, today="2026-12-26")

    assert result.extraction.intent == "general_conversation"
    assert len(calls) == 2
    assert sleeps == [0.123]


def test_async_retry_sleep_uses_jittered_delay_helper(monkeypatch):
    factory, calls = _async_factory(
        [RuntimeError("503 UNAVAILABLE high demand"), _success_extraction()]
    )
    monkeypatch.setattr(gemini_client, "_retry_delay_seconds", lambda attempt: 0.321)
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(gemini_client.asyncio, "sleep", fake_sleep)

    client = GeminiClient(test_settings(gemini_max_retries=1), model_factory=factory)
    result = asyncio.run(client.aextract("Hello", context={}, today="2026-12-26"))

    assert result.extraction.intent == "general_conversation"
    assert len(calls) == 2
    assert sleeps == [0.321]


def test_default_model_factory_keeps_single_central_retry_layer(monkeypatch):
    import langchain_google_genai

    captured = {}

    class FakeChatGoogleGenerativeAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(langchain_google_genai, "ChatGoogleGenerativeAI", FakeChatGoogleGenerativeAI)

    GeminiClient._default_model_factory(
        "gemini-3.5-flash", "test-only-key", 30.0, 1400, None
    )

    assert captured["model"] == "gemini-3.5-flash"
    assert captured["max_retries"] == 0
    assert captured["timeout"] == 30.0
    assert captured["max_output_tokens"] == 1400
    assert "thinking_budget" not in captured
