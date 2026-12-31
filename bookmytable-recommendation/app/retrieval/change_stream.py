"""Change Stream worker: keeps `BMT_Vector.knowledge_chunks` in sync with the app DB.

Run as its own process:

    python -m app.retrieval.cli worker

Guarantees:
  - Watches ONLY the four whitelisted source collections via a `$match` on
    `ns.coll`: restaurantbranches, menucategories, menuitems, reviews.
    Bookings, users, payments, favorites, user_interactions and every other
    collection are never read or vectorized.
  - `full_document="updateLookup"`; the latest source document is ALWAYS
    re-fetched from MongoDB as the source of truth (so insert/update/replace
    are handled uniformly and retries are naturally idempotent).
  - The resume token is persisted ONLY after the vector work for that event
    succeeded. A crash between vector write and checkpoint write simply
    replays the event, which converges to the same state.
  - Before tailing a fresh stream (no valid checkpoint) an initial
    reconciliation sync runs. The fresh stream is opened first, so changes
    that arrive during the sync are buffered by MongoDB and applied after it.
  - Transient failures are retried with exponential backoff; an expired resume
    token triggers a fresh reconciliation sync; SIGINT/SIGTERM stop the worker
    gracefully; progress/heartbeat is written to `indexer_checkpoints`.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from app.core.config import ConfigurationError
from app.retrieval.constants import (
    COLLECTION_TO_KIND,
    WATCHED_COLLECTIONS,
)
from app.retrieval.indexer import IndexingPipeline

logger = logging.getLogger(__name__)

WATCHED_OPERATIONS = frozenset({"insert", "update", "replace", "delete"})
RESYNC_OPERATION_TYPES = frozenset({"drop", "rename", "invalidate"})
HISTORY_LOST_CODES = frozenset({260, 280, 286})
FATAL_ERROR_CODES = frozenset({13, 18})  # Unauthorized, AuthenticationFailed
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 5.0


class ChangeStreamWorkerError(RuntimeError):
    """Fatal worker error (worker exits non-zero; checkpoint stays intact)."""


class EventProcessingError(ChangeStreamWorkerError):
    """One event could not be applied after all retries."""


class _StopWorker(Exception):
    """Internal: shutdown requested while waiting to retry."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _safe_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"mongodb(\+srv)?://\S+", "[redacted-uri]", text)
    return text[:300]


def is_resume_token_invalid(exc: BaseException) -> bool:
    """True when the server rejected/expired a Change Stream resume token."""
    code = getattr(exc, "code", None)
    if code in HISTORY_LOST_CODES:
        return True
    message = str(exc).lower()
    if "change stream history lost" in message or "invalidate" in message and "resume" in message:
        return True
    if "resume token" in message and any(
        marker in message
        for marker in ("no longer", "invalid", "expired", "before", "not found", "resumable", "stale")
    ):
        return True
    return False


def is_fatal_error(exc: BaseException) -> bool:
    """Errors that should not be retried (bad credentials/permissions/config)."""
    if isinstance(exc, (ConfigurationError, PermissionError, ChangeStreamWorkerError)):
        return True
    if getattr(exc, "code", None) in FATAL_ERROR_CODES:
        return True
    return False


class _Heartbeat:
    def __init__(self, now_func: Callable[[], datetime], interval_seconds: float) -> None:
        self._now = now_func
        self._interval = max(0.0, float(interval_seconds))
        self._last = self._now()

    def due(self) -> bool:
        return (self._now() - self._last).total_seconds() >= self._interval

    def reset(self) -> None:
        self._last = self._now()


