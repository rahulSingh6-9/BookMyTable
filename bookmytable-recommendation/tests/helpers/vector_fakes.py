"""In-memory fakes shared by the vector pipeline unit tests.

No network, no real MongoDB, no real embedding model. Fakes mimic only the
interfaces the production classes rely on, so unit tests stay fast and never
touch production databases.
"""
from __future__ import annotations

import copy
import hashlib
import math
from collections import Counter
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from vector.constants import EMBEDDING_DIMENSIONS
from vector.embedding import EmbeddingDimensionError

# --------------------------------------------------------------------------- #
# Embedder fake
# --------------------------------------------------------------------------- #
class FakeEmbedder:
    """Deterministic, prefix-distinguishing embedder (no model download)."""

    def __init__(
        self,
        dims: int = EMBEDDING_DIMENSIONS,
        *,
        fail_times: int = 0,
        fail_all: bool = False,
        bad_values: bool = False,
        zero_vectors: bool = False,
    ) -> None:
        self.dims = dims
        self.fail_times = fail_times
        self.fail_all = fail_all
        self.bad_values = bad_values
        self.zero_vectors = zero_vectors
        self.passage_calls: list[list[str]] = []
        self.query_calls: list[str] = []
        self.encode_calls = 0

    @property
    def embed_calls(self) -> int:
        return self.encode_calls

    def _maybe_fail(self) -> None:
        if self.fail_all:
            raise RuntimeError("embedding backend unavailable")
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("transient embedding failure")

    def _vector(self, prefixed_text: str) -> np.ndarray:
        if self.zero_vectors:
            return np.zeros(self.dims, dtype=np.float32)
        seed = hashlib.sha256(prefixed_text.encode("utf-8")).digest()
        values = np.array(
            [((seed[i % len(seed)] + i * 17) % 101) - 50 for i in range(self.dims)],
            dtype=np.float32,
        )
        if self.bad_values:
            values[0] = np.nan
        norm = float(np.linalg.norm(values))
        return values / norm if norm > 0 else values

    def embed_passages(self, texts: Sequence[str], batch_size: int = 32) -> np.ndarray:
        items = list(texts)
        self.passage_calls.append(items)
        self.encode_calls += 1
        self._maybe_fail()
        return np.vstack([self._vector("passage: " + text.strip()) for text in items]).astype(np.float32)

    def embed_query(self, text: str) -> list[float]:
        self.query_calls.append(text)
        self.encode_calls += 1
        self._maybe_fail()
        return [float(v) for v in self._vector("query: " + text.strip())]

    def embed_queries(self, texts: Sequence[str], batch_size: int = 32) -> np.ndarray:
        items = list(texts)
        self.query_calls.extend(items)
        self.encode_calls += 1
        self._maybe_fail()
        return np.vstack([self._vector("query: " + text.strip()) for text in items]).astype(np.float32)


# --------------------------------------------------------------------------- #
# Vector store fake
# --------------------------------------------------------------------------- #
_STATE_KEYS = (
    "content_hash",
    "embedding_model",
    "metadata",
    "source_updated_at",
    "restaurant_id",
    "source_type",
    "source_id",
    "chunk_index",
    "text",
)


