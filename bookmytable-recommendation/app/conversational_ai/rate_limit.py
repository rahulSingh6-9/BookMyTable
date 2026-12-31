"""Canonical in-process sliding-window rate limiting for the AI discovery service.

The Node backend already applies a per-IP limiter to browser traffic, but the
FastAPI service is also reachable directly inside the private network and the
Node limiter fails open when Redis is unavailable. This limiter is the
service-side backstop: it is keyed by the verified user identity (chat routes)
and never depends on Redis or MongoDB.

The implementation is thread-safe so it can be shared by the sync chat
endpoint and the SSE streaming endpoint (whose generator runs in a worker
thread).
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable, Iterable

from app.core.exceptions import RateLimitExceededError


class SlidingWindowRateLimiter:
    """Per-key sliding-window limiter using a monotonic clock."""

    def __init__(
        self,
        limit: int,
        window_seconds: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 4096,
    ) -> None:
        if int(limit) < 1:
            raise ValueError("limit must be >= 1")
        if float(window_seconds) <= 0:
            raise ValueError("window_seconds must be > 0")
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._max_keys = max(16, int(max_keys))
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    # ------------------------------------------------------------------ #
    # Core operations
    # ------------------------------------------------------------------ #
    def check(self, key: str) -> tuple[bool, int]:
        """Record a hit for ``key`` if allowed.

        Returns ``(allowed, retry_after_seconds)``. When the request is
        rejected it is *not* counted, so a client repeatedly polling while
        blocked cannot extend its own penalty beyond the natural window.
        """
        now = float(self._clock())
        cutoff = now - self.window_seconds
        bucket_key = str(key)[:200]
        with self._lock:
            self._prune_locked(cutoff)
            bucket = self._hits.get(bucket_key)
            if bucket is None:
                bucket = deque()
                self._hits[bucket_key] = bucket
                if len(self._hits) > self._max_keys:
                    self._evict_locked()
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                oldest = bucket[0] if bucket else now
                retry_after = max(1, int(math.ceil((oldest + self.window_seconds) - now)))
                return False, retry_after
            bucket.append(now)
            return True, 0

    def enforce(self, key: str) -> None:
        """Raise :class:`RateLimitExceededError` when the key is over quota."""
        allowed, retry_after = self.check(key)
        if not allowed:
            raise RateLimitExceededError(retry_after_seconds=retry_after)

    def remaining(self, key: str) -> int:
        now = float(self._clock())
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._hits.get(str(key)[:200])
            if not bucket:
                return self.limit
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            return max(0, self.limit - len(bucket))

    def reset(self, keys: str | Iterable[str] | None = None) -> None:
        with self._lock:
            if keys is None:
                self._hits.clear()
            elif isinstance(keys, str):
                self._hits.pop(keys[:200], None)
            else:
                for key in keys:
                    self._hits.pop(str(key)[:200], None)

    @property
    def active_keys(self) -> int:
        with self._lock:
            return len(self._hits)

    # ------------------------------------------------------------------ #
    # Internal maintenance (caller holds the lock)
    # ------------------------------------------------------------------ #
    def _prune_locked(self, cutoff: float) -> None:
        if len(self._hits) < self._max_keys // 2:
            return
        stale = [key for key, bucket in self._hits.items() if not bucket or bucket[-1] <= cutoff]
        for key in stale:
            self._hits.pop(key, None)

    def _evict_locked(self) -> None:
        # Oldest inserted key first; dicts preserve insertion order.
        while len(self._hits) > self._max_keys:
            key = next(iter(self._hits))
            self._hits.pop(key, None)


__all__ = ["SlidingWindowRateLimiter"]
