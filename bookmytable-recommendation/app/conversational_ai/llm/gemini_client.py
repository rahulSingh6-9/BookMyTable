"""Gemini integration via ``langchain_google_genai.ChatGoogleGenerativeAI``.

Handles structured intent/preference extraction and grounded reply
generation. Includes explicit timeout/retry handling, safe error
classification and token-usage accounting. API keys are never logged.

Both synchronous (``extract`` / ``generate_reply``) and asynchronous
(``aextract`` / ``agenerate_reply``) entry points are provided. The async path
uses ``Runnable.ainvoke`` with an explicit wall-clock timeout
(``asyncio.wait_for``) and non-blocking retry backoff so the FastAPI event loop
is never blocked by provider calls.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from pydantic import ValidationError

from app.core.config import AISettings
from app.core.exceptions import (
    GeminiUnavailableError,
    classify_gemini_exception,
    gemini_error_for_reason,
    is_retryable_reason,
)
from app.conversational_ai.prompts.instructions import EXTRACTION_SYSTEM_PROMPT, REPLY_SYSTEM_PROMPT
from app.conversational_ai.schemas import LLMExtraction, LLMReply

logger = logging.getLogger(__name__)


@dataclass
class ExtractionResult:
    extraction: LLMExtraction
    usage: dict[str, int] = field(default_factory=dict)
    latency_ms: float = 0.0


@dataclass
class ReplyResult:
    reply: LLMReply
    usage: dict[str, int] = field(default_factory=dict)
    latency_ms: float = 0.0


class LLMClient(Protocol):
    model_name: str

    def extract(self, message: str, *, context: dict[str, Any], today: str) -> ExtractionResult: ...

    def generate_reply(self, context: dict[str, Any]) -> ReplyResult: ...

    async def aextract(self, message: str, *, context: dict[str, Any], today: str) -> ExtractionResult: ...

    async def agenerate_reply(self, context: dict[str, Any]) -> ReplyResult: ...


GEMINI_API_HOST = "generativelanguage.googleapis.com"
GEMINI_API_PORT = 443
_RETRY_BASE_DELAY_SECONDS = 0.4
_RETRY_MAX_DELAY_SECONDS = 1.5


def _retry_delay_seconds(attempt: int) -> float:
    """Bounded exponential backoff with equal jitter.

    ``attempt`` is zero-based. The whole jittered delay remains within
    ``[ceiling / 2, ceiling]`` where ``ceiling`` is capped at 1.5 seconds, so a
    burst of retries cannot synchronize and retries remain strictly bounded.
    """
    ceiling = min(
        _RETRY_MAX_DELAY_SECONDS,
        _RETRY_BASE_DELAY_SECONDS * (2 ** max(0, int(attempt))),
    )
    floor = ceiling / 2.0
    return floor + random.uniform(0.0, ceiling - floor)


def _probe_reachability(host: str = GEMINI_API_HOST, port: int = GEMINI_API_PORT, timeout: float = 3.0) -> dict[str, Any]:
    """TCP reachability probe to the Gemini API host (no request, no secrets).

    Only the socket outcome and exception *type* are returned; exception text
    can contain proxy URLs or credentials and is never exposed.
    """
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
        return {
            "ok": True,
            "host": host,
            "port": port,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "error_type": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "host": host,
            "port": port,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "error_type": type(exc).__name__,
        }


def _sum_usage(target: dict[str, int], usage: dict[str, int]) -> None:
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        target[key] = int(target.get(key, 0)) + int(usage.get(key, 0) or 0)


def merge_usage(*usages: dict[str, int] | None) -> dict[str, int]:
    total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for usage in usages:
        if usage:
            _sum_usage(total, usage)
    return total


class _OutputParseError(Exception):
    pass


class GeminiClient:
    model_name: str

    def __init__(
        self,
        settings: AISettings,
        *,
        model_factory: Callable[..., Any] | None = None,
        reachability_probe: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.model_name = settings.gemini_model
        self._model_factory = model_factory
        self._reachability_probe = reachability_probe
        self._chains: dict[str, Any] = {}

    # ------------------------------------------------------------------ #
    # Chain construction (lazy: constructing the client never calls Gemini)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _default_model_factory(model_name: str, api_key: str, timeout: float, max_output_tokens: int, thinking_budget: int | None):
        from langchain_google_genai import ChatGoogleGenerativeAI

        kwargs: dict[str, Any] = {
            "model": model_name,
            "google_api_key": api_key,
            "max_retries": 0,  # retries are handled centrally for classification/logging
            "timeout": timeout,
            "max_output_tokens": max_output_tokens,
        }
        if thinking_budget is not None:
            kwargs["thinking_budget"] = thinking_budget
        return ChatGoogleGenerativeAI(**kwargs)

    def _build_chain(self, kind: str):
        if kind in self._chains:
            return self._chains[kind]
        if not self.settings.gemini_api_key:
            raise gemini_error_for_reason("missing_api_key", internal_detail="GEMINI_API_KEY / GOOGLE_API_KEY is not configured")
        factory = self._model_factory or self._default_model_factory
        try:
            llm = factory(
                self.model_name,
                self.settings.gemini_api_key,
                self.settings.gemini_timeout_seconds,
                self.settings.gemini_max_output_tokens,
                self.settings.gemini_thinking_budget,
            )
            schema = LLMExtraction if kind == "extract" else LLMReply
            chain = llm.with_structured_output(schema, include_raw=True)
        except GeminiUnavailableError:
            raise
        except Exception as exc:
            reason, _ = classify_gemini_exception(exc)
            raise gemini_error_for_reason(reason, internal_detail=f"chain init failed: {type(exc).__name__}") from exc
        self._chains[kind] = chain
        return chain

    # ------------------------------------------------------------------ #
    # Invocation with timeout/retry + token usage
    # ------------------------------------------------------------------ #
    def _parse_structured_result(self, result: Any, schema: type, started: float):
        """Validate a structured-output chain result and extract usage/latency."""
        if isinstance(result, dict):
            raw = result.get("raw")
            parsed = result.get("parsed")
            parsing_error = result.get("parsing_error")
        else:
            raw = None
            parsed = result
            parsing_error = None
        if parsing_error is not None or parsed is None:
            raise _OutputParseError(f"parsing_error={type(parsing_error).__name__ if parsing_error else 'empty'}")
        if isinstance(parsed, schema):
            validated = parsed
        elif isinstance(parsed, dict):
            validated = schema.model_validate(parsed)
        else:
            validated = schema.model_validate(parsed)
        usage = self._usage_from_raw(raw)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return validated, usage, latency_ms

    @staticmethod
    def _structured_messages(system_prompt: str, payload: dict[str, Any]):
        from langchain_core.messages import HumanMessage, SystemMessage

        return [
            SystemMessage(content=system_prompt),
            HumanMessage(content=json.dumps(payload, ensure_ascii=False, default=str)),
        ]

    def _invoke_structured(self, kind: str, system_prompt: str, payload: dict[str, Any], stage: str):
        chain = self._build_chain(kind)
        schema = LLMExtraction if kind == "extract" else LLMReply
        messages = self._structured_messages(system_prompt, payload)
        attempts = max(1, int(self.settings.gemini_max_retries) + 1)
        last_error: GeminiUnavailableError | None = None

        for attempt in range(attempts):
            started = time.perf_counter()
            try:
                result = chain.invoke(messages)
                return self._parse_structured_result(result, schema, started)
            except _OutputParseError:
                reason, retryable = "invalid_model_output", True
                last_error = gemini_error_for_reason(reason, internal_detail=f"stage={stage} invalid structured output")
            except ValidationError as exc:
                reason, retryable = "invalid_model_output", True
                last_error = gemini_error_for_reason(reason, internal_detail=f"stage={stage} schema validation failed ({exc.error_count()} errors)")
            except GeminiUnavailableError:
                raise
            except Exception as exc:
                reason, retryable = classify_gemini_exception(exc)
                logger.warning("gemini_call_failed stage=%s attempt=%s reason=%s error_type=%s", stage, attempt + 1, reason, type(exc).__name__)
                last_error = gemini_error_for_reason(reason, internal_detail=f"stage={stage} reason={reason} type={type(exc).__name__}")

            if retryable and attempt < attempts - 1:
                time.sleep(_retry_delay_seconds(attempt))
                continue
            assert last_error is not None
            raise last_error
        assert last_error is not None
        raise last_error

    async def _ainvoke_structured(self, kind: str, system_prompt: str, payload: dict[str, Any], stage: str):
        """Async invocation with hard wall-clock timeout, bounded retries and safe errors."""
        chain = self._build_chain(kind)
        schema = LLMExtraction if kind == "extract" else LLMReply
        messages = self._structured_messages(system_prompt, payload)
        attempts = max(1, int(self.settings.gemini_max_retries) + 1)
        timeout_seconds = max(0.1, float(self.settings.gemini_timeout_seconds))
        last_error: GeminiUnavailableError | None = None

        for attempt in range(attempts):
            started = time.perf_counter()
            try:
                ainvoke = getattr(chain, "ainvoke", None)
                if callable(ainvoke):
                    pending = ainvoke(messages)
                else:  # chain only exposes a sync invoke; keep the event loop free
                    pending = asyncio.to_thread(chain.invoke, messages)
                result = await asyncio.wait_for(pending, timeout=timeout_seconds)
                return self._parse_structured_result(result, schema, started)
            except _OutputParseError:
                reason, retryable = "invalid_model_output", True
                last_error = gemini_error_for_reason(reason, internal_detail=f"stage={stage} invalid structured output")
            except ValidationError as exc:
                reason, retryable = "invalid_model_output", True
                last_error = gemini_error_for_reason(reason, internal_detail=f"stage={stage} schema validation failed ({exc.error_count()} errors)")
            except GeminiUnavailableError:
                raise
            except Exception as exc:
                reason, retryable = classify_gemini_exception(exc)
                logger.warning("gemini_call_failed stage=%s attempt=%s reason=%s error_type=%s", stage, attempt + 1, reason, type(exc).__name__)
                last_error = gemini_error_for_reason(reason, internal_detail=f"stage={stage} reason={reason} type={type(exc).__name__}")

            if retryable and attempt < attempts - 1:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            assert last_error is not None
            raise last_error
        assert last_error is not None
        raise last_error

    @staticmethod
    def _usage_from_raw(raw: Any) -> dict[str, int]:
        usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        metadata = getattr(raw, "usage_metadata", None)
        if isinstance(metadata, dict):
            usage["prompt_tokens"] = int(metadata.get("input_tokens") or 0)
            usage["completion_tokens"] = int(metadata.get("output_tokens") or 0)
            usage["total_tokens"] = int(metadata.get("total_tokens") or (usage["prompt_tokens"] + usage["completion_tokens"]))
        return usage

    # ------------------------------------------------------------------ #
    # Public methods
    # ------------------------------------------------------------------ #
    @staticmethod
    def _extract_request(message: str, context: dict[str, Any], today: str) -> tuple[str, dict[str, Any]]:
        payload = {
            "today": today,
            "message": message,
            "known_cities": context.get("known_cities") or [],
            "previous_preferences": context.get("previous_preferences") or {},
            "previous_recommendations": context.get("previous_recommendations") or [],
            "recent_messages": context.get("recent_messages") or [],
            "client_context": context.get("client_context") or {},
            "last_intent": context.get("last_intent"),
        }
        return EXTRACTION_SYSTEM_PROMPT.format(today=today), payload

    def extract(self, message: str, *, context: dict[str, Any], today: str) -> ExtractionResult:
        system_prompt, payload = self._extract_request(message, context, today)
        validated, usage, latency_ms = self._invoke_structured("extract", system_prompt, payload, "extract")
        assert isinstance(validated, LLMExtraction)
        return ExtractionResult(extraction=validated, usage=usage, latency_ms=latency_ms)

    async def aextract(self, message: str, *, context: dict[str, Any], today: str) -> ExtractionResult:
        system_prompt, payload = self._extract_request(message, context, today)
        validated, usage, latency_ms = await self._ainvoke_structured("extract", system_prompt, payload, "extract")
        assert isinstance(validated, LLMExtraction)
        return ExtractionResult(extraction=validated, usage=usage, latency_ms=latency_ms)

    def generate_reply(self, context: dict[str, Any]) -> ReplyResult:
        validated, usage, latency_ms = self._invoke_structured("reply", REPLY_SYSTEM_PROMPT, context, "reply")
        assert isinstance(validated, LLMReply)
        return ReplyResult(reply=validated, usage=usage, latency_ms=latency_ms)

    async def agenerate_reply(self, context: dict[str, Any]) -> ReplyResult:
        validated, usage, latency_ms = await self._ainvoke_structured("reply", REPLY_SYSTEM_PROMPT, context, "reply")
        assert isinstance(validated, LLMReply)
        return ReplyResult(reply=validated, usage=usage, latency_ms=latency_ms)

    # ------------------------------------------------------------------ #
    # Health / connectivity probe (no secrets returned)
    # ------------------------------------------------------------------ #
    def status(self) -> dict[str, Any]:
        return {
            "configured": bool(self.settings.gemini_api_key),
            "key_source": self.settings.gemini_key_source,
            "model": self.model_name,
            "timeout_seconds": self.settings.gemini_timeout_seconds,
            "max_retries": self.settings.gemini_max_retries,
        }

    @staticmethod
    def _content_text(content: Any) -> str:
        """Normalise text from Gemini responses across SDK content shapes.

        Newer google-genai versions return a list of content blocks such as
        ``[{"type": "text", "text": "pong", "extras": {...}}]`` instead of a
        plain string.
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(getattr(block, "text", None), str):
                    parts.append(block.text)
            return " ".join(parts)
        return str(content)

    def diagnostics(self) -> dict[str, Any]:
        """Non-secret layered diagnostics: configuration, credentials, reachability, LangChain."""
        try:
            from importlib import metadata

            version = metadata.version("langchain-google-genai")
            langchain_ok = True
        except Exception:
            version = None
            langchain_ok = False

        probe = self._reachability_probe or _probe_reachability
        try:
            raw_reachability = probe()
        except Exception as exc:
            raw_reachability = {"ok": False, "error_type": type(exc).__name__, "host": GEMINI_API_HOST, "port": GEMINI_API_PORT}
        reachability = {
            "ok": bool(raw_reachability.get("ok")) if isinstance(raw_reachability, dict) else False,
            "host": raw_reachability.get("host", GEMINI_API_HOST) if isinstance(raw_reachability, dict) else GEMINI_API_HOST,
            "port": raw_reachability.get("port", GEMINI_API_PORT) if isinstance(raw_reachability, dict) else GEMINI_API_PORT,
            "latency_ms": raw_reachability.get("latency_ms") if isinstance(raw_reachability, dict) else None,
            "error_type": raw_reachability.get("error_type") if isinstance(raw_reachability, dict) else None,
        }
        return {
            "configuration": {
                "model": self.model_name,
                "timeout_seconds": self.settings.gemini_timeout_seconds,
                "max_retries": self.settings.gemini_max_retries,
                "max_output_tokens": self.settings.gemini_max_output_tokens,
                "thinking_budget": self.settings.gemini_thinking_budget,
            },
            "credentials": {
                "present": bool(self.settings.gemini_api_key),
                "source": self.settings.gemini_key_source,
            },
            "reachability": reachability,
            "langchain": {
                "installed": langchain_ok,
                "langchain_google_genai_version": version,
            },
        }

    def ping(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Minimal real connectivity check with explicit failure classification."""
        if not self.settings.gemini_api_key:
            return {"ok": False, "reason": "missing_api_key", "model": self.model_name}
        started = time.perf_counter()
        try:
            from langchain_core.messages import HumanMessage
            from langchain_google_genai import ChatGoogleGenerativeAI
        except Exception as exc:
            return {
                "ok": False,
                "reason": "langchain_unavailable",
                "model": self.model_name,
                "stage": "langchain_import",
                "error_type": type(exc).__name__,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            }
        try:
            kwargs: dict[str, Any] = {
                "model": self.model_name,
                "google_api_key": self.settings.gemini_api_key,
                "max_retries": 0,
                "timeout": timeout_seconds or min(self.settings.gemini_timeout_seconds, 20.0),
                # Gemini 3 Flash spends reasoning tokens by default; a tiny cap
                # can consume the whole budget before any visible text is emitted,
                # which made a healthy connection look like a failed probe.
                "max_output_tokens": 64,
            }
            if self.settings.gemini_thinking_budget is not None:
                kwargs["thinking_budget"] = self.settings.gemini_thinking_budget
            elif self.model_name.lower().startswith("gemini-3") and "flash-lite" not in self.model_name.lower():
                kwargs["thinking_budget"] = 0
            llm = ChatGoogleGenerativeAI(**kwargs)
            response = llm.invoke([HumanMessage(content="Reply with: pong")])
            text = self._content_text(response.content).lower()
            ok = "pong" in text
            return {
                "ok": ok,
                "reason": "ok" if ok else "unexpected_response",
                "model": self.model_name,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "usage": self._usage_from_raw(response),
                "stage": "invoke",
                "error_type": None,
            }
        except Exception as exc:
            reason, _ = classify_gemini_exception(exc)
            logger.warning("gemini_ping_failed reason=%s error_type=%s", reason, type(exc).__name__)
            return {
                "ok": False,
                "reason": reason,
                "model": self.model_name,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "stage": "invoke",
                "error_type": type(exc).__name__,
            }


__all__ = [
    "GeminiClient",
    "LLMClient",
    "ExtractionResult",
    "ReplyResult",
    "merge_usage",
    "_retry_delay_seconds",
]
