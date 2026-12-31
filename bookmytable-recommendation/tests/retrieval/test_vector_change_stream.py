"""Unit tests for the Change Stream worker (no real MongoDB required)."""
from __future__ import annotations

import copy
import os
import threading

import pytest
from pymongo.errors import AutoReconnect, OperationFailure

from vector.change_stream import (
    ChangeStreamWorker,
    ChangeStreamWorkerError,
    EventProcessingError,
    is_fatal_error,
    is_resume_token_invalid,
)
from vector.checkpoint import CheckpointStore
from vector.constants import (
    FORBIDDEN_SOURCE_COLLECTIONS,
    SOURCE_COLLECTION_MENU_CATEGORIES,
    SOURCE_COLLECTION_MENU_ITEMS,
    SOURCE_COLLECTION_REVIEWS,
    WATCHED_COLLECTIONS,
)
from vector.indexer import IndexingPipeline
from vector_fakes import (
    FakeEmbedder,
    FakePipeline,
    FakeStream,
    FakeVectorStore,
    RecordingDatabase,
    RecordingCollection,
    change_event,
    make_repo,
    sample_source_data,
)

FORBIDDEN = set(FORBIDDEN_SOURCE_COLLECTIONS) | {
    "bookings",
    "favorites",
    "payments",
    "users",
    "user_interactions",
}


def make_checkpoints(seed_token: str | None = None, events_processed: int = 0) -> tuple[CheckpointStore, RecordingCollection]:
    db = RecordingDatabase()
    checkpoints = CheckpointStore(db)
    if seed_token is not None:
        checkpoints.collection.docs["change_stream"] = {
            "_id": "change_stream",
            "kind": "change_stream_checkpoint",
            "resume_token": {"_data": seed_token},
            "events_processed": events_processed,
        }
    return checkpoints, checkpoints.collection


class WorkerHarness:
    def __init__(
        self,
        streams,
        *,
        pipeline=None,
        checkpoints=None,
        max_retries=3,
        retry_base=0.5,
        sleep_func=None,
        stop_event=None,
        heartbeat_interval_seconds=5.0,
        call_log=None,
    ):
        self.checkpoints = checkpoints or CheckpointStore(RecordingDatabase())
        self.pipeline = pipeline or FakePipeline()
        self.streams = list(streams)
        self.watch_calls: list[dict] = []
        self.call_log = call_log if call_log is not None else []
        self.repo = make_repo()

        def watch_factory(pipeline_arg, kwargs):
            resumed = "resume_after" in kwargs
            has_token = bool(kwargs.get("resume_after"))
            self.watch_calls.append(
                {"pipeline": copy.deepcopy(pipeline_arg), "kwargs": copy.deepcopy(kwargs)}
            )
            self.call_log.append("watch:resume" if has_token else "watch:fresh")
            if not self.streams:
                raise AssertionError("worker opened more streams than expected")
            item = self.streams.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        self.worker = ChangeStreamWorker(
            source_repo=self.repo,
            pipeline=self.pipeline,
            checkpoint_store=self.checkpoints,
            max_retries=max_retries,
            retry_base_seconds=retry_base,
            max_await_ms=50,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            stop_event=stop_event,
            watch_factory=watch_factory,
            sleep_func=sleep_func,
        )


def stop_hook(stop_event: threading.Event):
    def hook(_stream):
        stop_event.set()
        return None

    return hook


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def test_resume_token_invalid_and_fatal_classification():
    assert is_resume_token_invalid(OperationFailure("ChangeStreamHistoryLost", code=286)) is True
    assert is_resume_token_invalid(OperationFailure("Resume token was not found", code=260)) is True
    assert is_resume_token_invalid(OperationFailure("The resume token is no longer valid")) is True
    assert is_resume_token_invalid(OperationFailure("collection dropped", code=27)) is False
    assert is_resume_token_invalid(RuntimeError("boom")) is False

    assert is_fatal_error(OperationFailure("not authorized", code=13)) is True
    assert is_fatal_error(OperationFailure("Authentication failed", code=18)) is True
    assert is_fatal_error(EventProcessingError("failed")) is True
    assert is_fatal_error(AutoReconnect("connection reset")) is False
    assert is_fatal_error(RuntimeError("transient")) is False


