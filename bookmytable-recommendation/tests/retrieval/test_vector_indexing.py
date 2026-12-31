"""Unit tests for the indexing pipeline (full reconcile, incremental and per-event)."""
from __future__ import annotations

import copy

import numpy as np
import pytest

from vector.chunks import content_hash
from vector.checkpoint import CheckpointStore
from vector.constants import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    FORBIDDEN_SOURCE_COLLECTIONS,
    SOURCE_COLLECTION_MENU_CATEGORIES,
    SOURCE_COLLECTION_MENU_ITEMS,
    SOURCE_COLLECTION_RESTAURANTS,
    SOURCE_COLLECTION_REVIEWS,
    STATUS_LAST_FULL_INDEX_ID,
    STATUS_LAST_INCREMENTAL_SYNC_ID,
    WATCHED_COLLECTIONS,
)
from vector.indexer import IndexingError, IndexingPipeline, decide_action
from vector.vector_store import VectorStoreError, build_vector_document
from vector_fakes import (
    FakeEmbedder,
    FakeVectorStore,
    RecordingDatabase,
    SAMPLE_EXPECTED_CHUNKS,
    make_repo,
    sample_source_data,
)

REST_B1 = "restaurant_description:branch-1:0"
REST_B2 = "restaurant_description:branch-2:0"
CAT1 = "menu_category:cat-1:0"
CAT2 = "menu_category:cat-2:0"
ITEM1 = "menu_item:item-1:0"
ITEM2 = "menu_item:item-2:0"
ITEM3 = "menu_item:item-3:0"
REV1 = "review:review-1:0"


def make_pipeline(
    *,
    data=None,
    embedder=None,
    store=None,
    embed_retries: int = 0,
    embedding_batch_size: int = 32,
    batch_size: int = 32,
    retry_base_seconds: float = 0.5,
    sleep=None,
):
    repo = make_repo(data)
    store = store or FakeVectorStore()
    embedder = embedder or FakeEmbedder()
    db = RecordingDatabase()
    checkpoints = CheckpointStore(db)
    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    pipeline = IndexingPipeline(
        repo,
        store,
        embedder,
        checkpoints,
        batch_size=batch_size,
        embedding_batch_size=embedding_batch_size,
        embed_retries=embed_retries,
        retry_base_seconds=retry_base_seconds,
        **kwargs,
    )
    return pipeline, repo, store, embedder, checkpoints, db


def norm(vector) -> float:
    return float(np.linalg.norm(np.asarray(vector, dtype=np.float64)))


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_decide_action_variants():
    chunk = {"_id": "x", "content_hash": "h1", "embedding_model": "m", "restaurant_id": "r", "metadata": {"a": 1}, "source_updated_at": "t1"}
    base_state = {"content_hash": "h1", "embedding_model": "m", "embedding_dim": EMBEDDING_DIMENSIONS, "restaurant_id": "r", "metadata": {"a": 1}, "source_updated_at": "t1"}
    assert decide_action(chunk, None) == "embed"
    assert decide_action(chunk, base_state) == "unchanged"
    assert decide_action(chunk, base_state, force_reembed=True) == "embed"
    assert decide_action(chunk, {**base_state, "content_hash": "h2"}) == "embed"
    assert decide_action(chunk, {**base_state, "embedding_model": "other"}) == "embed"
    assert decide_action(chunk, {**base_state, "embedding_dim": 128}) == "embed"
    assert decide_action(chunk, {**base_state, "embedding_dim": 0}) == "embed"
    assert decide_action(chunk, {**base_state, "metadata": {"a": 2}}) == "metadata_update"
    assert decide_action(chunk, {**base_state, "source_updated_at": "t2"}) == "metadata_update"
    assert decide_action(chunk, {**base_state, "restaurant_id": "r2"}) == "metadata_update"


def test_build_vector_document_validates_dimensions():
    chunk = {"_id": "menu_item:i1:0", "embedding_model": EMBEDDING_MODEL_NAME}
    vector = [0.0] * (EMBEDDING_DIMENSIONS - 1) + [1.0]
    doc = build_vector_document(chunk, vector)
    assert doc["_id"] == "menu_item:i1:0"
    assert doc["chunk_id"] == "menu_item:i1:0"
    assert doc["embedding_dim"] == EMBEDDING_DIMENSIONS
    assert len(doc["embedding"]) == EMBEDDING_DIMENSIONS
    assert all(isinstance(value, float) for value in doc["embedding"])
    assert doc["embedding_model"] == EMBEDDING_MODEL_NAME
    assert doc["indexed_at"] is not None and doc["updated_at"] is not None
    with pytest.raises(VectorStoreError):
        build_vector_document(chunk, vector[:128])


