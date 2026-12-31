"""Conversational AI application layer.

Canonical home of the BookMyTable AI Restaurant Discovery assistant:

- :mod:`app.conversational_ai.graph` / ``state`` / ``nodes`` / ``agents`` —
  the single primary LangGraph workflow and its state contracts;
- :mod:`app.conversational_ai.tools` — the eight controlled read-only tools;
- :mod:`app.conversational_ai.llm` — Gemini client (structured extraction,
  grounded reply, diagnostics);
- :mod:`app.conversational_ai.memory` — conversation persistence/ownership;
- :mod:`app.conversational_ai.prompts` — system instructions;
- :mod:`app.conversational_ai.streaming` — canonical SSE wire format;
- :mod:`app.conversational_ai.rate_limit` — per-user sliding-window limiter;
- :mod:`app.conversational_ai.runtime` — lazy singleton runtime wiring.

Legacy ``ai.*`` modules are thin import-compatible shims for these modules.
Routes are mounted through :mod:`app.api.v1.ai_chat` with shared dependencies
in :mod:`app.dependencies`.
"""
from __future__ import annotations

from app.conversational_ai.rate_limit import SlidingWindowRateLimiter
from app.conversational_ai.streaming import (
    STATUS_LABELS,
    encode_sse_events,
    iter_text_chunks,
    parse_sse_frame,
    sse_event,
    status_label,
)

__all__ = [
    "STATUS_LABELS",
    "SlidingWindowRateLimiter",
    "encode_sse_events",
    "iter_text_chunks",
    "parse_sse_frame",
    "sse_event",
    "status_label",
]