class FakeVectorStore:
    """In-memory implementation of the VectorStore interface used by the indexer."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.collection_name = "knowledge_chunks"
        self.collection = None
        self.schema_ensured = False
        self.search_calls: list[dict[str, Any]] = []
        self.search_results: list[dict[str, Any]] = []
        self.replace_calls = 0
        self.delete_calls: list[list[str]] = []
        self.fail_replace = False

    # ---- schema / loading -------------------------------------------- #
    def ensure_schema(self) -> None:
        self.schema_ensured = True

    def load_states(self, ids: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
        subset = set(ids) if ids is not None else None
        states: dict[str, dict[str, Any]] = {}
        for chunk_id, doc in self.docs.items():
            if subset is not None and chunk_id not in subset:
                continue
            state = {key: copy.deepcopy(doc[key]) for key in _STATE_KEYS if key in doc}
            state["embedding_dim"] = len(doc.get("embedding") or [])
            states[chunk_id] = state
        return states

    def existing_chunks_for_source(self, source_type: str, source_id: str) -> list[dict[str, Any]]:
        return [
            {"_id": chunk_id, "metadata": copy.deepcopy(doc.get("metadata") or {})}
            for chunk_id, doc in self.docs.items()
            if doc.get("source_type") == source_type and doc.get("source_id") == str(source_id)
        ]

    # ---- writes ------------------------------------------------------- #
    def replace_chunks(self, documents: Sequence[Mapping[str, Any]]) -> int:
        if self.fail_replace:
            raise RuntimeError("vector write failed")
        for document in documents:
            doc = copy.deepcopy(dict(document))
            if doc["_id"] in self.docs:
                # ReplaceOne replaces the whole document.
                self.docs[doc["_id"]] = doc
            else:
                self.docs[doc["_id"]] = doc
        self.replace_calls += 1
        return len(documents)

    def update_chunk_metadata(self, updates: Sequence[tuple[str, Mapping[str, Any]]]) -> int:
        for chunk_id, fields in updates:
            if chunk_id not in self.docs:
                raise KeyError(f"metadata update for unknown chunk {chunk_id}")
            for key, value in fields.items():
                self.docs[chunk_id][key] = copy.deepcopy(value)
        return len(updates)

    def delete_ids(self, ids: Sequence[str]) -> int:
        unique_ids = list(dict.fromkeys(str(value) for value in ids))
        self.delete_calls.append(unique_ids)
        deleted = 0
        for chunk_id in unique_ids:
            if chunk_id in self.docs:
                del self.docs[chunk_id]
                deleted += 1
        return deleted

    # ---- counts / search ---------------------------------------------- #
    def count_all(self) -> int:
        return len(self.docs)

    def count_by_source_type(self) -> dict[str, int]:
        counts = Counter(doc.get("source_type") for doc in self.docs.values())
        return {str(key): int(value) for key, value in counts.items() if key is not None}

    def count_by_embedding_dim(self) -> dict[str, int]:
        counts = Counter(len(doc.get("embedding") or []) for doc in self.docs.values())
        return {str(key): int(value) for key, value in counts.items()}

    def count_inactive(self) -> int:
        return sum(1 for doc in self.docs.values() if (doc.get("metadata") or {}).get("is_active") is False)

    def search(
        self,
        query_vector: Sequence[float],
        *,
        limit: int = 5,
        num_candidates: int = 100,
        filter: Mapping[str, Any] | None = None,
        min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        self.search_calls.append(
            {
                "query_vector": [float(v) for v in query_vector],
                "limit": int(limit),
                "num_candidates": int(num_candidates),
                "filter": copy.deepcopy(dict(filter)) if filter is not None else None,
                "min_score": min_score,
            }
        )
        results = [copy.deepcopy(doc) for doc in self.search_results]
        if min_score is not None:
            results = [doc for doc in results if float(doc.get("score", 0.0)) >= float(min_score)]
        return results[: int(limit)]


# --------------------------------------------------------------------------- #
# Source repository fake
# --------------------------------------------------------------------------- #
class FakeSourceRepo:
    def __init__(
        self,
        branches: Iterable[Mapping[str, Any]] | None = None,
        categories: Iterable[Mapping[str, Any]] | None = None,
        items: Iterable[Mapping[str, Any]] | None = None,
        reviews: Iterable[Mapping[str, Any]] | None = None,
    ) -> None:
        self.branches = {str(doc["_id"]): copy.deepcopy(dict(doc)) for doc in (branches or [])}
        self.categories = {str(doc["_id"]): copy.deepcopy(dict(doc)) for doc in (categories or [])}
        self.items = {str(doc["_id"]): copy.deepcopy(dict(doc)) for doc in (items or [])}
        self.reviews = {str(doc["_id"]): copy.deepcopy(dict(doc)) for doc in (reviews or [])}
        self.accessed: set[str] = set()
        self.watch_calls: list[dict[str, Any]] = []

    @property
    def database(self):
        return self

    def watch(self, pipeline, **kwargs):
        self.watch_calls.append({"pipeline": pipeline, "kwargs": kwargs})
        raise RuntimeError("watch() not configured on FakeSourceRepo")

    # ---- branches ----------------------------------------------------- #
    def _get(self, store: dict[str, dict[str, Any]], collection: str, key: Any):
        if key is None:
            return None
        self.accessed.add(collection)
        doc = store.get(str(key))
        return copy.deepcopy(doc) if doc is not None else None

    def get_branch(self, branch_id: Any):
        return self._get(self.branches, "restaurantbranches", branch_id)

    def list_branches(self) -> list[dict[str, Any]]:
        self.accessed.add("restaurantbranches")
        return [copy.deepcopy(doc) for doc in self.branches.values()]

    # ---- categories --------------------------------------------------- #
    def get_category(self, category_id: Any):
        return self._get(self.categories, "menucategories", category_id)

    def list_categories(self) -> list[dict[str, Any]]:
        self.accessed.add("menucategories")
        return [copy.deepcopy(doc) for doc in self.categories.values()]

    def list_branch_categories(self, branch_id: Any) -> list[dict[str, Any]]:
        self.accessed.add("menucategories")
        return [
            copy.deepcopy(doc)
            for doc in self.categories.values()
            if doc.get("branch") is not None and str(doc.get("branch")) == str(branch_id)
        ]

    # ---- items -------------------------------------------------------- #
    def get_menu_item(self, item_id: Any):
        return self._get(self.items, "menuitems", item_id)

    def list_menu_items(self) -> list[dict[str, Any]]:
        self.accessed.add("menuitems")
        return [copy.deepcopy(doc) for doc in self.items.values()]

    def list_branch_items(self, branch_id: Any) -> list[dict[str, Any]]:
        self.accessed.add("menuitems")
        return [
            copy.deepcopy(doc)
            for doc in self.items.values()
            if doc.get("branch") is not None and str(doc.get("branch")) == str(branch_id)
        ]

    def list_category_items(self, category_id: Any) -> list[dict[str, Any]]:
        self.accessed.add("menuitems")
        return [
            copy.deepcopy(doc)
            for doc in self.items.values()
            if doc.get("category") is not None and str(doc.get("category")) == str(category_id)
        ]

    # ---- reviews ------------------------------------------------------ #
    def get_review(self, review_id: Any):
        return self._get(self.reviews, "reviews", review_id)

    def list_reviews(self) -> list[dict[str, Any]]:
        self.accessed.add("reviews")
        return [copy.deepcopy(doc) for doc in self.reviews.values()]

    def list_branch_reviews(self, branch_id: Any, published_only: bool = True) -> list[dict[str, Any]]:
        self.accessed.add("reviews")
        result = []
        for doc in self.reviews.values():
            if doc.get("restaurant") is None or str(doc.get("restaurant")) != str(branch_id):
                continue
            if published_only and str(doc.get("status") or "published").lower() != "published":
                continue
            result.append(copy.deepcopy(doc))
        return result


def sample_source_data() -> dict[str, list[dict[str, Any]]]:
    """Small deterministic dataset: 2 branches, 2 categories, 3 items, 2 reviews.

    Expected chunks (with default builders):
      restaurant_description: 2  (branch-1 active, branch-2 inactive)
      menu_category: 2           (cat-1 under branch-1, cat-2 inactive under brand-2)
      menu_item: 3               (item-1, item-2 under cat-1; item-3 inactive under branch-2)
      review: 1                  (review-1 published; review-2 pending is skipped)
      total = 8
    """
    return {
        "branches": [
            {
                "_id": "branch-1",
                "branchName": "Spice Garden",
                "description": "A cozy family restaurant serving North Indian classics.",
                "cuisines": ["Indian", "North Indian"],
                "address": {"city": "Jaipur", "state": "Rajasthan", "landmark": "MI Road"},
                "serviceModes": {"dineIn": True, "takeaway": True, "delivery": False},
                "tags": ["family", "premium,outdoor"],
                "status": "approved",
                "isActive": True,
                "isDeleted": False,
                "updatedAt": "2026-01-02T10:00:00.000Z",
            },
            {
                "_id": "branch-2",
                "name": "Sushi Bay",
                "description": "Modern Japanese kitchen with seasonal sushi.",
                "cuisine": "Japanese",
                "cuisineTypes": ["Sushi", "Asian"],
                "location": {"city": "Mumbai", "coordinates": [72.87, 19.07]},
                "services": {"dineIn": True, "takeaway": False, "delivery": True},
                "tags": ["date-night"],
                "status": "pending",
                "isActive": True,
                "updatedAt": "2026-01-03T11:30:00.000Z",
            },
        ],
        "categories": [
            {
                "_id": "cat-1",
                "name": "Main Course",
                "description": "Hearty curries and breads.",
                "branch": "branch-1",
                "isActive": True,
                "updatedAt": "2026-01-04T09:00:00.000Z",
            },
            {
                "_id": "cat-2",
                "name": "Sushi Rolls",
                "description": "Fresh rolls made to order.",
                "branch": "branch-2",
                "isActive": False,
                "updatedAt": "2026-01-04T09:30:00.000Z",
            },
        ],
        "items": [
            {
                "_id": "item-1",
                "name": "Paneer Butter Masala",
                "description": "Creamy tomato gravy with soft paneer cubes.",
                "foodType": "veg",
                "branch": "branch-1",
                "category": "cat-1",
                "price": 499,
                "isActive": True,
                "isAvailable": True,
                "isChefSpecial": True,
                "tags": ["bestseller", "creamy"],
                "updatedAt": "2026-01-05T12:00:00.000Z",
            },
            {
                "_id": "item-2",
                "name": "Garlic Naan",
                "description": "Tandoor-baked flatbread with garlic butter.",
                "foodType": "veg",
                "branch": "branch-1",
                "category": "cat-1",
                "price": 99,
                "isActive": True,
                "isAvailable": True,
                "updatedAt": "2026-01-05T12:05:00.000Z",
            },
            {
                "_id": "item-3",
                "name": "Salmon Maki",
                "description": "Salmon and avocado roll.",
                "foodType": "non_veg",
                "branch": "branch-2",
                "category": "cat-2",
                "price": 899,
                "isActive": True,
                "isAvailable": True,
                "updatedAt": "2026-01-05T12:10:00.000Z",
            },
        ],
        "reviews": [
            {
                "_id": "review-1",
                "restaurant": "branch-1",
                "user": "user-secret-1",
                "booking": "booking-secret-1",
                "review": "Amazing paneer and warm service. Will visit again!",
                "overallRating": 4.5,
                "status": "published",
                "updatedAt": "2026-01-06T08:00:00.000Z",
            },
            {
                "_id": "review-2",
                "restaurant": "branch-1",
                "user": "user-secret-2",
                "review": "Pending moderation text.",
                "overallRating": 5,
                "status": "pending",
                "updatedAt": "2026-01-06T08:30:00.000Z",
            },
        ],
    }


SAMPLE_EXPECTED_CHUNKS = 8


def make_repo(data: Mapping[str, list[dict[str, Any]]] | None = None) -> FakeSourceRepo:
    payload = data if data is not None else sample_source_data()
    return FakeSourceRepo(
        branches=payload.get("branches"),
        categories=payload.get("categories"),
        items=payload.get("items"),
        reviews=payload.get("reviews"),
    )


# --------------------------------------------------------------------------- #
# Minimal in-memory collection for CheckpointStore / VectorStore unit tests
# --------------------------------------------------------------------------- #
class RecordingCollection:
    """Tiny subset of PyMongo Collection used by CheckpointStore tests."""

    def __init__(self, docs: Mapping[str, Any] | None = None) -> None:
        self.docs: dict[str, dict[str, Any]] = {
            key: copy.deepcopy(dict(value)) for key, value in (docs or {}).items()
        }
        self.calls: list[tuple[Any, ...]] = []
        self.aggregate_result: list[dict[str, Any]] = []
        self.bulk_write_calls: list[tuple[Any, bool]] = []
        self.delete_many_calls: list[dict[str, Any]] = []
        self.bulk_write_error: Exception | None = None
        self.delete_count_override: int | None = None
        self.indexes: list[Any] = []
        self.aggregate_error: Exception | None = None
        self.list_search_indexes_result: list[Any] | None = None
        self.list_search_indexes_error: Exception | None = None
        self.create_search_index_calls: list[Any] = []
        self.create_search_indexes_calls: list[Any] = []
        self.drop_search_index_calls: list[str] = []
        self.create_search_index_error: Exception | None = None

    # ---- reads -------------------------------------------------------- #
    def find_one(self, filt: Mapping[str, Any], projection: Mapping[str, Any] | None = None):
        self.calls.append(("find_one", dict(filt), projection))
        doc = self.docs.get(filt.get("_id"))
        if doc is None:
            return None
        doc = copy.deepcopy(doc)
        if projection:
            included = {"_id": doc["_id"]} if projection.get("_id", 1) else {}
            for key, flag in projection.items():
                if key != "_id" and flag and key in doc:
                    included[key] = doc[key]
            return included
        return doc

    def aggregate(self, pipeline: Sequence[Mapping[str, Any]]):
        self.calls.append(("aggregate", copy.deepcopy(list(pipeline))))
        if self.aggregate_error is not None:
            raise self.aggregate_error
        return list(copy.deepcopy(self.aggregate_result))

    def count_documents(self, filt: Mapping[str, Any]) -> int:
        self.calls.append(("count_documents", dict(filt)))
        if not filt:
            return len(self.docs)
        return sum(1 for doc in self.docs.values() if _matches(doc, filt))

    # ---- writes ------------------------------------------------------- #
    def update_one(self, filt: Mapping[str, Any], update: Mapping[str, Any], upsert: bool = False):
        self.calls.append(("update_one", dict(filt), copy.deepcopy(dict(update)), upsert))
        key = filt["_id"]
        doc = self.docs.get(key)
        created = False
        if doc is None:
            if not upsert:
                return None
            doc = {"_id": key}
            created = True
        for field, value in (update.get("$setOnInsert") or {}).items():
            if created:
                doc[field] = copy.deepcopy(value)
        for field, value in (update.get("$set") or {}).items():
            doc[field] = copy.deepcopy(value)
        for field, increment in (update.get("$inc") or {}).items():
            doc[field] = doc.get(field, 0) + increment
        for field in (update.get("$unset") or {}):
            doc.pop(field, None)
        self.docs[key] = doc
        return None

    def replace_one(self, filt: Mapping[str, Any], replacement: Mapping[str, Any], upsert: bool = False):
        self.calls.append(("replace_one", dict(filt), upsert))
        self.docs[filt["_id"]] = copy.deepcopy(dict(replacement))
        return None

    def bulk_write(self, operations: Sequence[Any], ordered: bool = True):
        self.bulk_write_calls.append((list(operations), ordered))
        self.calls.append(("bulk_write", len(list(operations)), ordered))
        if self.bulk_write_error is not None:
            raise self.bulk_write_error
        for op in operations:
            self.calls.append(("bulk_op", op))
        return None

    def delete_many(self, filt: Mapping[str, Any]):
        self.delete_many_calls.append(copy.deepcopy(dict(filt)))
        self.calls.append(("delete_many", copy.deepcopy(dict(filt))))
        ids = (filt.get("_id") or {}).get("$in") or []

        class _Result:
            deleted_count = 0

        result = _Result()
        if self.delete_count_override is not None:
            result.deleted_count = self.delete_count_override
        else:
            removed = 0
            for chunk_id in ids:
                if chunk_id in self.docs:
                    del self.docs[chunk_id]
                    removed += 1
            result.deleted_count = removed
        return result

    def create_indexes(self, models):
        self.indexes.extend(models)
        return list(getattr(model, "document", {}).get("name") for model in models)

    # ---- Atlas Search index management stubs -------------------------- #
    def create_search_indexes(self, models):
        if self.create_search_index_error is not None:
            raise self.create_search_index_error
        self.create_search_indexes_calls.append(copy.deepcopy(list(models)))
        return [model.get("name") for model in models]

    def create_search_index(self, model):
        if self.create_search_index_error is not None:
            raise self.create_search_index_error
        self.create_search_index_calls.append(copy.deepcopy(dict(model)))
        return model.get("name")

    def drop_search_index(self, name):
        self.drop_search_index_calls.append(name)
        return None

    def list_search_indexes(self):
        if self.list_search_indexes_error is not None:
            raise self.list_search_indexes_error
        return list(self.list_search_indexes_result or [])


class RecordingDatabase:
    def __init__(self) -> None:
        self.collections: dict[str, RecordingCollection] = {}

    def __getitem__(self, name: str) -> RecordingCollection:
        if name not in self.collections:
            self.collections[name] = RecordingCollection()
        return self.collections[name]

    def __contains__(self, name: str) -> bool:
        return name in self.collections


def _matches(doc: Mapping[str, Any], filt: Mapping[str, Any]) -> bool:
    for field, condition in filt.items():
        value = doc.get(field)
        if isinstance(condition, Mapping) and any(key.startswith("$") for key in condition):
            for op, argument in condition.items():
                if op == "$in":
                    if not any(_values_equal(value, item) for item in argument):
                        return False
                elif op == "$eq":
                    if not _values_equal(value, argument):
                        return False
                elif op == "$gte":
                    if value is None or value < argument:
                        return False
                elif op == "$exists":
                    if bool(argument) != (field in doc):
                        return False
                else:  # pragma: no cover - unsupported operator
                    raise AssertionError(f"unsupported filter operator {op}")
        elif not _values_equal(value, condition):
            return False
    return True


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return dict(left) == dict(right)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return list(left) == list(right)
    return left == right


# --------------------------------------------------------------------------- #
# Change stream fakes
# --------------------------------------------------------------------------- #
def change_event(
    token: str,
    collection: str,
    operation: str,
    doc_id: str | None = None,
    *,
    full_document: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "_id": {"_data": token},
        "operationType": operation,
        "ns": {"db": "bookmytable", "coll": collection},
        "documentKey": {"_id": doc_id} if doc_id is not None else {},
    }
    if full_document is not None:
        event["fullDocument"] = dict(full_document)
    return event


class FakeStream:
    """Scriptable change stream.

    - `events`: yielded by `try_next()`.
    - `errors`: exceptions raised by successive `try_next()` calls (FIFO).
    - `empty_hook(stream)`: called when no events/errors remain; may set a stop
      event or return an event.
    """

    def __init__(
        self,
        events: Sequence[Mapping[str, Any]] | None = None,
        *,
        errors: Sequence[BaseException] | None = None,
        empty_hook=None,
    ) -> None:
        self.events = [copy.deepcopy(dict(event)) for event in (events or [])]
        self.errors = list(errors or [])
        self.empty_hook = empty_hook
        self.try_next_calls = 0
        self.closed = False
        self.resume_token = None
        self.error_after_events: BaseException | None = None
        self.empty_calls = 0

    def try_next(self):
        self.try_next_calls += 1
        if self.events:
            event = self.events.pop(0)
            self.resume_token = event.get("_id")
            return event
        if self.errors:
            raise self.errors.pop(0)
        self.empty_calls += 1
        if self.empty_hook is not None:
            result = self.empty_hook(self)
            if result is not None:
                return result
        return None

    def close(self) -> None:
        self.closed = True


class FakePipeline:
    """Records pipeline calls; can fail the next N apply_change calls."""

    def __init__(
        self,
        *,
        fail_apply_times: int = 0,
        fail_apply_forever: bool = False,
        fail_initial_sync: bool = False,
        call_log: list[str] | None = None,
    ) -> None:
        self.fail_apply_times = fail_apply_times
        self.fail_apply_forever = fail_apply_forever
        self.fail_initial_sync = fail_initial_sync
        self.call_log = call_log if call_log is not None else []
        self.initial_sync_calls = 0
        self.applied: list[tuple[str, str, str]] = []
        self.apply_attempts = 0

    def run_worker_initial_sync(self):
        self.initial_sync_calls += 1
        self.call_log.append("initial_sync")
        if self.fail_initial_sync:
            from vector.indexer import IndexingError

            raise IndexingError("initial sync failed", summary={"errors": ["boom"]})
        return {"expected_chunks": 0, "embedded_chunks": 0, "metadata_updated_chunks": 0, "unchanged_chunks": 0, "deleted_chunks": 0, "vector_count_after": 0}

    def apply_change(self, collection: str, operation: str, doc_id: Any):
        self.apply_attempts += 1
        self.call_log.append(f"apply:{collection}:{operation}:{doc_id}")
        if self.fail_apply_forever:
            raise RuntimeError("vector write keeps failing")
        if self.fail_apply_times > 0:
            self.fail_apply_times -= 1
            raise RuntimeError("transient vector failure")
        self.applied.append((collection, operation, str(doc_id)))
        return {
            "embedded_chunks": 1,
            "metadata_updated_chunks": 0,
            "deleted_chunks": 0,
            "unchanged_chunks": 1,
        }
