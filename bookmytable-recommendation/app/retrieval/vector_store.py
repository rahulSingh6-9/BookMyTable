"""Vector collection access (`BMT_Vector.knowledge_chunks`).

All reads/writes of embeddings go through this module. The collection is
owned exclusively by the vector pipeline: the application database is never
written to from here.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from pymongo import IndexModel, ReplaceOne, UpdateOne
from pymongo.errors import BulkWriteError

from app.retrieval.constants import (
    ATLAS_VECTOR_INDEX_NAME,
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    VECTOR_COLLECTION_NAME,
    VECTOR_COLLECTION_SECONDARY_INDEXES,
)

logger = logging.getLogger(__name__)

# Batch sizes for delete / write operations (kept small to stay well below
# BSON / bulk-write limits regardless of dataset growth).
DELETE_BATCH_SIZE = 500
WRITE_BATCH_SIZE = 200

# Fields that are tracked for change detection (never the embedding itself).
_STATE_PROJECTION = {
    "content_hash": 1,
    "embedding_model": 1,
    "metadata": 1,
    "source_updated_at": 1,
    "restaurant_id": 1,
    "source_type": 1,
    "source_id": 1,
    "chunk_index": 1,
    "text": 1,
}

_METADATA_ONLY_FIELDS = (
    "restaurant_id",
    "metadata",
    "source_updated_at",
)


class VectorStoreError(RuntimeError):
    """Raised when a vector collection operation fails."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def batched(items: Sequence[Any], size: int) -> Iterable[list[Any]]:
    step = max(1, int(size))
    for start in range(0, len(items), step):
        yield list(items[start : start + step])


