"""Backward-compatible shim.

The canonical limiter lives in :mod:`app.conversational_ai.rate_limit`.
"""
from __future__ import annotations

from app.conversational_ai.rate_limit import SlidingWindowRateLimiter

__all__ = ["SlidingWindowRateLimiter"]