class ChangeStreamWorker:
    def __init__(
        self,
        *,
        source_repo,
        vector_store=None,
        embedder=None,
        pipeline: IndexingPipeline | None = None,
        checkpoint_store,
        settings=None,
        app_db=None,
        stop_event: threading.Event | None = None,
        max_retries: int | None = None,
        retry_base_seconds: float | None = None,
        max_await_ms: int | None = None,
        heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        watch_factory: Callable[[list[dict[str, Any]], dict[str, Any]], Any] | None = None,
        sleep_func: Callable[[float], None] | None = None,
        now_func: Callable[[], datetime] | None = None,
        install_signal_handlers: bool = False,
    ) -> None:
        self._logger = logging.getLogger(f"{__name__}.worker")
        self.source_repo = source_repo
        self._checkpoints = checkpoint_store
        self.checkpoints = checkpoint_store
        self.settings = settings
        self.app_db = app_db if app_db is not None else source_repo.database

        if pipeline is None:
            if vector_store is None or embedder is None:
                raise ValueError("either `pipeline` or both `vector_store` and `embedder` are required")
            pipeline = IndexingPipeline(
                source_repo,
                vector_store,
                embedder,
                checkpoint_store,
                batch_size=getattr(settings, "batch_size", 32),
                embedding_batch_size=getattr(settings, "embedding_batch_size", 32),
            )
        self.pipeline = pipeline

        self._max_retries = int(
            max_retries
            if max_retries is not None
            else getattr(settings, "change_stream_max_retries", 5)
        )
        self._retry_base = max(
            0.0,
            float(
                retry_base_seconds
                if retry_base_seconds is not None
                else getattr(settings, "change_stream_retry_base_seconds", 2.0)
            ),
        )
        self._max_await_ms = int(
            max_await_ms
            if max_await_ms is not None
            else getattr(settings, "change_stream_max_await_ms", 1000)
        )
        self._heartbeat_interval = heartbeat_interval_seconds
        self._watch_factory = watch_factory
        self._sleep_func = sleep_func
        self._now = now_func or utcnow
        self._stop_event = stop_event or threading.Event()
        self._install_signals = install_signal_handlers
        self._previous_handlers: dict[int, Any] = {}
        self._last_error: str | None = None
        self._stats: dict[str, Any] = {
            "events_processed": 0,
            "events_skipped": 0,
            "events_ignored": 0,
            "retries": 0,
            "resyncs": 0,
            "errors": 0,
            "started_at": None,
            "stopped_at": None,
            "last_event_at": None,
        }

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    @property
    def stats(self) -> dict[str, Any]:
        return dict(self._stats)

    def request_stop(self) -> None:
        self._stop_event.set()

    def run(self) -> dict[str, Any]:
        self._stats["started_at"] = self._now()
        self._install_signal_handlers()
        self._set_status(
            state="starting",
            pid=os.getpid(),
            process_started_at=self._stats["started_at"],
            last_error=None,
        )

        attempt = 0
        final_state = "stopped"
        try:
            while not self._stop_event.is_set():
                try:
                    outcome = self._run_stream_once()
                except _StopWorker:
                    break
                except KeyboardInterrupt:
                    logger.info("Change stream worker interrupted; shutting down gracefully")
                    break
                except Exception as exc:
                    self._last_error = _safe_error(exc)
                    if is_fatal_error(exc):
                        final_state = "error"
                        self._stats["errors"] += 1
                        self._logger.error("Fatal change stream worker error: %s", _safe_error(exc))
                        raise ChangeStreamWorkerError(
                            f"Fatal change stream worker error: {_safe_error(exc)}"
                        ) from exc

                    attempt += 1
                    self._stats["errors"] += 1
                    if attempt > self._max_retries:
                        final_state = "error"
                        message = (
                            f"Change stream worker stopped after {attempt} failed attempt(s): "
                            f"{_safe_error(exc)}"
                        )
                        self._logger.error(message)
                        self._set_status(
                            state="error",
                            last_error=_safe_error(exc),
                            consecutive_failures=attempt,
                        )
                        raise ChangeStreamWorkerError(message) from exc

                    delay = self._retry_base * (2 ** (attempt - 1))
                    self._logger.error(
                        "Change stream error (attempt %d/%d): %s; reconnecting in %.1fs",
                        attempt,
                        self._max_retries + 1,
                        _safe_error(exc),
                        delay,
                    )
                    self._set_status(
                        state="retrying",
                        last_error=_safe_error(exc),
                        consecutive_failures=attempt,
                    )
                    if not self._sleep(delay):
                        break
                    continue

                if outcome == "resync":
                    attempt = 0
                    continue
                attempt = 0
                if outcome == "stopped":
                    break
        finally:
            self._restore_signal_handlers()
            self._stats["stopped_at"] = self._now()
            try:
                self._set_status(
                    state=final_state,
                    stopped_at=self._stats["stopped_at"],
                    last_error=None if final_state == "stopped" else self._last_error,
                )
            except Exception:  # pragma: no cover - best effort on shutdown
                pass
        return dict(self._stats)

    # ------------------------------------------------------------------ #
    # Stream session
    # ------------------------------------------------------------------ #
    def _run_stream_once(self) -> str:
        token = self._checkpoints.get_resume_token()
        stream = None
        try:
            try:
                stream = self._open_stream(token)
            except Exception as exc:
                if token is not None and is_resume_token_invalid(exc):
                    self._logger.warning(
                        "Stored Change Stream resume token is no longer valid (%s); "
                        "clearing checkpoint and starting a fresh reconciliation sync",
                        _safe_error(exc),
                    )
                    self._checkpoints.clear_resume_token(reason="resume_token_invalid")
                    self._stats["resyncs"] += 1
                    # Open the fresh stream BEFORE reconciling so no change is missed.
                    stream = self._open_stream(None)
                    token = None
                else:
                    raise

            if token is None:
                self._run_initial_sync()
            self._set_status(
                state="running",
                resumed=token is not None,
                events_processed=self._stats["events_processed"],
                retries=self._stats["retries"],
                resyncs=self._stats["resyncs"],
                last_error=None,
            )

            heartbeat = _Heartbeat(self._now, self._heartbeat_interval)
            while not self._stop_event.is_set():
                try:
                    event = stream.try_next()
                except Exception as exc:
                    if is_resume_token_invalid(exc):
                        self._logger.warning(
                            "Change Stream resume token expired while reading (%s); "
                            "clearing checkpoint and resyncing",
                            _safe_error(exc),
                        )
                        self._checkpoints.clear_resume_token(reason="resume_token_invalid")
                        self._stats["resyncs"] += 1
                        return "resync"
                    raise

                if event is None:
                    if heartbeat.due():
                        self._heartbeat()
                        heartbeat.reset()
                    continue

                outcome = self._process_event(event)
                heartbeat.reset()
                if outcome == "resync":
                    return "resync"
            return "stopped"
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _open_stream(self, resume_token: Any | None):
        pipeline = [{"$match": {"ns.coll": {"$in": list(WATCHED_COLLECTIONS)}}}]
        kwargs: dict[str, Any] = {
            "full_document": "updateLookup",
            "max_await_time_ms": int(self._max_await_ms),
        }
        if resume_token is not None:
            kwargs["resume_after"] = resume_token
        if self._watch_factory is not None:
            return self._watch_factory(pipeline, kwargs)
        return self.app_db.watch(pipeline, **kwargs)

    # ------------------------------------------------------------------ #
    # Event handling
    # ------------------------------------------------------------------ #
    def _process_event(self, event: Mapping[str, Any]) -> str:
        namespace = event.get("ns") or {}
        collection = namespace.get("coll")
        operation = event.get("operationType")
        event_token = event.get("_id")

        if event_token is None:
            raise ChangeStreamWorkerError("Change Stream event is missing its `_id` resume token")

        # Defensive: the server-side $match already filters to WATCHED_COLLECTIONS.
        if collection not in WATCHED_COLLECTIONS or collection not in COLLECTION_TO_KIND:
            self._logger.debug(
                "Advancing past event for non-watched collection %r (operation=%s)", collection, operation
            )
            self._checkpoints.save_resume_token(
                event_token,
                event={"collection": collection, "operation_type": operation},
                skipped=True,
            )
            self._stats["events_skipped"] += 1
            self._stats["events_ignored"] += 1
            return "processed"

        if operation in RESYNC_OPERATION_TYPES:
            self._logger.warning(
                "Received %s event for %s; clearing checkpoint and scheduling a full reconciliation sync",
                operation,
                collection,
            )
            self._checkpoints.clear_resume_token(reason=f"collection_{operation}")
            self._stats["resyncs"] += 1
            return "resync"

        if operation not in WATCHED_OPERATIONS:
            self._logger.info(
                "Ignoring unsupported operation %r on %s (no vector work required)",
                operation,
                collection,
            )
            self._checkpoints.save_resume_token(
                event_token,
                event={"collection": collection, "operation_type": operation},
                skipped=True,
            )
            self._stats["events_skipped"] += 1
            return "processed"

        document_key = event.get("documentKey") or {}
        doc_id = document_key.get("_id")
        if doc_id is None:
            raise ChangeStreamWorkerError(
                f"Change Stream {operation} event on {collection} has no documentKey._id"
            )

        event_summary = {
            "collection": collection,
            "operation_type": operation,
            "document_id": str(doc_id),
        }

        # Retries + application. Raises EventProcessingError if all retries fail
        # (checkpoint is NOT advanced in that case).
        stats = self._apply_event_with_retries(collection, operation, doc_id)

        # Vector work succeeded -> persist the resume token for this event.
        self._checkpoints.save_resume_token(event_token, event=event_summary)
        self._stats["events_processed"] += 1
        self._stats["last_event_at"] = self._now()
        summary_fields = {
            "embedded": stats.get("embedded_chunks", 0),
            "updated": stats.get("metadata_updated_chunks", 0),
            "deleted": stats.get("deleted_chunks", 0),
            "unchanged": stats.get("unchanged_chunks", 0),
        }
        self._logger.info(
            "Applied change %s %s %s -> embedded=%d metadata_updated=%d deleted=%d unchanged=%d",
            collection,
            operation,
            doc_id,
            summary_fields["embedded"],
            summary_fields["updated"],
            summary_fields["deleted"],
            summary_fields["unchanged"],
        )
        self._set_status(
            state="running",
            events_processed=self._stats["events_processed"],
            retries=self._stats["retries"],
            resyncs=self._stats["resyncs"],
            last_event={**event_summary, **summary_fields},
            last_event_at=self._stats["last_event_at"],
            last_error=None,
        )
        return "processed"

    def _apply_event_with_retries(self, collection: str, operation: str, doc_id: Any) -> dict[str, Any]:
        attempts = 0
        while True:
            try:
                return self.pipeline.apply_change(collection, operation, doc_id)
            except Exception as exc:
                attempts += 1
                self._stats["errors"] += 1
                self._last_error = _safe_error(exc)
                if attempts > self._max_retries:
                    raise EventProcessingError(
                        f"Failed to apply change {collection}/{operation}/{doc_id} after {attempts} attempt(s): "
                        f"{_safe_error(exc)}"
                    ) from exc
                delay = self._retry_base * (2 ** (attempts - 1))
                self._stats["retries"] += 1
                self._logger.warning(
                    "Applying change %s/%s/%s failed (attempt %d/%d): %s; retrying in %.1fs",
                    collection,
                    operation,
                    doc_id,
                    attempts,
                    self._max_retries + 1,
                    _safe_error(exc),
                    delay,
                )
                self._set_status(
                    state="retrying_event",
                    retries=self._stats["retries"],
                    events_processed=self._stats["events_processed"],
                    last_error=_safe_error(exc),
                )
                if not self._sleep(delay):
                    raise _StopWorker()

    def _run_initial_sync(self) -> None:
        self._set_status(
            state="syncing",
            events_processed=self._stats["events_processed"],
            retries=self._stats["retries"],
            resyncs=self._stats["resyncs"],
        )
        self._logger.info("No Change Stream resume token; running initial reconciliation sync")
        summary = self.pipeline.run_worker_initial_sync()
        self._logger.info(
            "Initial reconciliation sync complete: expected=%s embedded=%s metadata_updated=%s "
            "unchanged=%s deleted=%s vector_count=%s",
            summary.get("expected_chunks"),
            summary.get("embedded_chunks"),
            summary.get("metadata_updated_chunks"),
            summary.get("unchanged_chunks"),
            summary.get("deleted_chunks"),
            summary.get("vector_count_after"),
        )

    # ------------------------------------------------------------------ #
    # Status / logging / shutdown helpers
    # ------------------------------------------------------------------ #
    def _heartbeat(self) -> None:
        self._set_status(
            state="running",
            events_processed=self._stats["events_processed"],
            retries=self._stats["retries"],
            resyncs=self._stats["resyncs"],
            last_event_at=self._stats.get("last_event_at"),
        )

    def _set_status(self, **fields: Any) -> None:
        fields.setdefault("events_processed", self._stats["events_processed"])
        fields.setdefault("retries", self._stats["retries"])
        fields.setdefault("resyncs", self._stats["resyncs"])
        try:
            self._checkpoints.set_worker_status(now=self._now(), **fields)
        except Exception as exc:
            self._logger.warning("Could not update worker status: %s", _safe_error(exc))

    def _sleep(self, seconds: float) -> bool:
        """Sleep up to `seconds`; returns False if shutdown was requested."""
        if self._stop_event.is_set():
            return False
        if self._sleep_func is not None:
            if seconds > 0:
                self._sleep_func(seconds)
            return not self._stop_event.is_set()
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self._stop_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            self._stop_event.wait(min(remaining, 0.2))

    def _install_signal_handlers(self) -> None:
        if not self._install_signals:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        for signal_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, signal_name, None)
            if sig is None:
                continue
            try:
                self._previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, self._handle_signal)
            except (ValueError, OSError):  # pragma: no cover - platform specific
                pass

    def _restore_signal_handlers(self) -> None:
        for sig, previous in list(self._previous_handlers.items()):
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError):  # pragma: no cover
                pass
        self._previous_handlers.clear()

    def _handle_signal(self, signum, _frame) -> None:
        self._logger.info("Received signal %s; stopping after the current step", signum)
        self._stop_event.set()