# --------------------------------------------------------------------------- #
# Stream configuration & initial sync ordering
# --------------------------------------------------------------------------- #
def test_worker_watch_pipeline_initial_sync_order_and_checkpoint():
    stop = threading.Event()
    events = [
        change_event("t1", SOURCE_COLLECTION_MENU_CATEGORIES, "update", "cat-1"),
        change_event("t2", SOURCE_COLLECTION_REVIEWS, "insert", "review-9"),
    ]
    stream = FakeStream(events, empty_hook=stop_hook(stop))
    call_log: list[str] = []
    pipeline = FakePipeline(call_log=call_log)
    harness = WorkerHarness([stream], pipeline=pipeline, stop_event=stop, call_log=call_log)

    stats = harness.worker.run()

    # Watch opened BEFORE initial sync, sync BEFORE any event is applied.
    assert call_log == [
        "watch:fresh",
        "initial_sync",
        f"apply:{SOURCE_COLLECTION_MENU_CATEGORIES}:update:cat-1",
        f"apply:{SOURCE_COLLECTION_REVIEWS}:insert:review-9",
    ]
    assert pipeline.initial_sync_calls == 1
    assert pipeline.applied == [
        (SOURCE_COLLECTION_MENU_CATEGORIES, "update", "cat-1"),
        (SOURCE_COLLECTION_REVIEWS, "insert", "review-9"),
    ]

    # Watch definition: only the four whitelisted collections, updateLookup.
    assert len(harness.watch_calls) == 1
    watch = harness.watch_calls[0]
    match = watch["pipeline"][0]["$match"]
    assert match == {"ns.coll": {"$in": list(WATCHED_COLLECTIONS)}}
    assert set(match["ns.coll"]["$in"]) == {
        "restaurantbranches",
        "menucategories",
        "menuitems",
        "reviews",
    }
    assert not (set(match["ns.coll"]["$in"]) & FORBIDDEN)
    assert watch["kwargs"]["full_document"] == "updateLookup"
    assert watch["kwargs"]["max_await_time_ms"] == 50
    assert "resume_after" not in watch["kwargs"]
    assert stream.closed is True

    # Checkpoint advanced only after both events were applied.
    checkpoint = harness.checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t2"}
    assert checkpoint["events_processed"] == 2
    assert checkpoint["last_event"] == {
        "collection": "reviews",
        "operation_type": "insert",
        "document_id": "review-9",
        "skipped": False,
    }
    assert checkpoint["last_event_skipped"] is False

    status = harness.checkpoints.get_worker_status()
    assert status["state"] == "stopped"
    assert status["events_processed"] == 2
    assert status["pid"] == os.getpid()
    assert status["last_event"]["collection"] == "reviews"
    assert status["last_event"]["embedded"] == 1
    assert status["last_event_at"] is not None
    assert status["heartbeat_at"] is not None
    assert "started_at" in status and "process_started_at" in status and "stopped_at" in status
    assert stats["events_processed"] == 2
    assert stats["started_at"] is not None and stats["stopped_at"] is not None