def build_vector_document(
    chunk: Mapping[str, Any],
    embedding: Sequence[float],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create the full vector-collection document for one chunk."""
    vector = [float(value) for value in embedding]
    if len(vector) != EMBEDDING_DIMENSIONS:
        raise VectorStoreError(
            f"Refusing to store embedding with {len(vector)} dimensions; expected {EMBEDDING_DIMENSIONS}"
        )
    timestamp = now or utcnow()
    document = dict(chunk)
    document["chunk_id"] = chunk.get("chunk_id") or chunk.get("_id")
    document["embedding"] = vector
    document["embedding_dim"] = len(vector)
    document["embedding_model"] = chunk.get("embedding_model") or EMBEDDING_MODEL_NAME
    document["indexed_at"] = timestamp
    document["updated_at"] = timestamp
    return document


def metadata_fields_for(chunk: Mapping[str, Any]) -> dict[str, Any]:
    """Non-embedding fields that can be refreshed without re-embedding."""
    return {
        "restaurant_id": chunk.get("restaurant_id"),
        "metadata": chunk.get("metadata") or {},
        "source_updated_at": chunk.get("source_updated_at"),
    }


class VectorStore:
    """Thin, mockable wrapper around the vector collection."""

    def __init__(
        self,
        vector_db,
        collection_name: str = VECTOR_COLLECTION_NAME,
    ) -> None:
        self._db = vector_db
        self.collection_name = collection_name
        self.collection = vector_db[collection_name]
        self._schema_ready = False

    # ------------------------------------------------------------------ #
    # Schema (purely additive secondary indexes)
    # ------------------------------------------------------------------ #
    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        models = [
            IndexModel(keys, name=name)
            for keys, name in VECTOR_COLLECTION_SECONDARY_INDEXES
        ]
        try:
            self.collection.create_indexes(models)
        except Exception as exc:  # pragma: no cover - depends on live server state
            # If an equivalent index already exists with a different name/options
            # this should be visible, but must not block indexing.
            logger.warning("Could not create secondary vector indexes: %s", _safe_error(exc))
        self._schema_ready = True

    # ------------------------------------------------------------------ #
    # State loading
    # ------------------------------------------------------------------ #
    def load_states(self, ids: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
        """Return `{chunk_id: state}` for all chunks (or a subset of ids).

        `embedding_dim` is computed server-side with `$size` so the full
        embedding vector is never transferred.
        """
        pipeline: list[dict[str, Any]] = []
        if ids is not None:
            id_list = list(ids)
            if not id_list:
                return {}
            pipeline.append({"$match": {"_id": {"$in": id_list}}})
        pipeline.append(
            {
                "$project": {
                    **_STATE_PROJECTION,
                    "embedding_dim": {"$size": {"$ifNull": ["$embedding", []]}},
                }
            }
        )
        states: dict[str, dict[str, Any]] = {}
        for doc in self.collection.aggregate(pipeline):
            chunk_id = doc.get("_id")
            if chunk_id is not None:
                states[str(chunk_id)] = doc
        return states

    def existing_chunks_for_source(self, source_type: str, source_id: str) -> list[dict[str, Any]]:
        cursor = self.collection.find(
            {"source_type": source_type, "source_id": str(source_id)},
            {"_id": 1, "metadata.category_id": 1},
        )
        return list(cursor)

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #
    def replace_chunks(self, documents: Sequence[Mapping[str, Any]]) -> int:
        if not documents:
            return 0
        operations = [
            ReplaceOne({"_id": doc["_id"]}, dict(doc), upsert=True) for doc in documents
        ]
        try:
            self.collection.bulk_write(operations, ordered=False)
        except BulkWriteError as exc:
            raise VectorStoreError(_bulk_error_message("replace", exc)) from exc
        return len(operations)

    def update_chunk_metadata(
        self, updates: Sequence[tuple[str, Mapping[str, Any]]]
    ) -> int:
        if not updates:
            return 0
        operations = [
            UpdateOne({"_id": chunk_id}, {"$set": dict(fields)})
            for chunk_id, fields in updates
        ]
        try:
            self.collection.bulk_write(operations, ordered=False)
        except BulkWriteError as exc:
            raise VectorStoreError(_bulk_error_message("metadata update", exc)) from exc
        return len(operations)

    def delete_ids(self, ids: Sequence[str]) -> int:
        unique_ids = list(dict.fromkeys(str(value) for value in ids if value is not None))
        deleted = 0
        for batch in batched(unique_ids, DELETE_BATCH_SIZE):
            result = self.collection.delete_many({"_id": {"$in": batch}})
            deleted += int(getattr(result, "deleted_count", 0) or 0)
        return deleted

    # ------------------------------------------------------------------ #
    # Counts / inspection
    # ------------------------------------------------------------------ #
    def count_all(self) -> int:
        return int(self.collection.count_documents({}))

    def count_by_source_type(self) -> dict[str, int]:
        pipeline = [{"$group": {"_id": "$source_type", "count": {"$sum": 1}}}]
        counts: dict[str, int] = {}
        for row in self.collection.aggregate(pipeline):
            key = row.get("_id")
            if key is not None:
                counts[str(key)] = int(row.get("count", 0))
        return counts

    def count_by_embedding_dim(self) -> dict[str, int]:
        pipeline = [
            {
                "$group": {
                    "_id": {"$size": {"$ifNull": ["$embedding", []]}},
                    "count": {"$sum": 1},
                }
            }
        ]
        counts: dict[str, int] = {}
        for row in self.collection.aggregate(pipeline):
            counts[str(row.get("_id"))] = int(row.get("count", 0))
        return counts

    def count_inactive(self) -> int:
        return int(self.collection.count_documents({"metadata.is_active": False}))

    # ------------------------------------------------------------------ #
    # Vector search (Atlas Vector Search aggregation)
    # ------------------------------------------------------------------ #
    def search(
        self,
        query_vector: Sequence[float],
        *,
        limit: int = 5,
        num_candidates: int = 100,
        filter: Mapping[str, Any] | None = None,
        min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        vector_search: dict[str, Any] = {
            "index": ATLAS_VECTOR_INDEX_NAME,
            "path": "embedding",
            "queryVector": [float(value) for value in query_vector],
            "numCandidates": int(num_candidates),
            "limit": int(limit),
        }
        if filter:
            vector_search["filter"] = dict(filter)

        pipeline: list[dict[str, Any]] = [
            {"$vectorSearch": vector_search},
            {"$set": {"score": {"$meta": "vectorSearchScore"}}},
            {
                "$project": {
                    "_id": 1,
                    "score": 1,
                    "restaurant_id": 1,
                    "source_type": 1,
                    "source_id": 1,
                    "chunk_index": 1,
                    "text": 1,
                    "metadata": 1,
                }
            },
        ]
        if min_score is not None:
            pipeline.append({"$match": {"score": {"$gte": float(min_score)}}})
        pipeline.append({"$limit": int(limit)})
        return list(self.collection.aggregate(pipeline))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _bulk_error_message(operation: str, exc: BulkWriteError) -> str:
    details = getattr(exc, "details", None) or {}
    write_errors = details.get("writeErrors") or []
    first = ""
    if write_errors:
        first = str(write_errors[0])[:300]
    return f"Bulk {operation} failed ({len(write_errors)} write error(s)): {first}"


def _safe_error(exc: BaseException) -> str:
    """Error text safe for logs (strips any mongodb:// connection strings)."""
    text = f"{type(exc).__name__}: {exc}"
    import re

    text = re.sub(r"mongodb(\+srv)?://\S+", "[redacted-uri]", text)
    return text[:400]
