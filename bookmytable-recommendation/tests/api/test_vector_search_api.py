"""Unit tests for semantic search, vector store, checkpoints, Atlas index
management, status aggregation and the FastAPI service (all mocked)."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pymongo import ReplaceOne, UpdateOne
from pymongo.errors import BulkWriteError, OperationFailure

from app.main import app, get_search_service, get_status_service
from vector.atlas_index import (
    AtlasIndexError,
    AtlasIndexMismatchError,
    AtlasIndexTimeoutError,
    atlas_index_overview,
    definition_matches,
    ensure_vector_search_index,
    inspect_search_indexes,
)
from vector.checkpoint import CheckpointStore, serialize_document
from vector.constants import (
    ATLAS_VECTOR_INDEX_DEFINITION,
    ATLAS_VECTOR_INDEX_NAME,
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    SOURCE_TYPE_MENU_ITEM,
    SOURCE_TYPE_REVIEW,
    STATUS_LAST_FULL_INDEX_ID,
    STATUS_LAST_INCREMENTAL_SYNC_ID,
    VECTOR_COLLECTION_SECONDARY_INDEXES,
)
from vector.search import (
    SemanticSearchService,
    SemanticSearchUnavailable,
    build_vector_filter,
    compute_num_candidates,
)
from vector.status_service import StatusService
from vector.vector_store import (
    DELETE_BATCH_SIZE,
    VectorStore,
    VectorStoreError,
    build_vector_document,
)
from vector_fakes import FakeEmbedder, FakeVectorStore, RecordingCollection, RecordingDatabase

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Search helpers
# --------------------------------------------------------------------------- #
def test_build_vector_filter_defaults_and_all_clauses():
    assert build_vector_filter() == {
        "$and": [
            {"metadata.is_active": {"$eq": True}},
            {"metadata.embedding_model": {"$eq": EMBEDDING_MODEL_NAME}},
        ]
    }
    assert build_vector_filter(active_only=False) == {
        "$and": [{"metadata.embedding_model": {"$eq": EMBEDDING_MODEL_NAME}}]
    }
    full = build_vector_filter(
        restaurant_id="branch-1",
        source_type=SOURCE_TYPE_MENU_ITEM,
        city="Jaipur",
        cuisine="Indian",
        active_only=True,
    )
    assert full == {
        "$and": [
            {"restaurant_id": {"$eq": "branch-1"}},
            {"source_type": {"$eq": SOURCE_TYPE_MENU_ITEM}},
            {"metadata.city": {"$eq": "Jaipur"}},
            {"metadata.cuisine": {"$eq": "Indian"}},
            {"metadata.is_active": {"$eq": True}},
            {"metadata.embedding_model": {"$eq": EMBEDDING_MODEL_NAME}},
        ]
    }


def test_compute_num_candidates_heuristic_and_validation():
    assert compute_num_candidates(5) == 50
    assert compute_num_candidates(20) == 200
    assert compute_num_candidates(2) == 50
    assert compute_num_candidates(5, 300) == 300
    with pytest.raises(ValueError):
        compute_num_candidates(10, 5)
    with pytest.raises(ValueError):
        compute_num_candidates(5, 0)
    with pytest.raises(ValueError):
        compute_num_candidates(5, 1001)


def empty_vector(**kwargs):
    return [0.0] * (EMBEDDING_DIMENSIONS - 1) + [1.0]


class StubVectorStore:
    def __init__(self, docs):
        self.docs = docs
        self.calls = []

    def search(self, query_vector, **kwargs):
        self.calls.append({"query_vector": list(query_vector), **kwargs})
        return copy.deepcopy(self.docs)


def test_semantic_search_embeds_query_and_passes_filters_and_maps_results():
    store = FakeVectorStore()
    store.search_results = [
        {
            "_id": "review:review-1:0",
            "score": 0.81234567,
            "restaurant_id": "branch-1",
            "source_type": SOURCE_TYPE_REVIEW,
            "source_id": "review-1",
            "chunk_index": 0,
            "text": "Amazing paneer and warm service.",
            "metadata": {"city": "Jaipur", "cuisine": ["Indian"], "is_active": True},
        },
        {
            "_id": "menu_item:item-1:0",
            "score": 0.91234567,
            "restaurant_id": "branch-1",
            "source_type": SOURCE_TYPE_MENU_ITEM,
            "source_id": "item-1",
            "chunk_index": 0,
            "text": "Paneer Butter Masala with creamy gravy.",
            "metadata": {"city": "Jaipur", "cuisine": ["Indian"], "is_active": True},
        },
        {
            "_id": "menu_item:item-2:0",
            "score": 0.4,
            "restaurant_id": "branch-1",
            "source_type": SOURCE_TYPE_MENU_ITEM,
            "source_id": "item-2",
            "chunk_index": 0,
            "text": "Garlic Naan.",
            "metadata": {"city": "Jaipur", "cuisine": ["Indian"], "is_active": True},
        },
    ]
    embedder = FakeEmbedder()
    service = SemanticSearchService(store, embedder)

    results = service.search(
        "  creamy curry  ",
        limit=2,
        restaurant_id="branch-1",
        source_type=SOURCE_TYPE_MENU_ITEM,
        city="Jaipur",
        cuisine="Indian",
        num_candidates=30,
        min_score=0.5,
    )

    # E5 query prefix is applied by the embedder; the service passes the raw query.
    assert embedder.query_calls == ["creamy curry"]
    assert len(store.search_calls) == 1
    call = store.search_calls[0]
    assert call["limit"] == 2
    assert call["num_candidates"] == 30
    assert call["min_score"] == 0.5
    assert call["filter"] == build_vector_filter(
        restaurant_id="branch-1",
        source_type=SOURCE_TYPE_MENU_ITEM,
        city="Jaipur",
        cuisine="Indian",
        active_only=True,
    )
    vector = call["query_vector"]
    assert len(vector) == EMBEDDING_DIMENSIONS
    assert all(isinstance(value, float) for value in vector)
    assert abs(sum(value * value for value in vector) ** 0.5 - 1.0) < 1e-5

    # Sorted by score descending, limited, low score filtered out, scores rounded.
    assert [item["chunk_id"] for item in results] == ["menu_item:item-1:0", "review:review-1:0"]
    assert results[0]["score"] == 0.912346
    assert results[1]["score"] == 0.812346
    assert set(results[0]) == {
        "chunk_id",
        "score",
        "restaurant_id",
        "source_type",
        "source_id",
        "chunk_index",
        "text",
        "metadata",
    }
    assert results[0]["metadata"]["cuisine"] == ["Indian"]


def test_semantic_search_service_post_filters_min_score_and_limit():
    docs = [
        {"_id": "a", "score": 0.3, "text": "low", "source_type": "review", "metadata": {}},
        {"_id": "b", "score": 0.8, "text": "high", "source_type": "review", "metadata": None},
        {"_id": "c", "score": 0.6, "text": "mid", "source_type": "review", "metadata": {}},
        {"_id": "d", "score": 0.9, "text": "top", "source_type": "review", "metadata": {}},
    ]
    store = StubVectorStore(docs)
    service = SemanticSearchService(store, FakeEmbedder())

    results = service.search("anything", limit=2, min_score=0.5)

    # Stub ignores min_score/limit; service enforces sorting, min_score, and limit.
    assert [item["chunk_id"] for item in results] == ["d", "b"]
    assert results[1]["metadata"] == {}
    assert store.calls[0]["limit"] == 2
    assert store.calls[0]["num_candidates"] == 50
    assert store.calls[0]["filter"] == build_vector_filter()
    assert store.calls[0]["min_score"] == 0.5


def test_semantic_search_blank_optional_filters_are_ignored():
    store = FakeVectorStore()
    service = SemanticSearchService(store, FakeEmbedder())
    service.search("biryani", city="   ", cuisine="", restaurant_id="  ", source_type=None, active_only=False)
    assert store.search_calls[0]["filter"] == build_vector_filter(active_only=False)
    assert service.search("biryani", active_only=False) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": ""},
        {"query": "   "},
        {"query": "x" * 501},
        {"query": "ok", "limit": 0},
        {"query": "ok", "limit": 21},
        {"query": "ok", "source_type": "booking"},
        {"query": "ok", "source_type": "restaurant"},
        {"query": "ok", "num_candidates": 3, "limit": 5},
        {"query": "ok", "num_candidates": 1001},
        {"query": "ok", "min_score": 1.01},
        {"query": "ok", "min_score": -0.1},
        {"query": "ok", "city": "x" * 81},
        {"query": "ok", "cuisine": 123},
        {"query": "ok", "restaurant_id": "x" * 65},
        {"query": 123},
    ],
)
def test_semantic_search_rejects_invalid_arguments(kwargs):
    store = FakeVectorStore()
    embedder = FakeEmbedder()
    service = SemanticSearchService(store, embedder)
    with pytest.raises(ValueError):
        service.search(**kwargs)
    assert embedder.query_calls == []
    assert store.search_calls == []


def test_semantic_search_accepts_short_valid_filters_and_max_values():
    store = FakeVectorStore()
    service = SemanticSearchService(store, FakeEmbedder())
    assert service.search("ok", source_type=SOURCE_TYPE_REVIEW, min_score=0.0, limit=20, num_candidates=1000) == []
    call = store.search_calls[0]
    assert call["limit"] == 20 and call["num_candidates"] == 1000 and call["min_score"] == 0.0


def test_semantic_search_wraps_backend_failures_as_unavailable():
    failing_embedder = FakeEmbedder(fail_all=True)
    service = SemanticSearchService(FakeVectorStore(), failing_embedder)
    with pytest.raises(SemanticSearchUnavailable):
        service.search("paneer")

    wrong_dims = FakeEmbedder(dims=128)
    service = SemanticSearchService(FakeVectorStore(), wrong_dims)
    with pytest.raises(SemanticSearchUnavailable):
        service.search("paneer")

    class BrokenStore:
        def search(self, *args, **kwargs):
            raise OperationFailure("vector index missing", code=31007)

    service = SemanticSearchService(BrokenStore(), FakeEmbedder())
    with pytest.raises(SemanticSearchUnavailable, match="Vector search failed"):
        service.search("paneer")


# --------------------------------------------------------------------------- #
# VectorStore (with RecordingCollection)
# --------------------------------------------------------------------------- #
def make_store():
    db = RecordingDatabase()
    store = VectorStore(db, "knowledge_chunks")
    return store, db["knowledge_chunks"]


def test_vector_store_ensure_schema_is_additive_and_idempotent():
    store, coll = make_store()
    store.ensure_schema()
    names = [model.document["name"] for model in coll.indexes]
    assert names == [name for _keys, name in VECTOR_COLLECTION_SECONDARY_INDEXES]
    store.ensure_schema()
    assert len(coll.indexes) == len(VECTOR_COLLECTION_SECONDARY_INDEXES)

    store2, coll2 = make_store()

    def deny(_models):
        raise RuntimeError("index creation not permitted")

    coll2.create_indexes = deny
    store2.ensure_schema()  # warning only, never raises, still marked ready
    assert store2._schema_ready is True


def test_vector_store_load_states_uses_size_projection_and_ids_filter():
    store, coll = make_store()
    assert store.load_states(ids=[]) == {}
    assert coll.calls == []

    coll.aggregate_result = [
        {
            "_id": "review:r1:0",
            "content_hash": "h",
            "embedding_model": EMBEDDING_MODEL_NAME,
            "embedding_dim": 384,
            "metadata": {"is_active": True},
            "source_type": "review",
            "source_id": "r1",
            "restaurant_id": "b1",
            "chunk_index": 0,
        }
    ]
    states = store.load_states()
    pipeline = coll.calls[-1][1]
    assert pipeline[0]["$project"]["embedding_dim"] == {"$size": {"$ifNull": ["$embedding", []]}}
    assert "embedding" not in pipeline[0]["$project"]
    assert set(states) == {"review:r1:0"}
    assert states["review:r1:0"]["embedding_dim"] == 384

    store.load_states(ids=["a", "b"])
    pipeline = coll.calls[-1][1]
    assert pipeline[0] == {"$match": {"_id": {"$in": ["a", "b"]}}}


def test_vector_store_replace_and_metadata_update_operations():
    store, coll = make_store()
    assert store.replace_chunks([]) == 0
    assert coll.bulk_write_calls == []

    doc = build_vector_document(
        {"_id": "review:r1:0", "embedding_model": EMBEDDING_MODEL_NAME, "metadata": {"city": "Jaipur"}},
        empty_vector(),
        now=NOW,
    )
    assert store.replace_chunks([doc]) == 1
    ops, ordered = coll.bulk_write_calls[0]
    assert ordered is False
    assert isinstance(ops[0], ReplaceOne)
    assert ops[0]._filter == {"_id": "review:r1:0"}
    assert ops[0]._doc == doc
    assert ops[0]._upsert is True

    assert store.update_chunk_metadata([("review:r1:0", {"metadata": {"is_active": False}})]) == 1
    ops, ordered = coll.bulk_write_calls[1]
    assert ordered is False
    assert isinstance(ops[0], UpdateOne)
    assert ops[0]._filter == {"_id": "review:r1:0"}
    assert ops[0]._doc == {"$set": {"metadata": {"is_active": False}}}
    assert store.update_chunk_metadata([]) == 0

    coll.bulk_write_error = BulkWriteError({"writeErrors": [{"errmsg": "boom", "code": 11000, "index": 0}], "nWriteErrors": 1})
    with pytest.raises(VectorStoreError, match="Bulk replace failed"):
        store.replace_chunks([doc])
    with pytest.raises(VectorStoreError, match="Bulk metadata update failed"):
        store.update_chunk_metadata([("review:r1:0", {"metadata": {}})])


def test_vector_store_delete_ids_dedupes_and_batches():
    store, coll = make_store()
    ids = [f"id-{i}" for i in range(DELETE_BATCH_SIZE + 1)]
    coll.docs = {chunk_id: {"_id": chunk_id} for chunk_id in ids}

    deleted = store.delete_ids(ids + ["id-0", "id-1"])

    assert deleted == DELETE_BATCH_SIZE + 1
    assert len(coll.delete_many_calls) == 2
    first = coll.delete_many_calls[0]["_id"]["$in"]
    second = coll.delete_many_calls[1]["_id"]["$in"]
    assert len(first) == DELETE_BATCH_SIZE
    assert len(second) == 1
    assert len(set(first + second)) == DELETE_BATCH_SIZE + 1
    assert store.delete_ids([]) == 0


def test_vector_store_search_pipeline_shape():
    store, coll = make_store()
    coll.aggregate_result = [{"_id": "review:r1:0", "score": 0.77, "text": "nice"}]
    query_vector = empty_vector()
    vector_filter = build_vector_filter(city="Jaipur")

    results = store.search(query_vector, limit=4, num_candidates=40, filter=vector_filter, min_score=0.3)

    assert results == [{"_id": "review:r1:0", "score": 0.77, "text": "nice"}]
    pipeline = coll.calls[-1][1]
    assert [list(stage)[0] for stage in pipeline] == ["$vectorSearch", "$set", "$project", "$match", "$limit"]
    vector_stage = pipeline[0]["$vectorSearch"]
    assert vector_stage["index"] == ATLAS_VECTOR_INDEX_NAME
    assert vector_stage["path"] == "embedding"
    assert vector_stage["numCandidates"] == 40
    assert vector_stage["limit"] == 4
    assert vector_stage["filter"] == vector_filter
    assert len(vector_stage["queryVector"]) == EMBEDDING_DIMENSIONS
    assert all(isinstance(value, float) for value in vector_stage["queryVector"])
    assert pipeline[1] == {"$set": {"score": {"$meta": "vectorSearchScore"}}}
    project = pipeline[2]["$project"]
    assert "embedding" not in project and project["text"] == 1 and project["metadata"] == 1
    assert pipeline[3] == {"$match": {"score": {"$gte": 0.3}}}
    assert pipeline[4] == {"$limit": 4}

    store.search(query_vector, limit=2, num_candidates=20)
    pipeline = coll.calls[-1][1]
    assert "filter" not in pipeline[0]["$vectorSearch"]
    assert [list(stage)[0] for stage in pipeline] == ["$vectorSearch", "$set", "$project", "$limit"]


def test_vector_store_counts():
    store, coll = make_store()
    coll.docs = {"a": {"_id": "a"}, "b": {"_id": "b"}}
    assert store.count_all() == 2
    coll.aggregate_result = [{"_id": "review", "count": 2}, {"_id": "menu_item", "count": 5}, {"_id": None, "count": 9}]
    assert store.count_by_source_type() == {"review": 2, "menu_item": 5}
    coll.aggregate_result = [{"_id": 384, "count": 7}]
    assert store.count_by_embedding_dim() == {"384": 7}


# --------------------------------------------------------------------------- #
# CheckpointStore
# --------------------------------------------------------------------------- #
def make_checkpoints():
    db = RecordingDatabase()
    return CheckpointStore(db), db["indexer_checkpoints"]


def test_checkpoint_resume_token_save_and_sanitized_info():
    checkpoints, coll = make_checkpoints()
    assert checkpoints.get_resume_token() is None
    assert checkpoints.get_checkpoint_info() == {"resume_token_saved": False}

    checkpoints.save_resume_token(
        {"_data": "secret-token-value"},
        event={"collection": "reviews", "operation_type": "insert", "document_id": "r1"},
        now=NOW,
    )
    assert checkpoints.get_resume_token() == {"_data": "secret-token-value"}
    doc = checkpoints.get_checkpoint_document()
    assert doc["events_processed"] == 1
    assert doc["created_at"] == NOW
    assert doc["updated_at"] == NOW
    assert doc["last_event"] == {"collection": "reviews", "operation_type": "insert", "document_id": "r1", "skipped": False}
    assert doc["last_event_skipped"] is False

    later = NOW + timedelta(seconds=5)
    checkpoints.save_resume_token({"_data": "token-2"}, now=later, skipped=True)
    doc = checkpoints.get_checkpoint_document()
    assert doc["events_processed"] == 2
    assert doc["created_at"] == NOW  # setOnInsert only
    assert doc["updated_at"] == later
    assert doc["last_event_skipped"] is True

    with pytest.raises(ValueError):
        checkpoints.save_resume_token(None)
    assert checkpoints.get_checkpoint_document()["events_processed"] == 2

    info = checkpoints.get_checkpoint_info()
    assert info["resume_token_saved"] is True
    assert info["events_processed"] == 2
    assert info["last_event"]["collection"] == "reviews"
    assert "resume_token" not in info and "_data" not in info
    dumped = json.dumps(info)
    assert "secret-token-value" not in dumped and "token-2" not in dumped


def test_checkpoint_clear_resume_token_keeps_counters_and_records_reason():
    checkpoints, _coll = make_checkpoints()
    checkpoints.save_resume_token({"_data": "t1"}, now=NOW)
    checkpoints.save_resume_token({"_data": "t2"}, now=NOW + timedelta(seconds=1))
    cleared_at = NOW + timedelta(seconds=2)
    checkpoints.clear_resume_token(reason="resume_token_invalid", now=cleared_at)

    assert checkpoints.get_resume_token() is None
    doc = checkpoints.get_checkpoint_document()
    assert "resume_token" not in doc
    assert doc["events_processed"] == 2
    assert doc["cleared_reason"] == "resume_token_invalid"
    assert doc["cleared_at"] == cleared_at
    info = checkpoints.get_checkpoint_info()
    assert info["resume_token_saved"] is False
    assert info["cleared_reason"] == "resume_token_invalid"
    assert info["cleared_at"] == cleared_at.isoformat()


def test_checkpoint_run_summaries_validate_keys_and_serialize_datetimes():
    checkpoints, coll = make_checkpoints()
    assert checkpoints.get_run_summary(STATUS_LAST_FULL_INDEX_ID) is None
    with pytest.raises(ValueError):
        checkpoints.save_run_summary("change_stream", {"status": "success"})

    summary = {
        "run_id": "run-1",
        "mode": "full",
        "status": "success",
        "finished_at": "2026-06-01T12:05:00+00:00",
        "nested": {"started": NOW, "times": [NOW]},
    }
    checkpoints.save_run_summary(STATUS_LAST_FULL_INDEX_ID, summary)
    saved = checkpoints.get_run_summary(STATUS_LAST_FULL_INDEX_ID)
    assert saved["_id"] == STATUS_LAST_FULL_INDEX_ID
    assert saved["kind"] == "run_summary"
    assert saved["run_id"] == "run-1"
    assert saved["finished_at"] == "2026-06-01T12:05:00+00:00"
    assert saved["updated_at"] == "2026-06-01T12:05:00+00:00"
    assert saved["nested"] == {"started": NOW.isoformat(), "times": [NOW.isoformat()]}
    assert json.dumps(saved)  # JSON serializable

    checkpoints.save_run_summary(STATUS_LAST_INCREMENTAL_SYNC_ID, {**summary, "mode": "incremental"})
    assert checkpoints.get_run_summary(STATUS_LAST_INCREMENTAL_SYNC_ID)["mode"] == "incremental"
    assert checkpoints.get_run_summary(STATUS_LAST_FULL_INDEX_ID)["mode"] == "full"


def test_checkpoint_worker_status_heartbeat_and_started_at():
    checkpoints, _coll = make_checkpoints()
    assert checkpoints.get_worker_status() is None

    checkpoints.set_worker_status(now=NOW, state="starting", pid=1234, events_processed=0)
    first = checkpoints.get_worker_status()
    assert first["_id"] == "worker_status"
    assert first["kind"] == "worker_status"
    assert first["state"] == "starting"
    assert first["pid"] == 1234
    assert first["started_at"] == NOW.isoformat()
    assert first["heartbeat_at"] == NOW.isoformat()

    later = NOW + timedelta(seconds=10)
    checkpoints.set_worker_status(now=later, state="running", events_processed=3, last_event={"collection": "reviews"})
    second = checkpoints.get_worker_status()
    assert second["started_at"] == NOW.isoformat()  # setOnInsert preserved
    assert second["heartbeat_at"] == later.isoformat()
    assert second["state"] == "running"
    assert second["events_processed"] == 3
    assert second["pid"] == 1234  # untouched field preserved
    assert second["last_event"] == {"collection": "reviews"}
    json.dumps(second)  # dates were serialized


def test_serialize_document_handles_nested_values():
    payload = {"when": NOW, "items": [NOW, "x"], "nested": {"at": NOW}, "plain": 5, "none": None}
    result = serialize_document(payload)
    assert result == {
        "when": NOW.isoformat(),
        "items": [NOW.isoformat(), "x"],
        "nested": {"at": NOW.isoformat()},
        "plain": 5,
        "none": None,
    }
    assert serialize_document(None) is None


# --------------------------------------------------------------------------- #
# Atlas Search index management
# --------------------------------------------------------------------------- #
def atlas_doc(
    status="READY",
    *,
    name=ATLAS_VECTOR_INDEX_NAME,
    type_="vectorSearch",
    definition=None,
    queryable=None,
):
    return {
        "name": name,
        "type": type_,
        "status": status,
        "queryable": status == "READY" if queryable is None else queryable,
        "latestDefinition": copy.deepcopy(
            definition if definition is not None else ATLAS_VECTOR_INDEX_DEFINITION["definition"]
        ),
    }


def test_definition_matches_handles_order_and_detects_differences():
    desired = ATLAS_VECTOR_INDEX_DEFINITION["definition"]
    shuffled = {"fields": list(reversed(copy.deepcopy(desired["fields"])))}
    assert definition_matches(atlas_doc(definition=shuffled)) is True

    wrong_dims = copy.deepcopy(desired)
    wrong_dims["fields"][0]["numDimensions"] = 768
    assert definition_matches(atlas_doc(definition=wrong_dims)) is False

    wrong_similarity = copy.deepcopy(desired)
    wrong_similarity["fields"][0]["similarity"] = "dotProduct"
    assert definition_matches(atlas_doc(definition=wrong_similarity)) is False

    missing_field = copy.deepcopy(desired)
    missing_field["fields"] = missing_field["fields"][:-1]
    assert definition_matches(atlas_doc(definition=missing_field)) is False

    assert definition_matches(atlas_doc(type_="search")) is False
    assert definition_matches(atlas_doc(definition={})) is False


def test_inspect_search_indexes_via_aggregate_and_list_fallback():
    coll = RecordingCollection()
    coll.aggregate_result = [atlas_doc("READY"), {"name": "other", "type": "search", "status": "ready", "latestDefinition": {"mappings": {}}}]
    indexes, method = inspect_search_indexes(coll)
    assert method == "aggregate:$listSearchIndexes"
    assert [entry["name"] for entry in indexes] == [ATLAS_VECTOR_INDEX_NAME, "other"]
    assert indexes[0]["status"] == "READY" and indexes[0]["type"] == "vectorSearch"
    assert indexes[1]["status"] == "READY" and indexes[1]["type"] == "search"

    coll2 = RecordingCollection()
    coll2.aggregate_error = OperationFailure("Unrecognized pipeline stage name: '$listSearchIndexes'", code=40324)

    class Entry:
        document = atlas_doc("BUILDING")

    coll2.list_search_indexes_result = [Entry()]
    indexes, method = inspect_search_indexes(coll2)
    assert method == "listSearchIndexes"
    assert indexes[0]["status"] == "BUILDING"
    assert indexes[0]["type"] == "vectorSearch"

    coll3 = RecordingCollection()
    coll3.aggregate_error = OperationFailure("not authorized", code=13)
    coll3.list_search_indexes_error = OperationFailure("not authorized", code=13)
    with pytest.raises(AtlasIndexError) as excinfo:
        inspect_search_indexes(coll3)
    message = str(excinfo.value)
    assert "permissions" in message and "Atlas UI" in message and "not authorized" in message


def make_inspect_sequence(docs_or_exc):
    """Return an inspect callable that pops the next canned result per call."""
    queue = list(docs_or_exc)

    def inspect(_collection):
        if not queue:
            raise AssertionError("inspect called more times than expected")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return copy.deepcopy(item), "fake-inspect"

    return inspect


def test_ensure_index_creates_when_absent_and_waits_for_ready():
    coll = RecordingCollection()
    delays: list[float] = []
    inspect = make_inspect_sequence(
        [
            [],
            [atlas_doc("PENDING")],
            [atlas_doc("READY")],
        ]
    )
    report = ensure_vector_search_index(
        coll,
        wait_ready=True,
        poll_interval=0.25,
        sleep=delays.append,
        inspect=inspect,
    )
    assert report["action"] == "created"
    assert report["created"] is True and report["dropped"] is False and report["recreated"] is False
    assert report["status"] == "READY" and report["queryable"] is True
    assert report["inspection_method"] == "fake-inspect"
    assert coll.create_search_indexes_calls == [[ATLAS_VECTOR_INDEX_DEFINITION]]
    assert coll.create_search_index_calls == []
    assert coll.drop_search_index_calls == []
    assert delays == [0.25]
    assert report["definition"]["fields"][0] == {
        "type": "vector",
        "path": "embedding",
        "numDimensions": 384,
        "similarity": "cosine",
    }


def test_ensure_index_unchanged_when_matching_and_no_recreate_flag():
    coll = RecordingCollection()
    inspect = make_inspect_sequence([[atlas_doc("READY")]])
    delays: list[float] = []
    report = ensure_vector_search_index(coll, sleep=delays.append, inspect=inspect)
    assert report["action"] == "unchanged"
    assert report["status"] == "READY" and report["queryable"] is True
    assert coll.create_search_indexes_calls == []
    assert coll.drop_search_index_calls == []
    assert delays == []


def test_ensure_index_unchanged_building_waits_unless_no_wait():
    coll = RecordingCollection()
    inspect = make_inspect_sequence([[atlas_doc("BUILDING")], [atlas_doc("READY")]])
    delays: list[float] = []
    report = ensure_vector_search_index(coll, poll_interval=0.5, sleep=delays.append, inspect=inspect)
    assert report["action"] == "unchanged" and report["status"] == "READY"
    assert delays == [0.5]

    coll2 = RecordingCollection()
    inspect2 = make_inspect_sequence([[atlas_doc("BUILDING")]])
    delays2: list[float] = []
    report2 = ensure_vector_search_index(
        coll2, wait_ready=False, sleep=delays2.append, inspect=inspect2
    )
    assert report2["action"] == "unchanged" and report2["status"] == "BUILDING"
    assert delays2 == []


def test_ensure_index_refuses_mismatched_definition_without_recreate():
    wrong = copy.deepcopy(ATLAS_VECTOR_INDEX_DEFINITION["definition"])
    wrong["fields"][0]["numDimensions"] = 768
    coll = RecordingCollection()
    inspect = make_inspect_sequence([[atlas_doc(definition=wrong)]])
    with pytest.raises(AtlasIndexMismatchError) as excinfo:
        ensure_vector_search_index(coll, inspect=inspect)
    message = str(excinfo.value)
    assert "768" in message and "384" in message and "--recreate" in message
    assert coll.create_search_indexes_calls == []
    assert coll.drop_search_index_calls == []


def test_ensure_index_recreates_mismatched_or_matching_when_requested():
    wrong = copy.deepcopy(ATLAS_VECTOR_INDEX_DEFINITION["definition"])
    wrong["fields"][0]["numDimensions"] = 768
    coll = RecordingCollection()
    delays: list[float] = []
    inspect = make_inspect_sequence(
        [
            [atlas_doc(definition=wrong)],
            [],  # absent after drop
            [atlas_doc("PENDING")],
            [atlas_doc("READY")],
        ]
    )
    report = ensure_vector_search_index(
        coll, recreate=True, poll_interval=0.1, sleep=delays.append, inspect=inspect
    )
    assert report["action"] == "recreated"
    assert report["dropped"] is True and report["created"] is True and report["recreated"] is True
    assert report["status"] == "READY"
    assert coll.drop_search_index_calls == [ATLAS_VECTOR_INDEX_NAME]
    assert len(coll.create_search_indexes_calls) == 1
    assert delays == [0.1]

    # Explicit --recreate on an already-matching index also rebuilds it.
    coll2 = RecordingCollection()
    inspect2 = make_inspect_sequence([[atlas_doc("READY")], [], [atlas_doc("READY")]])
    report2 = ensure_vector_search_index(
        coll2, recreate=True, sleep=lambda _s: None, inspect=inspect2
    )
    assert report2["action"] == "recreated" and report2["recreated"] is True
    assert coll2.drop_search_index_calls == [ATLAS_VECTOR_INDEX_NAME]
    assert len(coll2.create_search_indexes_calls) == 1


def test_ensure_index_create_failure_and_failed_or_timeout_status():
    coll = RecordingCollection()
    coll.create_search_index_error = OperationFailure("not authorized", code=13)
    inspect = make_inspect_sequence([[]])
    with pytest.raises(AtlasIndexError) as excinfo:
        ensure_vector_search_index(coll, inspect=inspect)
    assert "permissions" in str(excinfo.value) and "not authorized" in str(excinfo.value)

    coll_failed = RecordingCollection()
    inspect_failed = make_inspect_sequence([[], [atlas_doc("FAILED")]])
    with pytest.raises(AtlasIndexError, match="FAILED"):
        ensure_vector_search_index(coll_failed, sleep=lambda _s: None, inspect=inspect_failed)

    coll_slow = RecordingCollection()
    calls = {"n": 0}

    def always_pending(_collection):
        calls["n"] += 1
        return [atlas_doc("PENDING")], "fake-inspect"

    with pytest.raises(AtlasIndexTimeoutError, match="did not become READY"):
        ensure_vector_search_index(
            coll_slow,
            timeout_seconds=0.05,
            poll_interval=0.01,
            sleep=lambda _s: None,
            inspect=always_pending,
        )
    assert calls["n"] >= 1


def test_ensure_index_uses_single_create_fallback_when_create_search_indexes_missing():
    class LegacyCollection:
        def __init__(self):
            self.created = []
            self.dropped = []

        def create_search_index(self, model):
            self.created.append(model)
            return model["name"]

        def drop_search_index(self, name):
            self.dropped.append(name)

    coll = LegacyCollection()
    inspect = make_inspect_sequence([[], [atlas_doc("READY")]])
    report = ensure_vector_search_index(coll, inspect=inspect, sleep=lambda _s: None)
    assert report["action"] == "created" and report["status"] == "READY"
    assert coll.created == [ATLAS_VECTOR_INDEX_DEFINITION]


def test_atlas_index_overview_reports_target_and_other_indexes():
    target = atlas_doc("READY")
    other = atlas_doc("READY", name="other_index", type_="search", definition={"mappings": {}})
    inspect = make_inspect_sequence([[other, target]])
    overview = atlas_index_overview(object(), inspect=inspect)
    assert overview["name"] == ATLAS_VECTOR_INDEX_NAME
    assert overview["present"] is True and overview["status"] == "READY"
    assert overview["queryable"] is True and overview["definition_matches"] is True
    assert overview["other_search_indexes"] == [{"name": "other_index", "type": "search", "status": "READY"}]

    inspect_missing = make_inspect_sequence([[]])
    missing = atlas_index_overview(object(), inspect=inspect_missing)
    assert missing["present"] is False and missing["status"] == "MISSING"
    assert "definition_matches" not in missing


# --------------------------------------------------------------------------- #
# StatusService
# --------------------------------------------------------------------------- #
def make_status_service(*, inspector=None):
    store = FakeVectorStore()
    store.docs = {
        "menu_item:item-1:0": {"source_type": "menu_item", "embedding": empty_vector(), "metadata": {"is_active": True}},
        "restaurant_description:branch-2:0": {"source_type": "restaurant_description", "embedding": empty_vector(), "metadata": {"is_active": False}},
    }
    db = RecordingDatabase()
    checkpoints = CheckpointStore(db)
    checkpoints.save_resume_token({"_data": "secret-token-value"}, event={"collection": "reviews", "operation_type": "insert"}, now=NOW)
    checkpoints.save_run_summary(STATUS_LAST_FULL_INDEX_ID, {"mode": "full", "status": "success", "run_id": "r1"})
    checkpoints.set_worker_status(now=NOW, state="running", pid=42, events_processed=1)
    inspector = inspector or (lambda _collection: {"name": ATLAS_VECTOR_INDEX_NAME, "present": True, "status": "READY"})
    service = StatusService(store, checkpoints, atlas_index_inspector=inspector)
    return service, store, checkpoints


def test_status_service_aggregates_counts_checkpoints_and_index_overview():
    service, _store, _cp = make_status_service()
    status = service.get_status()

    assert status["vector_db"] == "BMT_Vector"
    assert status["collection"] == "knowledge_chunks"
    assert status["checkpoint_collection"] == "indexer_checkpoints"
    assert status["embedding_model"] == EMBEDDING_MODEL_NAME
    assert status["embedding_dimensions"] == 384
    assert status["vector_counts"] == {
        "total_chunks": 2,
        "by_source_type": {"menu_item": 1, "restaurant_description": 1},
        "by_embedding_dim": {"384": 2},
        "inactive_chunks": 1,
    }
    assert status["checkpoints"]["last_full_index"]["run_id"] == "r1"
    assert status["checkpoints"]["last_incremental_sync"] is None
    assert status["checkpoints"]["change_stream"]["resume_token_saved"] is True
    assert status["checkpoints"]["worker"]["state"] == "running"
    assert status["atlas_vector_index"] == {"name": ATLAS_VECTOR_INDEX_NAME, "present": True, "status": "READY"}

    dumped = json.dumps(status, default=str)
    assert "secret-token-value" not in dumped
    assert "resume_token" not in status["checkpoints"]["change_stream"]


def test_status_service_handles_inspector_failure_without_leaking_uri_and_skip_option():
    def failing_inspector(_collection):
        raise RuntimeError("connection failed for mongodb+srv://alice:hunter2@cluster.example.net/db")

    service, _store, _cp = make_status_service(inspector=failing_inspector)
    status = service.get_status()
    atlas = status["atlas_vector_index"]
    assert atlas["status"] == "UNKNOWN" and atlas["present"] is None
    assert "[redacted-uri]" in atlas["error"]
    assert "hunter2" not in atlas["error"] and "alice" not in atlas["error"]

    called = {"count": 0}

    def counting_inspector(_collection):
        called["count"] += 1
        return {"name": ATLAS_VECTOR_INDEX_NAME}

    service2, _store2, _cp2 = make_status_service(inspector=counting_inspector)
    skipped = service2.get_status(include_atlas_index=False)
    assert skipped["atlas_vector_index"] == {"name": ATLAS_VECTOR_INDEX_NAME, "skipped": True}
    assert called["count"] == 0


def test_status_service_survives_count_failures():
    class BrokenStore:
        collection_name = "knowledge_chunks"
        collection = None

        def count_all(self):
            raise RuntimeError("mongo down")

    checkpoints = CheckpointStore(RecordingDatabase())
    service = StatusService(BrokenStore(), checkpoints, atlas_index_inspector=lambda _c: {"name": ATLAS_VECTOR_INDEX_NAME})
    status = service.get_status()
    assert status["vector_counts"] == {}
    assert "vector_counts_error" in status and "mongo down" in status["vector_counts_error"]
    assert status["checkpoints"]["last_full_index"] is None


# --------------------------------------------------------------------------- #
# FastAPI endpoints (dependency overrides, no MongoDB / model needed)
# --------------------------------------------------------------------------- #
class StubSearchService:
    def __init__(self, results=None, error: BaseException | None = None):
        self.results = results or []
        self.error = error
        self.calls: list[dict] = []

    def search(self, query, **kwargs):
        self.calls.append({"query": query, **kwargs})
        if self.error is not None:
            raise self.error
        return list(self.results)


class StubStatusService:
    def __init__(self, status=None, error: BaseException | None = None):
        self.status = status or {"vector_db": "BMT_Vector", "vector_counts": {"total_chunks": 0}}
        self.error = error
        self.calls: list[dict] = []

    def get_status(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.status


@pytest.fixture()
def api_search():
    stub = StubSearchService()
    app.dependency_overrides[get_search_service] = lambda: stub
    try:
        with TestClient(app) as client:
            yield client, stub
    finally:
        app.dependency_overrides.clear()


SAMPLE_RESULT = {
    "chunk_id": "menu_item:item-1:0",
    "score": 0.876543,
    "restaurant_id": "branch-1",
    "source_type": "menu_item",
    "source_id": "item-1",
    "chunk_index": 0,
    "text": "Paneer Butter Masala is served at Spice Garden in Jaipur.",
    "metadata": {"city": "Jaipur", "cuisine": ["Indian"], "is_active": True},
}


def test_health_endpoint_reports_pinned_configuration_without_dependencies():
    def boom():
        raise AssertionError("health must not resolve Mongo dependencies")

    app.dependency_overrides[get_search_service] = boom
    app.dependency_overrides[get_status_service] = boom
    try:
        with TestClient(app) as client:
            response = client.get("/health")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "bookmytable-vector-search",
        "vector_db": "BMT_Vector",
        "collection": "knowledge_chunks",
        "embedding_model": EMBEDDING_MODEL_NAME,
        "embedding_dimensions": 384,
    }


def test_semantic_search_endpoint_passes_all_parameters(api_search):
    client, stub = api_search
    stub.results = [SAMPLE_RESULT]
    response = client.post(
        "/search/semantic",
        json={
            "query": "  creamy curry  ",
            "limit": 3,
            "restaurant_id": "branch-1",
            "source_type": "menu_item",
            "city": "Jaipur",
            "cuisine": "Indian",
            "active_only": False,
            "num_candidates": 30,
            "min_score": 0.2,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body == {"query": "creamy curry", "count": 1, "results": [SAMPLE_RESULT]}
    assert stub.calls == [
        {
            "query": "creamy curry",
            "limit": 3,
            "restaurant_id": "branch-1",
            "source_type": "menu_item",
            "city": "Jaipur",
            "cuisine": "Indian",
            "active_only": False,
            "num_candidates": 30,
            "min_score": 0.2,
        }
    ]


def test_semantic_search_endpoint_defaults(api_search):
    client, stub = api_search
    response = client.post("/search/semantic", json={"query": "biryani"})
    assert response.status_code == 200
    assert response.json() == {"query": "biryani", "count": 0, "results": []}
    assert stub.calls == [
        {
            "query": "biryani",
            "limit": 5,
            "restaurant_id": None,
            "source_type": None,
            "city": None,
            "cuisine": None,
            "active_only": True,
            "num_candidates": None,
            "min_score": None,
        }
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"query": ""},
        {"query": "   "},
        {"query": "x" * 501},
        {"query": "ok", "limit": 0},
        {"query": "ok", "limit": 21},
        {"query": "ok", "limit": "ten"},
        {"query": "ok", "source_type": "booking"},
        {"query": "ok", "restaurant_id": "bad id!"},
        {"query": "ok", "restaurant_id": "x" * 65},
        {"query": "ok", "num_candidates": 4, "limit": 5},
        {"query": "ok", "num_candidates": 1001},
        {"query": "ok", "min_score": 1.5},
        {"query": "ok", "city": ""},
        {"query": "ok", "cuisine": "x" * 81},
        {"query": "ok", "unexpected": True},
    ],
)
def test_semantic_search_endpoint_rejects_invalid_payloads(api_search, payload):
    client, stub = api_search
    response = client.post("/search/semantic", json=payload)
    assert response.status_code == 422
    assert stub.calls == []


def test_semantic_search_endpoint_maps_service_errors(api_search):
    client, stub = api_search
    stub.error = ValueError("source_type must be one of")
    response = client.post("/search/semantic", json={"query": "ok"})
    assert response.status_code == 422
    assert "source_type" in response.json()["detail"]

    stub.error = SemanticSearchUnavailable("Vector search failed: index missing")
    response = client.post("/search/semantic", json={"query": "ok"})
    assert response.status_code == 503
    assert "temporarily unavailable" in response.json()["detail"]
    assert "index missing" not in response.json()["detail"]  # internals not leaked


def test_semantic_search_endpoint_returns_500_on_unexpected_error():
    stub = StubSearchService(error=RuntimeError("unexpected bug"))
    app.dependency_overrides[get_search_service] = lambda: stub
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post("/search/semantic", json={"query": "ok"})
        assert response.status_code == 500
    finally:
        app.dependency_overrides.clear()


def test_vector_status_endpoint_returns_service_status_and_honors_flag():
    stub = StubStatusService()
    app.dependency_overrides[get_status_service] = lambda: stub
    try:
        with TestClient(app) as client:
            response = client.get("/vector/status")
            assert response.status_code == 200
            assert response.json() == stub.status
            assert stub.calls == [{"include_atlas_index": True}]

            response2 = client.get("/vector/status?include_atlas_index=false")
            assert response2.status_code == 200
            assert stub.calls[-1] == {"include_atlas_index": False}
    finally:
        app.dependency_overrides.clear()


def test_vector_status_endpoint_maps_failures_to_503():
    stub = StubStatusService(error=RuntimeError("db unreachable: mongodb+srv://u:p@host/db"))
    app.dependency_overrides[get_status_service] = lambda: stub
    try:
        with TestClient(app) as client:
            response = client.get("/vector/status")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert "mongodb+srv" not in response.text
    assert "unavailable" in response.json()["detail"]