def test_worker_resumes_from_saved_checkpoint_without_initial_sync():
    stop = threading.Event()
    checkpoints, _coll = make_checkpoints("t-saved", events_processed=5)
    stream = FakeStream(
        [change_event("t6", SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1")],
        empty_hook=stop_hook(stop),
    )
    pipeline = FakePipeline()
    harness = WorkerHarness([stream], pipeline=pipeline, checkpoints=checkpoints, stop_event=stop)

    harness.worker.run()

    watch = harness.watch_calls[0]
    assert watch["kwargs"]["resume_after"] == {"_data": "t-saved"}
    assert watch["kwargs"]["full_document"] == "updateLookup"
    assert pipeline.initial_sync_calls == 0
    assert pipeline.applied == [(SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1")]
    checkpoint = checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t6"}
    assert checkpoint["events_processed"] == 6
    status = checkpoints.get_worker_status()
    assert status["state"] == "stopped"
    assert status["resumed"] is True


# --------------------------------------------------------------------------- #
# Retry + checkpoint safety
# --------------------------------------------------------------------------- #
def test_event_retry_then_success_saves_checkpoint_only_after_success():
    stop = threading.Event()
    checkpoints, _coll = make_checkpoints("t0", events_processed=0)
    delays: list[float] = []
    pipeline = FakePipeline(fail_apply_times=2)
    stream = FakeStream(
        [change_event("t1", SOURCE_COLLECTION_MENU_ITEMS, "insert", "item-9")],
        empty_hook=stop_hook(stop),
    )
    harness = WorkerHarness(
        [stream],
        pipeline=pipeline,
        checkpoints=checkpoints,
        max_retries=2,
        retry_base=0.5,
        sleep_func=delays.append,
        stop_event=stop,
    )

    stats = harness.worker.run()

    assert delays == [0.5, 1.0]
    assert pipeline.apply_attempts == 3
    assert pipeline.applied == [(SOURCE_COLLECTION_MENU_ITEMS, "insert", "item-9")]
    checkpoint = checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t1"}
    assert checkpoint["events_processed"] == 1
    assert stats["events_processed"] == 1
    assert stats["retries"] == 2
    assert stats["errors"] == 2
    status = checkpoints.get_worker_status()
    assert status["state"] == "stopped"
    assert status["retries"] == 2
    assert status["last_event"]["document_id"] == "item-9"
    assert stream.closed is True


def test_event_failure_after_retries_keeps_checkpoint_and_next_run_resumes():
    checkpoints, _coll = make_checkpoints("t0", events_processed=3)
    delays: list[float] = []
    pipeline = FakePipeline(fail_apply_forever=True)
    stream = FakeStream([change_event("t1", SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1")])
    harness = WorkerHarness(
        [stream],
        pipeline=pipeline,
        checkpoints=checkpoints,
        max_retries=1,
        retry_base=1.0,
        sleep_func=delays.append,
    )

    with pytest.raises(ChangeStreamWorkerError):
        harness.worker.run()

    # One initial attempt + max_retries(1) retry; checkpoint NOT advanced.
    assert delays == [1.0]
    assert pipeline.apply_attempts == 2
    checkpoint = checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t0"}
    assert checkpoint["events_processed"] == 3
    assert stream.closed is True
    status = checkpoints.get_worker_status()
    assert status["state"] == "error"
    assert "RuntimeError" in status["last_error"]

    # A fresh worker resumes from t0 and redelivers/commits the same event.
    stop = threading.Event()
    healthy_pipeline = FakePipeline()
    recovery_stream = FakeStream(
        [change_event("t1", SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1")],
        empty_hook=stop_hook(stop),
    )
    recovery = WorkerHarness(
        [recovery_stream],
        pipeline=healthy_pipeline,
        checkpoints=checkpoints,
        stop_event=stop,
    )
    recovery.worker.run()
    assert recovery.watch_calls[0]["kwargs"]["resume_after"] == {"_data": "t0"}
    assert healthy_pipeline.initial_sync_calls == 0
    assert healthy_pipeline.applied == [(SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1")]
    assert checkpoints.get_checkpoint_document()["resume_token"] == {"_data": "t1"}
    assert checkpoints.get_checkpoint_document()["events_processed"] == 4


# --------------------------------------------------------------------------- #
# Expired resume tokens / resync
# --------------------------------------------------------------------------- #
def test_expired_resume_token_on_open_clears_checkpoint_and_resyncs():
    stop = threading.Event()
    checkpoints, _coll = make_checkpoints("t-old", events_processed=2)
    call_log: list[str] = []
    pipeline = FakePipeline(call_log=call_log)
    fresh_stream = FakeStream(
        [change_event("t-new", SOURCE_COLLECTION_MENU_CATEGORIES, "update", "cat-1")],
        empty_hook=stop_hook(stop),
    )
    harness = WorkerHarness(
        [OperationFailure("Resume token was not found in the oplog", code=286), fresh_stream],
        pipeline=pipeline,
        checkpoints=checkpoints,
        stop_event=stop,
        call_log=call_log,
    )

    stats = harness.worker.run()

    assert [call["kwargs"].get("resume_after") for call in harness.watch_calls] == [
        {"_data": "t-old"},
        None,
    ]
    # Fresh stream opened BEFORE reconciliation sync; then buffered event applied.
    assert call_log == [
        "watch:resume",
        "watch:fresh",
        "initial_sync",
        f"apply:{SOURCE_COLLECTION_MENU_CATEGORIES}:update:cat-1",
    ]
    assert pipeline.initial_sync_calls == 1
    assert stats["resyncs"] == 1
    checkpoint = checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t-new"}
    assert checkpoint["events_processed"] == 3
    assert checkpoint["cleared_reason"] == "resume_token_invalid"
    assert checkpoint["cleared_at"] is not None
    assert harness.checkpoints.get_worker_status()["state"] == "stopped"


def test_expired_resume_token_mid_stream_triggers_resync():
    stop = threading.Event()
    checkpoints, _coll = make_checkpoints("t1", events_processed=1)
    call_log: list[str] = []
    pipeline = FakePipeline(call_log=call_log)
    stream1 = FakeStream(errors=[OperationFailure("ChangeStreamHistoryLost", code=286)])
    stream2 = FakeStream(
        [change_event("t2", SOURCE_COLLECTION_MENU_CATEGORIES, "update", "cat-2")],
        empty_hook=stop_hook(stop),
    )
    harness = WorkerHarness(
        [stream1, stream2],
        pipeline=pipeline,
        checkpoints=checkpoints,
        stop_event=stop,
        call_log=call_log,
    )

    stats = harness.worker.run()

    assert [call["kwargs"].get("resume_after") for call in harness.watch_calls] == [
        {"_data": "t1"},
        None,
    ]
    assert call_log == [
        "watch:resume",
        "watch:fresh",
        "initial_sync",
        f"apply:{SOURCE_COLLECTION_MENU_CATEGORIES}:update:cat-2",
    ]
    assert stats["resyncs"] == 1
    assert pipeline.initial_sync_calls == 1
    assert stream1.closed is True and stream2.closed is True
    assert checkpoints.get_checkpoint_document()["resume_token"] == {"_data": "t2"}
    assert checkpoints.get_checkpoint_document()["events_processed"] == 2


def test_drop_event_clears_checkpoint_and_resyncs_without_apply():
    stop = threading.Event()
    checkpoints, _coll = make_checkpoints("t0", events_processed=4)
    call_log: list[str] = []
    pipeline = FakePipeline(call_log=call_log)
    stream1 = FakeStream([change_event("t-drop", SOURCE_COLLECTION_MENU_ITEMS, "drop")])
    stream2 = FakeStream(
        [change_event("t5", SOURCE_COLLECTION_REVIEWS, "insert", "review-5")],
        empty_hook=stop_hook(stop),
    )
    harness = WorkerHarness(
        [stream1, stream2],
        pipeline=pipeline,
        checkpoints=checkpoints,
        stop_event=stop,
        call_log=call_log,
    )

    stats = harness.worker.run()

    assert [call["kwargs"].get("resume_after") for call in harness.watch_calls] == [
        {"_data": "t0"},
        None,
    ]
    assert call_log == [
        "watch:resume",
        "watch:fresh",
        "initial_sync",
        f"apply:{SOURCE_COLLECTION_REVIEWS}:insert:review-5",
    ]
    assert pipeline.applied == [(SOURCE_COLLECTION_REVIEWS, "insert", "review-5")]
    assert stats["resyncs"] == 1
    stream1_events = [item for item in pipeline.applied if item[0] == SOURCE_COLLECTION_MENU_ITEMS]
    assert stream1_events == []
    assert checkpoints.get_checkpoint_document()["resume_token"] == {"_data": "t5"}
    assert checkpoints.get_checkpoint_document()["events_processed"] == 5


# --------------------------------------------------------------------------- #
# Forbidden collections / unsupported operations
# --------------------------------------------------------------------------- #
def test_non_watched_collection_events_are_never_applied_but_skipped_past():
    stop = threading.Event()
    checkpoints, collection = make_checkpoints("t0", events_processed=0)
    pipeline = FakePipeline()
    events = [
        change_event("t-u", "user_interactions", "insert", "interaction-1"),
        change_event("t-b", "bookings", "update", "booking-1"),
        change_event("t-p", "payments", "insert", "payment-1"),
        change_event("t-f", "favorites", "delete", "favorite-1"),
        change_event("t-u2", "users", "replace", "user-1"),
        change_event("t-ok", SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1"),
    ]
    stream = FakeStream(events, empty_hook=stop_hook(stop))
    harness = WorkerHarness([stream], pipeline=pipeline, checkpoints=checkpoints, stop_event=stop)

    stats = harness.worker.run()

    assert pipeline.apply_attempts == 1
    assert pipeline.applied == [(SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1")]
    assert stats["events_skipped"] == 5
    assert stats["events_ignored"] == 5
    assert stats["events_processed"] == 1
    assert pipeline.initial_sync_calls == 0  # resumed from the seeded checkpoint
    assert harness.watch_calls[0]["kwargs"]["resume_after"] == {"_data": "t0"}

    checkpoint = checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t-ok"}
    assert checkpoint["events_processed"] == 6
    skipped_saves = [
        call[2]["$set"]["last_event"]
        for call in collection.calls
        if call[0] == "update_one" and call[1].get("_id") == "change_stream"
    ]
    # Events for non-watched collections are only advanced past (marked skipped);
    # they are never handed to the indexing pipeline and never vectorized.
    assert len(skipped_saves) == 6
    assert [entry["skipped"] for entry in skipped_saves[:5]] == [True] * 5
    assert [entry["collection"] for entry in skipped_saves[:5]] == [
        "user_interactions",
        "bookings",
        "payments",
        "favorites",
        "users",
    ]
    assert skipped_saves[5]["skipped"] is False
    assert skipped_saves[5]["collection"] == SOURCE_COLLECTION_MENU_ITEMS
    assert all(applied[0] in WATCHED_COLLECTIONS for applied in pipeline.applied)


# --------------------------------------------------------------------------- #
# Heartbeats / shutdown / reconnection
# --------------------------------------------------------------------------- #
def test_idle_heartbeats_and_graceful_stop():
    checkpoints, _coll = make_checkpoints("t0")
    empty_calls = {"count": 0}

    def empty_hook(_stream):
        empty_calls["count"] += 1
        if empty_calls["count"] >= 3:
            harness.worker.request_stop()
        return None

    stream = FakeStream(empty_hook=empty_hook)
    harness = WorkerHarness(
        [stream],
        pipeline=FakePipeline(),
        checkpoints=checkpoints,
        heartbeat_interval_seconds=0.0,
    )

    stats = harness.worker.run()

    assert stats["events_processed"] == 0
    assert empty_calls["count"] == 3
    assert stream.closed is True
    status = checkpoints.get_worker_status()
    assert status["state"] == "stopped"
    assert status["heartbeat_at"] is not None
    assert status["stopped_at"] is not None
    assert status["events_processed"] == 0
    heartbeat_updates = [
        call
        for call in checkpoints.collection.calls
        if call[0] == "update_one"
        and call[1].get("_id") == "worker_status"
        and call[2].get("$set", {}).get("state") == "running"
    ]
    # At least: initial running status + 3 idle heartbeats.
    assert len(heartbeat_updates) >= 4
    # Resume token is never exposed in status info.
    info = checkpoints.get_checkpoint_info()
    assert info["resume_token_saved"] is True
    assert "resume_token" not in info


def test_pre_stopped_worker_does_not_open_stream():
    stop = threading.Event()
    stop.set()
    harness = WorkerHarness([], pipeline=FakePipeline(), stop_event=stop)
    stats = harness.worker.run()
    assert harness.watch_calls == []
    assert stats["events_processed"] == 0
    assert harness.checkpoints.get_worker_status()["state"] == "stopped"


def test_transient_stream_error_reconnects_from_saved_checkpoint():
    stop = threading.Event()
    checkpoints, _coll = make_checkpoints("t0", events_processed=0)
    delays: list[float] = []
    call_log: list[str] = []
    pipeline = FakePipeline(call_log=call_log)
    stream1 = FakeStream(errors=[AutoReconnect("connection reset by peer")])
    stream2 = FakeStream(
        [change_event("t1", SOURCE_COLLECTION_REVIEWS, "insert", "review-1")],
        empty_hook=stop_hook(stop),
    )
    harness = WorkerHarness(
        [stream1, stream2],
        pipeline=pipeline,
        checkpoints=checkpoints,
        max_retries=2,
        retry_base=2.0,
        sleep_func=delays.append,
        stop_event=stop,
        call_log=call_log,
    )

    stats = harness.worker.run()

    assert [call["kwargs"].get("resume_after") for call in harness.watch_calls] == [
        {"_data": "t0"},
        {"_data": "t0"},
    ]
    assert delays == [2.0]
    assert pipeline.initial_sync_calls == 0
    assert pipeline.applied == [(SOURCE_COLLECTION_REVIEWS, "insert", "review-1")]
    assert call_log == [
        "watch:resume",
        "watch:resume",
        f"apply:{SOURCE_COLLECTION_REVIEWS}:insert:review-1",
    ]
    assert stream1.closed is True and stream2.closed is True
    assert stats["errors"] == 1
    assert stats["events_processed"] == 1
    assert checkpoints.get_checkpoint_document()["resume_token"] == {"_data": "t1"}
    assert checkpoints.get_worker_status()["state"] == "stopped"


def test_repeated_stream_errors_exhaust_retries_and_report_error():
    delays: list[float] = []
    checkpoints = CheckpointStore(RecordingDatabase())
    pipeline = FakePipeline()
    harness = WorkerHarness(
        [RuntimeError("boom-1"), RuntimeError("boom-2"), RuntimeError("boom-3")],
        pipeline=pipeline,
        checkpoints=checkpoints,
        max_retries=2,
        retry_base=1.0,
        sleep_func=delays.append,
    )

    with pytest.raises(ChangeStreamWorkerError):
        harness.worker.run()

    assert delays == [1.0, 2.0]
    assert len(harness.watch_calls) == 3
    assert pipeline.initial_sync_calls == 0
    status = checkpoints.get_worker_status()
    assert status["state"] == "error"
    assert "RuntimeError" in status["last_error"]
    assert status["consecutive_failures"] == 3


def test_fatal_auth_error_is_not_retried():
    delays: list[float] = []
    checkpoints = CheckpointStore(RecordingDatabase())
    harness = WorkerHarness(
        [OperationFailure("not authorized on bookmytable to execute command", code=13)],
        pipeline=FakePipeline(),
        checkpoints=checkpoints,
        max_retries=5,
        retry_base=1.0,
        sleep_func=delays.append,
    )

    with pytest.raises(ChangeStreamWorkerError):
        harness.worker.run()

    assert delays == []
    assert len(harness.watch_calls) == 1
    status = checkpoints.get_worker_status()
    assert status["state"] == "error"
    assert "Unauthorized" in status["last_error"] or "not authorized" in status["last_error"]


def test_shutdown_requested_during_retry_sleep_stops_gracefully_without_checkpoint_advance():
    stop = threading.Event()
    checkpoints, _coll = make_checkpoints("t0", events_processed=1)
    delays: list[float] = []
    pipeline = FakePipeline(fail_apply_forever=True)
    stream = FakeStream([change_event("t1", SOURCE_COLLECTION_MENU_ITEMS, "update", "item-1")])

    def sleepy(seconds: float) -> None:
        delays.append(seconds)
        stop.set()

    harness = WorkerHarness(
        [stream],
        pipeline=pipeline,
        checkpoints=checkpoints,
        max_retries=3,
        retry_base=0.25,
        sleep_func=sleepy,
        stop_event=stop,
    )

    stats = harness.worker.run()

    assert delays == [0.25]
    assert pipeline.apply_attempts == 1
    assert stats["events_processed"] == 0
    checkpoint = checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t0"}
    assert checkpoint["events_processed"] == 1
    assert stream.closed is True
    status = checkpoints.get_worker_status()
    assert status["state"] == "stopped"
    assert "last_error" not in status or status.get("last_error") is None


# --------------------------------------------------------------------------- #
# End-to-end (in-memory): worker + real IndexingPipeline + real CheckpointStore
# --------------------------------------------------------------------------- #
def test_worker_with_real_pipeline_vectors_events_and_checkpoints():
    data = sample_source_data()
    # Insert happens DURING the initial sync window: present in source when the
    # sync runs, and also delivered as a buffered change event.
    data["items"].append(
        {
            "_id": "item-4",
            "name": "Dal Makhani",
            "description": "Slow-cooked black lentils.",
            "foodType": "veg",
            "branch": "branch-1",
            "category": "cat-1",
            "isActive": True,
            "isAvailable": True,
        }
    )
    repo = make_repo(data)
    store = FakeVectorStore()
    embedder = FakeEmbedder()
    checkpoints = CheckpointStore(RecordingDatabase())
    pipeline = IndexingPipeline(repo, store, embedder, checkpoints, batch_size=32, embedding_batch_size=32)

    stop = threading.Event()
    events = [
        change_event("t1", SOURCE_COLLECTION_MENU_ITEMS, "insert", "item-4"),
        change_event("t2", SOURCE_COLLECTION_MENU_ITEMS, "update", "item-4"),
    ]

    class MutatingStream(FakeStream):
        """Mutates item-4 after delivering t1, mimicking a real update arriving later."""

        def __init__(self, stream_events, *, source_repo, **kwargs):
            super().__init__(stream_events, **kwargs)
            self._source_repo = source_repo

        def try_next(self):
            event = super().try_next()
            if event is not None and event.get("_id", {}).get("_data") == "t1":
                self._source_repo.items["item-4"]["description"] = (
                    "Slow-cooked black lentils with butter and cream."
                )
            return event

    stream = MutatingStream(events, source_repo=repo, empty_hook=stop_hook(stop))
    watch_calls = []

    def watch_factory(pipeline_arg, kwargs):
        watch_calls.append({"pipeline": pipeline_arg, "kwargs": kwargs})
        return stream

    worker = ChangeStreamWorker(
        source_repo=repo,
        pipeline=pipeline,
        checkpoint_store=checkpoints,
        max_retries=2,
        retry_base_seconds=0.1,
        max_await_ms=50,
        stop_event=stop,
        watch_factory=watch_factory,
    )

    stats = worker.run()

    assert stats["events_processed"] == 2
    assert len(watch_calls) == 1
    assert watch_calls[0]["kwargs"]["full_document"] == "updateLookup"

    # Initial sync: 9 chunks (8 + item-4) embedded once; event t1 (already synced) is a
    # no-op; event t2 re-embeds only item-4's chunk.
    assert len(embedder.passage_calls) == 2
    assert len(embedder.passage_calls[0]) == 9
    assert embedder.passage_calls[1] == [store.docs["menu_item:item-4:0"]["text"]]
    assert "butter and cream" in store.docs["menu_item:item-4:0"]["text"]
    assert len(store.docs) == 9
    assert all(len(doc["embedding"]) == 384 for doc in store.docs.values())

    checkpoint = checkpoints.get_checkpoint_document()
    assert checkpoint["resume_token"] == {"_data": "t2"}
    assert checkpoint["events_processed"] == 2
    assert checkpoints.get_run_summary("last_incremental_sync")["mode"] == "worker_initial_sync"
    assert checkpoints.get_run_summary("last_incremental_sync")["status"] == "success"
    assert repo.accessed == set(WATCHED_COLLECTIONS)
    assert not (repo.accessed & FORBIDDEN)