# --------------------------------------------------------------------------- #
# Full reconcile
# --------------------------------------------------------------------------- #
def test_first_full_index_writes_all_chunks_with_embeddings_and_summary():
    pipeline, repo, store, embedder, checkpoints, _db = make_pipeline()
    summary = pipeline.run_full_index()

    assert summary["mode"] == "full"
    assert summary["status"] == "success"
    assert summary["expected_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["new_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["changed_chunks"] == 0
    assert summary["embedded_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["metadata_updated_chunks"] == 0
    assert summary["unchanged_chunks"] == 0
    assert summary["deleted_chunks"] == 0
    assert summary["failed_chunks"] == 0
    assert summary["errors"] == []
    assert summary["embedding_batches"] == 1
    assert summary["vector_count_after"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["sources"] == {
        "branches": 2,
        "branches_active": 1,
        "branches_with_city": 2,
        "branches_with_cuisine": 2,
        "categories": 2,
        "menu_items": 3,
        "reviews": 2,
        "reviews_published": 1,
        "reviews_indexed": 1,
    }
    assert summary["skipped"] == {
        "categories_missing_parent": 0,
        "items_missing_parent": 0,
        "reviews_missing_parent": 0,
        "reviews_unpublished": 1,
        "reviews_empty": 0,
    }

    assert set(store.docs) == {
        REST_B1,
        REST_B2,
        CAT1,
        CAT2,
        ITEM1,
        ITEM2,
        ITEM3,
        REV1,
    }
    for chunk_id, doc in store.docs.items():
        assert doc["chunk_id"] == chunk_id
        assert len(doc["embedding"]) == EMBEDDING_DIMENSIONS
        assert doc["embedding_dim"] == EMBEDDING_DIMENSIONS
        assert abs(norm(doc["embedding"]) - 1.0) < 1e-5
        assert doc["embedding_model"] == EMBEDDING_MODEL_NAME
        assert doc["metadata"]["embedding_model"] == EMBEDDING_MODEL_NAME
        assert doc["content_hash"] == content_hash(doc["text"])
        assert doc["indexed_at"] is not None

    # Only the whitelisted source collections were touched.
    assert repo.accessed == set(WATCHED_COLLECTIONS)
    assert not (repo.accessed & set(FORBIDDEN_SOURCE_COLLECTIONS))
    assert store.schema_ensured is True

    # Embedding texts pass through the builder; price/PII never sent for embedding.
    embedded_texts = [text for batch in embedder.passage_calls for text in batch]
    assert len(embedded_texts) == SAMPLE_EXPECTED_CHUNKS
    assert all("499" not in text and "user-secret" not in text and "booking-secret" not in text for text in embedded_texts)

    # Summary persisted under the pinned key.
    saved = checkpoints.get_run_summary(STATUS_LAST_FULL_INDEX_ID)
    assert saved["run_id"] == summary["run_id"]
    assert saved["status"] == "success"
    assert saved["embedded_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert checkpoints.get_run_summary(STATUS_LAST_INCREMENTAL_SYNC_ID) is None

    # Inactive content is stored with is_active=false (filtered out by default search).
    assert store.docs[REST_B2]["metadata"]["is_active"] is False
    assert store.docs[CAT2]["metadata"]["is_active"] is False
    assert store.docs[ITEM3]["metadata"]["is_active"] is False
    assert store.docs[REST_B1]["metadata"]["is_active"] is True


def test_second_full_index_is_a_no_op():
    pipeline, _repo, store, embedder, _cp, _db = make_pipeline()
    first = pipeline.run_full_index()
    snapshot = copy.deepcopy(store.docs)
    calls_before = embedder.embed_calls
    replaces_before = store.replace_calls

    second = pipeline.run_full_index()

    assert second["status"] == "success"
    assert second["expected_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert second["new_chunks"] == 0
    assert second["changed_chunks"] == 0
    assert second["embedded_chunks"] == 0
    assert second["metadata_updated_chunks"] == 0
    assert second["unchanged_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert second["deleted_chunks"] == 0
    assert second["failed_chunks"] == 0
    assert second["embedding_batches"] == 0
    assert second["run_id"] != first["run_id"]
    assert embedder.embed_calls == calls_before
    assert store.replace_calls == replaces_before
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS
    # Stored documents (including timestamps) are untouched.
    assert store.docs == snapshot


def test_incremental_sync_alias_uses_same_diff_and_records_own_summary():
    pipeline, _repo, store, embedder, checkpoints, _db = make_pipeline()
    pipeline.run_full_index()
    calls_before = embedder.embed_calls

    summary = pipeline.run_incremental_sync()

    assert summary["mode"] == "incremental"
    assert summary["embedded_chunks"] == 0
    assert summary["unchanged_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert embedder.embed_calls == calls_before
    assert checkpoints.get_run_summary(STATUS_LAST_INCREMENTAL_SYNC_ID)["mode"] == "incremental"
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS


def test_metadata_only_update_does_not_call_embedder():
    pipeline, repo, store, embedder, _cp, _db = make_pipeline()
    pipeline.run_full_index()
    before = copy.deepcopy(store.docs)
    calls_before = embedder.embed_calls
    replaces_before = store.replace_calls

    repo.categories["cat-1"]["isActive"] = False
    summary = pipeline.run_full_index()

    assert summary["status"] == "success"
    assert summary["embedded_chunks"] == 0
    assert summary["new_chunks"] == 0
    assert summary["changed_chunks"] == 0
    assert summary["metadata_updated_chunks"] == 3  # cat-1 + its two items inherit is_active
    assert summary["unchanged_chunks"] == 5
    assert summary["embedding_batches"] == 0
    assert embedder.embed_calls == calls_before
    assert store.replace_calls == replaces_before  # no ReplaceOne, only $set updates

    for chunk_id in (CAT1, ITEM1, ITEM2):
        assert store.docs[chunk_id]["metadata"]["is_active"] is False
        assert store.docs[chunk_id]["embedding"] == before[chunk_id]["embedding"]
        assert store.docs[chunk_id]["indexed_at"] == before[chunk_id]["indexed_at"]
        assert store.docs[chunk_id]["updated_at"] >= before[chunk_id]["updated_at"]
        assert store.docs[chunk_id]["content_hash"] == before[chunk_id]["content_hash"]
    for chunk_id in (REST_B1, REST_B2, CAT2, ITEM3, REV1):
        assert store.docs[chunk_id] == before[chunk_id]

    # Restoring the flag is also metadata-only.
    repo.categories["cat-1"]["isActive"] = True
    restored = pipeline.run_full_index()
    assert restored["embedded_chunks"] == 0
    assert restored["metadata_updated_chunks"] == 3
    assert store.docs[CAT1]["metadata"]["is_active"] is True
    assert embedder.embed_calls == calls_before


def test_content_change_reembeds_only_affected_chunk():
    pipeline, repo, store, embedder, _cp, _db = make_pipeline()
    pipeline.run_full_index()
    before = copy.deepcopy(store.docs)
    calls_before = embedder.embed_calls

    repo.items["item-1"]["description"] = "Silky cashew and tomato gravy with charred paneer."
    summary = pipeline.run_full_index()

    assert summary["status"] == "success"
    assert summary["embedded_chunks"] == 1
    assert summary["changed_chunks"] == 1
    assert summary["new_chunks"] == 0
    assert summary["metadata_updated_chunks"] == 0
    assert summary["unchanged_chunks"] == SAMPLE_EXPECTED_CHUNKS - 1
    assert embedder.embed_calls == calls_before + 1

    updated = store.docs[ITEM1]
    assert "Silky cashew and tomato gravy" in updated["text"]
    assert updated["content_hash"] != before[ITEM1]["content_hash"]
    assert updated["content_hash"] == content_hash(updated["text"])
    assert updated["embedding"] != before[ITEM1]["embedding"]
    assert updated["indexed_at"] > before[ITEM1]["indexed_at"]
    for chunk_id in set(before) - {ITEM1}:
        assert store.docs[chunk_id] == before[chunk_id]


def test_model_change_and_wrong_embedding_dimension_are_reembedded():
    pipeline, _repo, store, embedder, _cp, _db = make_pipeline()
    pipeline.run_full_index()
    calls_before = embedder.embed_calls

    store.docs[REST_B1]["embedding_model"] = "legacy/other-model"
    summary = pipeline.run_full_index()
    assert summary["embedded_chunks"] == 1
    assert summary["changed_chunks"] == 1
    assert summary["unchanged_chunks"] == SAMPLE_EXPECTED_CHUNKS - 1
    assert store.docs[REST_B1]["embedding_model"] == EMBEDDING_MODEL_NAME
    assert len(store.docs[REST_B1]["embedding"]) == EMBEDDING_DIMENSIONS

    store.docs[ITEM2]["embedding"] = store.docs[ITEM2]["embedding"][:128]
    summary = pipeline.run_full_index()
    assert summary["embedded_chunks"] == 1
    assert summary["changed_chunks"] == 1
    assert len(store.docs[ITEM2]["embedding"]) == EMBEDDING_DIMENSIONS
    assert embedder.embed_calls == calls_before + 2


def test_force_reembed_replaces_all_chunks():
    pipeline, _repo, store, embedder, _cp, _db = make_pipeline()
    pipeline.run_full_index()
    calls_before = embedder.embed_calls

    summary = pipeline.run_full_index(force_reembed=True)

    assert summary["embedded_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["new_chunks"] == 0
    assert summary["changed_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["unchanged_chunks"] == 0
    assert summary["failed_chunks"] == 0
    assert embedder.embed_calls == calls_before + 1
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS


def test_deleted_item_changes_category_and_removes_chunk():
    pipeline, repo, store, _embedder, _cp, _db = make_pipeline()
    pipeline.run_full_index()
    before_cat = store.docs[CAT1]

    del repo.items["item-2"]
    summary = pipeline.run_full_index()

    assert summary["embedded_chunks"] == 1  # category dish list changed
    assert summary["changed_chunks"] == 1
    assert summary["deleted_chunks"] == 1  # item-2 chunk
    assert summary["unchanged_chunks"] == SAMPLE_EXPECTED_CHUNKS - 2
    assert ITEM2 not in store.docs
    assert "Garlic Naan" not in store.docs[CAT1]["text"]
    assert "Paneer Butter Masala" in store.docs[CAT1]["text"]
    assert store.docs[CAT1]["content_hash"] != before_cat["content_hash"]
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS - 1


def test_orphan_documents_are_skipped_safely_and_branch_delete_cleans_children():
    data = sample_source_data()
    data["categories"].append({"_id": "cat-orphan", "name": "Orphan", "branch": "missing-branch", "isActive": True})
    data["items"].append({"_id": "item-orphan", "name": "Lonely Dish", "branch": "missing-branch", "category": "cat-orphan", "isActive": True, "isAvailable": True})
    data["reviews"].append({"_id": "review-orphan", "restaurant": "missing-branch", "review": "Orphan review.", "status": "published"})
    pipeline, repo, store, _embedder, _cp, _db = make_pipeline(data=data)

    summary = pipeline.run_full_index()
    assert summary["status"] == "success"
    assert summary["expected_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["skipped"] == {
        "categories_missing_parent": 1,
        "items_missing_parent": 1,
        "reviews_missing_parent": 1,
        "reviews_unpublished": 1,
        "reviews_empty": 0,
    }
    assert all("orphan" not in chunk_id for chunk_id in store.docs)

    del repo.branches["branch-1"]
    summary = pipeline.run_full_index()

    assert summary["embedded_chunks"] == 0
    assert summary["deleted_chunks"] == 5  # branch-1 + cat-1 + item-1 + item-2 + review-1
    assert summary["unchanged_chunks"] == 3
    assert set(store.docs) == {REST_B2, CAT2, ITEM3}


def test_obsolete_and_extra_chunks_are_removed_on_full_sync():
    pipeline, _repo, store, _embedder, _cp, _db = make_pipeline()
    pipeline.run_full_index()

    store.docs["review:deleted-review:0"] = {
        "_id": "review:deleted-review:0",
        "content_hash": "x",
        "embedding_model": EMBEDDING_MODEL_NAME,
        "metadata": {},
        "source_type": "review",
        "source_id": "deleted-review",
        "restaurant_id": "branch-1",
        "chunk_index": 0,
        "text": "stale",
        "embedding": [0.0] * EMBEDDING_DIMENSIONS,
    }
    store.docs["restaurant_description:branch-1:1"] = {**copy.deepcopy(store.docs[REST_B1]), "_id": "restaurant_description:branch-1:1", "chunk_id": "restaurant_description:branch-1:1", "chunk_index": 1}

    summary = pipeline.run_full_index()

    assert summary["embedded_chunks"] == 0
    assert summary["deleted_chunks"] == 2
    assert summary["unchanged_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert set(store.docs) == {REST_B1, REST_B2, CAT1, CAT2, ITEM1, ITEM2, ITEM3, REV1}


# --------------------------------------------------------------------------- #
# Failure handling
# --------------------------------------------------------------------------- #
def test_embedding_failure_is_partial_and_keeps_previous_vectors():
    embedder = FakeEmbedder(fail_all=True)
    pipeline, repo, store, _e, checkpoints, _db = make_pipeline(embedder=embedder)

    first = pipeline.run_full_index()
    assert first["status"] == "partial"
    assert first["embedded_chunks"] == 0
    assert first["failed_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert first["errors"]
    assert store.docs == {}
    assert checkpoints.get_run_summary(STATUS_LAST_FULL_INDEX_ID)["status"] == "partial"

    embedder.fail_all = False
    recovered = pipeline.run_full_index()
    assert recovered["status"] == "success"
    assert recovered["embedded_chunks"] == SAMPLE_EXPECTED_CHUNKS
    old_snapshot = copy.deepcopy(store.docs)

    repo.items["item-1"]["description"] = "Changed description while embedder is down."
    embedder.fail_all = True
    degraded = pipeline.run_full_index()
    assert degraded["status"] == "partial"
    assert degraded["failed_chunks"] == 1
    assert degraded["unchanged_chunks"] == SAMPLE_EXPECTED_CHUNKS - 1
    assert store.docs[ITEM1] == old_snapshot[ITEM1]  # previous vector preserved
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS

    embedder.fail_all = False
    fixed = pipeline.run_full_index()
    assert fixed["status"] == "success"
    assert fixed["embedded_chunks"] == 1
    assert store.docs[ITEM1]["text"] != old_snapshot[ITEM1]["text"]


def test_embedding_retry_recovers_transient_failure():
    delays: list[float] = []
    embedder = FakeEmbedder(fail_times=1)
    pipeline, _repo, store, _e, _cp, _db = make_pipeline(
        embedder=embedder, embed_retries=2, retry_base_seconds=0.5, sleep=delays.append
    )

    summary = pipeline.run_full_index()

    assert summary["status"] == "success"
    assert summary["embedded_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert summary["failed_chunks"] == 0
    assert summary["embedding_batches"] == 1
    assert delays == [0.5]
    assert embedder.embed_calls == 2  # one failure + one success
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS


def test_embedding_retries_exhausted_and_wrong_dimensions_write_nothing():
    delays: list[float] = []
    embedder = FakeEmbedder(fail_all=True)
    pipeline, _repo, store, _e, _cp, _db = make_pipeline(
        embedder=embedder, embed_retries=2, retry_base_seconds=1.0, sleep=delays.append
    )
    summary = pipeline.run_full_index()
    assert summary["status"] == "partial"
    assert summary["failed_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert store.docs == {}
    assert delays == [1.0, 2.0]
    assert embedder.embed_calls == 3


@pytest.mark.parametrize(
    "embedder_kwargs",
    [
        {"dims": 128},
        {"bad_values": True},
        {"zero_vectors": True},
    ],
)
def test_invalid_embeddings_are_rejected(embedder_kwargs):
    embedder = FakeEmbedder(**embedder_kwargs)
    pipeline, _repo, store, _e, _cp, _db = make_pipeline(embedder=embedder)
    summary = pipeline.run_full_index()
    assert summary["status"] == "partial"
    assert summary["embedded_chunks"] == 0
    assert summary["failed_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert any("Embedding" in error or "dimension" in error.lower() or "zero vector" in error.lower() or "NaN" in error for error in summary["errors"])
    assert store.docs == {}


def test_vector_write_failure_reports_partial_and_recovers():
    pipeline, _repo, store, _e, _cp, _db = make_pipeline()
    store.fail_replace = True
    summary = pipeline.run_full_index()
    assert summary["status"] == "partial"
    assert summary["embedded_chunks"] == 0
    assert summary["failed_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert any("Vector write failed" in error for error in summary["errors"])
    assert store.docs == {}

    store.fail_replace = False
    recovered = pipeline.run_full_index()
    assert recovered["status"] == "success"
    assert recovered["embedded_chunks"] == SAMPLE_EXPECTED_CHUNKS
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS


def test_worker_initial_sync_raises_on_failure_but_records_summary():
    embedder = FakeEmbedder(fail_all=True)
    pipeline, _repo, store, _e, checkpoints, _db = make_pipeline(embedder=embedder)

    with pytest.raises(IndexingError) as excinfo:
        pipeline.run_worker_initial_sync()
    assert excinfo.value.summary["status"] == "partial"
    assert store.docs == {}
    saved = checkpoints.get_run_summary(STATUS_LAST_INCREMENTAL_SYNC_ID)
    assert saved["mode"] == "worker_initial_sync"
    assert saved["status"] == "partial"

    embedder.fail_all = False
    recovered = pipeline.run_worker_initial_sync()
    assert recovered["status"] == "success"
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS


# --------------------------------------------------------------------------- #
# Per-event application (Change Stream hook)
# --------------------------------------------------------------------------- #
def indexed_pipeline(**kwargs):
    pipeline, repo, store, embedder, checkpoints, db = make_pipeline(**kwargs)
    pipeline.run_full_index()
    embedder.passage_calls.clear()
    embedder.encode_calls = 0
    return pipeline, repo, store, embedder, checkpoints, db


def test_apply_change_menu_item_insert_update_delete():
    pipeline, repo, store, embedder, _cp, _db = indexed_pipeline()

    repo.items["item-4"] = {
        "_id": "item-4",
        "name": "Dal Makhani",
        "description": "Slow-cooked black lentils with butter.",
        "foodType": "veg",
        "branch": "branch-1",
        "category": "cat-1",
        "price": 349,
        "isActive": True,
        "isAvailable": True,
    }
    inserted = pipeline.apply_change(SOURCE_COLLECTION_MENU_ITEMS, "insert", "item-4")
    assert inserted["embedded_chunks"] == 2  # new item chunk + category chunk (dish list)
    assert inserted["new_chunks"] == 1
    assert inserted["changed_chunks"] == 1
    assert inserted["deleted_chunks"] == 0
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS + 1
    assert "Dal Makhani" in store.docs["menu_item:item-4:0"]["text"]
    assert "Dal Makhani" in store.docs[CAT1]["text"]
    assert "349" not in store.docs["menu_item:item-4:0"]["text"]

    # Idempotent replay.
    replayed = pipeline.apply_change(SOURCE_COLLECTION_MENU_ITEMS, "insert", "item-4")
    assert replayed["embedded_chunks"] == 0
    assert replayed["unchanged_chunks"] == 2
    assert embedder.encode_calls == 1

    # Description-only update: only the item chunk changes (category lists names only).
    repo.items["item-4"]["description"] = "Creamy black lentils simmered overnight."
    updated = pipeline.apply_change(SOURCE_COLLECTION_MENU_ITEMS, "update", "item-4")
    assert updated["embedded_chunks"] == 1
    assert updated["changed_chunks"] == 1
    assert updated["unchanged_chunks"] == 1
    assert "simmered overnight" in store.docs["menu_item:item-4:0"]["text"]

    # Hard delete: item chunk removed, category chunk refreshed.
    del repo.items["item-4"]
    deleted = pipeline.apply_change(SOURCE_COLLECTION_MENU_ITEMS, "delete", "item-4")
    assert deleted["deleted_chunks"] == 1
    assert deleted["embedded_chunks"] == 1  # category without Dal Makhani
    assert "menu_item:item-4:0" not in store.docs
    assert "Dal Makhani" not in store.docs[CAT1]["text"]
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS

    # Replaying the delete is a pure no-op: the item chunk is gone, so no
    # category is re-derived, and nothing is embedded or deleted.
    nothing = pipeline.apply_change(SOURCE_COLLECTION_MENU_ITEMS, "delete", "item-4")
    assert nothing["embedded_chunks"] == 0
    assert nothing["deleted_chunks"] == 0
    assert nothing["metadata_updated_chunks"] == 0
    assert nothing["unchanged_chunks"] == 0
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS


def test_apply_change_item_moved_between_categories_refreshes_old_and_new():
    pipeline, repo, store, _embedder, _cp, _db = indexed_pipeline()
    repo.categories["cat-3"] = {"_id": "cat-3", "name": "Chef Specials", "description": "Limited dishes.", "branch": "branch-1", "isActive": True}

    created = pipeline.apply_change(SOURCE_COLLECTION_MENU_CATEGORIES, "insert", "cat-3")
    assert created["embedded_chunks"] == 1
    assert created["new_chunks"] == 1
    cat3 = "menu_category:cat-3:0"
    assert "Chef Specials" in store.docs[cat3]["text"]

    # Move item-2 from cat-1 to cat-3.
    repo.items["item-2"]["category"] = "cat-3"
    moved = pipeline.apply_change(SOURCE_COLLECTION_MENU_ITEMS, "replace", "item-2")

    assert moved["embedded_chunks"] == 3  # item-2 + old category cat-1 + new category cat-3
    assert moved["changed_chunks"] == 3
    assert store.docs[ITEM2]["metadata"]["category_id"] == "cat-3"
    assert store.docs[ITEM2]["metadata"]["category_name"] == "Chef Specials"
    assert "Chef Specials" in store.docs[ITEM2]["text"]
    assert "Garlic Naan" not in store.docs[CAT1]["text"]
    assert "Paneer Butter Masala" in store.docs[CAT1]["text"]
    assert "Garlic Naan" in store.docs[cat3]["text"]
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS + 1


def test_apply_change_category_deactivate_is_metadata_only_and_delete_reindexes_items():
    pipeline, repo, store, embedder, _cp, _db = indexed_pipeline()

    repo.categories["cat-1"]["isActive"] = False
    deactivated = pipeline.apply_change(SOURCE_COLLECTION_MENU_CATEGORIES, "update", "cat-1")
    assert deactivated["embedded_chunks"] == 0
    assert deactivated["metadata_updated_chunks"] == 3  # cat-1 + item-1 + item-2
    assert embedder.encode_calls == 0
    for chunk_id in (CAT1, ITEM1, ITEM2):
        assert store.docs[chunk_id]["metadata"]["is_active"] is False
    assert store.docs[REST_B1]["metadata"]["is_active"] is True

    repo.categories["cat-1"]["isActive"] = True
    reactivated = pipeline.apply_change(SOURCE_COLLECTION_MENU_CATEGORIES, "update", "cat-1")
    assert reactivated["embedded_chunks"] == 0
    assert reactivated["metadata_updated_chunks"] == 3

    # Rename: category chunk + both item chunks change text.
    repo.categories["cat-1"]["name"] = "Signature Mains"
    renamed = pipeline.apply_change(SOURCE_COLLECTION_MENU_CATEGORIES, "update", "cat-1")
    assert renamed["embedded_chunks"] == 3
    assert store.docs[CAT1]["metadata"]["category_name"] == "Signature Mains"
    assert "Signature Mains" in store.docs[ITEM1]["text"]
    assert store.docs[ITEM1]["metadata"]["category_name"] == "Signature Mains"

    # Hard delete of the category: items remain but lose the category context.
    del repo.categories["cat-1"]
    deleted = pipeline.apply_change(SOURCE_COLLECTION_MENU_CATEGORIES, "delete", "cat-1")
    assert CAT1 not in store.docs
    assert deleted["deleted_chunks"] == 1
    assert deleted["embedded_chunks"] == 2  # items rebuilt without category
    for chunk_id in (ITEM1, ITEM2):
        assert "Menu section:" not in store.docs[chunk_id]["text"]
        assert "category_id" not in store.docs[chunk_id]["metadata"]
        assert "category_name" not in store.docs[chunk_id]["metadata"]
        assert store.docs[chunk_id]["metadata"]["is_active"] is True
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS - 1

    replay = pipeline.apply_change(SOURCE_COLLECTION_MENU_CATEGORIES, "delete", "cat-1")
    assert replay["embedded_chunks"] == 0
    assert replay["deleted_chunks"] == 0
    assert replay["unchanged_chunks"] == 2


def test_apply_change_branch_update_metadata_text_and_delete():
    pipeline, repo, store, embedder, _cp, _db = indexed_pipeline()
    b2_snapshot = copy.deepcopy(store.docs[REST_B2])

    # Status change: no text changes anywhere, only metadata (is_active/status) for branch + children.
    repo.branches["branch-1"]["status"] = "suspended"
    suspended = pipeline.apply_change(SOURCE_COLLECTION_RESTAURANTS, "update", "branch-1")
    assert suspended["embedded_chunks"] == 0
    assert suspended["metadata_updated_chunks"] == 5  # branch + category + 2 items + review
    assert embedder.encode_calls == 0
    for chunk_id in (REST_B1, CAT1, ITEM1, ITEM2, REV1):
        assert store.docs[chunk_id]["metadata"]["is_active"] is False
    assert store.docs[REST_B2] == b2_snapshot

    repo.branches["branch-1"]["status"] = "approved"
    restored = pipeline.apply_change(SOURCE_COLLECTION_RESTAURANTS, "update", "branch-1")
    assert restored["embedded_chunks"] == 0
    assert restored["metadata_updated_chunks"] == 5
    assert store.docs[ITEM1]["metadata"]["is_active"] is True

    # Cuisine change: branch + category + items embed cuisine in their text
    # (re-embed 4); the review text does not mention cuisines, so its chunk is
    # refreshed via metadata-only update (no re-embedding).
    repo.branches["branch-1"]["cuisines"] = ["Indian", "Rajasthani"]
    cuisine_changed = pipeline.apply_change(SOURCE_COLLECTION_RESTAURANTS, "replace", "branch-1")
    assert cuisine_changed["embedded_chunks"] == 4
    assert cuisine_changed["metadata_updated_chunks"] == 1
    assert cuisine_changed["unchanged_chunks"] == 0
    for chunk_id in (REST_B1, CAT1, ITEM1, ITEM2):
        assert "Rajasthani" in store.docs[chunk_id]["text"]
    for chunk_id in (REST_B1, CAT1, ITEM1, ITEM2, REV1):
        assert store.docs[chunk_id]["metadata"]["cuisine"] == ["Indian", "Rajasthani"]
        assert store.docs[chunk_id]["metadata"]["city"] == "Jaipur"
    assert "Rajasthani" not in store.docs[REV1]["text"]
    assert store.docs[REV1]["metadata"]["is_active"] is True

    # Hard delete: branch + all children removed from the vector collection.
    del repo.branches["branch-1"]
    deleted = pipeline.apply_change(SOURCE_COLLECTION_RESTAURANTS, "delete", "branch-1")
    assert deleted["deleted_chunks"] == 5
    assert deleted["embedded_chunks"] == 0
    assert set(store.docs) == {REST_B2, CAT2, ITEM3}
    assert store.docs[REST_B2] == b2_snapshot

    replay = pipeline.apply_change(SOURCE_COLLECTION_RESTAURANTS, "delete", "branch-1")
    assert replay["deleted_chunks"] == 0
    assert replay["embedded_chunks"] == 0


def test_apply_change_branch_reconcile_removes_chunk_of_unpublished_review():
    pipeline, repo, store, _embedder, _cp, _db = indexed_pipeline()
    assert REV1 in store.docs
    assert "review:review-2:0" not in store.docs  # pending review was never indexed

    # Simulate a review that is no longer published (e.g. the per-review event was
    # missed/replayed out of order). A branch reconciliation must still remove the
    # stale chunk and leave the rest of the branch + other branches intact.
    repo.reviews["review-1"]["status"] = "pending"
    stats = pipeline.apply_change(SOURCE_COLLECTION_RESTAURANTS, "update", "branch-1")

    assert REV1 not in store.docs
    assert "review:review-2:0" not in store.docs
    assert stats["deleted_chunks"] == 1
    assert stats["embedded_chunks"] == 0
    assert {REST_B2, CAT2, ITEM3}.issubset(store.docs)


def test_apply_change_review_lifecycle_and_orphan_branch():
    pipeline, repo, store, embedder, _cp, _db = indexed_pipeline()

    repo.reviews["review-3"] = {
        "_id": "review-3",
        "restaurant": "branch-1",
        "user": "private-user",
        "review": "Lovely evening, the naan was fresh.",
        "overallRating": 5,
        "status": "published",
    }
    inserted = pipeline.apply_change(SOURCE_COLLECTION_REVIEWS, "insert", "review-3")
    assert inserted["embedded_chunks"] == 1
    assert inserted["new_chunks"] == 1
    rev3 = "review:review-3:0"
    assert "fresh" in store.docs[rev3]["text"]
    assert "private-user" not in store.docs[rev3]["text"]

    edited = pipeline.apply_change(SOURCE_COLLECTION_REVIEWS, "update", "review-3")
    assert edited["unchanged_chunks"] == 1
    assert edited["embedded_chunks"] == 0

    repo.reviews["review-3"]["review"] = "Updated: even better service this time."
    changed = pipeline.apply_change(SOURCE_COLLECTION_REVIEWS, "update", "review-3")
    assert changed["embedded_chunks"] == 1
    assert changed["changed_chunks"] == 1
    assert "even better service" in store.docs[rev3]["text"]

    repo.reviews["review-3"]["status"] = "pending"
    unpublished = pipeline.apply_change(SOURCE_COLLECTION_REVIEWS, "update", "review-3")
    assert unpublished["embedded_chunks"] == 0
    assert unpublished["deleted_chunks"] == 1
    assert rev3 not in store.docs

    repo.reviews["review-3"]["status"] = "published"
    republished = pipeline.apply_change(SOURCE_COLLECTION_REVIEWS, "update", "review-3")
    assert republished["embedded_chunks"] == 1
    assert republished["new_chunks"] == 1
    assert rev3 in store.docs

    del repo.reviews["review-3"]
    removed = pipeline.apply_change(SOURCE_COLLECTION_REVIEWS, "delete", "review-3")
    assert removed["deleted_chunks"] == 1
    assert rev3 not in store.docs
    assert len(store.docs) == SAMPLE_EXPECTED_CHUNKS

    repo.reviews["review-orphan"] = {
        "_id": "review-orphan",
        "restaurant": "missing-branch",
        "review": "Orphan text.",
        "status": "published",
    }
    orphan = pipeline.apply_change(SOURCE_COLLECTION_REVIEWS, "insert", "review-orphan")
    assert orphan["embedded_chunks"] == 0
    assert orphan["deleted_chunks"] == 0
    assert "review:review-orphan:0" not in store.docs
    assert embedder.encode_calls > 0


def test_long_item_splits_into_multiple_chunks_and_shrink_cleans_stale_ids():
    data = sample_source_data()
    for item in data["items"]:
        if item["_id"] == "item-2":
            item["description"] = " ".join(f"Freshly baked detail {i} about our tandoor." for i in range(70))
    pipeline, repo, store, _embedder, _cp, _db = make_pipeline(data=data)
    pipeline.run_full_index()
    assert "menu_item:item-2:0" in store.docs
    assert "menu_item:item-2:1" in store.docs
    multi_count = sum(1 for key in store.docs if key.startswith("menu_item:item-2:"))

    repo.items["item-2"]["description"] = "Short again."
    result = pipeline.apply_change(SOURCE_COLLECTION_MENU_ITEMS, "update", "item-2")

    assert multi_count > 1
    assert [key for key in store.docs if key.startswith("menu_item:item-2:")] == ["menu_item:item-2:0"]
    assert result["embedded_chunks"] == 1
    assert result["deleted_chunks"] == multi_count - 1


def test_apply_change_refuses_non_whitelisted_collections():
    pipeline, repo, store, embedder, _cp, _db = indexed_pipeline()
    snapshot = copy.deepcopy(store.docs)

    for collection in ("users", "bookings", "payments", "favorites", "user_interactions", "restaurantsettings", "brands", "admins"):
        with pytest.raises(IndexingError, match="Refusing to vectorize"):
            pipeline.apply_change(collection, "insert", "whatever")

    assert store.docs == snapshot
    assert embedder.encode_calls == 0
    assert not (repo.accessed & set(FORBIDDEN_SOURCE_COLLECTIONS))
