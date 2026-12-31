"""Semantic search service (E5 query embedding + Atlas `$vectorSearch`)."""
from __future__ import annotations

import logging
from typing import Any, Mapping

import numpy as np

from app.retrieval.constants import (
    ATLAS_VECTOR_INDEX_NAME,
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    SOURCE_TYPES,
)
from app.retrieval.embeddings import EmbeddingDimensionError

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 5
MAX_LIMIT = 20
MAX_QUERY_CHARS = 500
DEFAULT_NUM_CANDIDATES = 100
MAX_NUM_CANDIDATES = 1000


class SemanticSearchUnavailable(RuntimeError):
    """Raised when the embedding model or Atlas vector search backend fails."""


def build_vector_filter(
    *,
    restaurant_id: str | None = None,
    source_type: str | None = None,
    city: str | None = None,
    cuisine: str | None = None,
    active_only: bool = True,
    embedding_model: str = EMBEDDING_MODEL_NAME,
) -> dict[str, Any]:
    """Build an Atlas Vector Search filter expression.

    Only the indexed filter fields are ever used here. `metadata.is_active`
    defaults to True so inactive/unapproved/suspended content is hidden from
    normal semantic search.
    """
    clauses: list[dict[str, Any]] = []
    if restaurant_id:
        clauses.append({"restaurant_id": {"$eq": str(restaurant_id)}})
    if source_type:
        clauses.append({"source_type": {"$eq": str(source_type)}})
    if city:
        clauses.append({"metadata.city": {"$eq": str(city)}})
    if cuisine:
        clauses.append({"metadata.cuisine": {"$eq": str(cuisine)}})
    if active_only:
        clauses.append({"metadata.is_active": {"$eq": True}})
    clauses.append({"metadata.embedding_model": {"$eq": embedding_model}})
    return {"$and": clauses}


def compute_num_candidates(limit: int, num_candidates: int | None = None) -> int:
    if num_candidates is not None:
        value = int(num_candidates)
        if value < 1 or value > MAX_NUM_CANDIDATES:
            raise ValueError(f"num_candidates must be between 1 and {MAX_NUM_CANDIDATES}")
        if value < limit:
            raise ValueError("num_candidates must be greater than or equal to limit")
        return value
    return min(max(int(limit) * 10, 50), MAX_NUM_CANDIDATES)


def _optional_text(value: Any, field: str, max_length: int = 80) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    text = value.strip()
    if not text:
        return None
    if len(text) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    return text


class SemanticSearchService:
    def __init__(
        self,
        vector_store,
        embedder,
        *,
        index_name: str = ATLAS_VECTOR_INDEX_NAME,
    ) -> None:
        self.vector_store = vector_store
        self.embedder = embedder
        self.index_name = index_name

    def search(
        self,
        query: str,
        *,
        limit: int = DEFAULT_LIMIT,
        restaurant_id: str | None = None,
        source_type: str | None = None,
        city: str | None = None,
        cuisine: str | None = None,
        active_only: bool = True,
        num_candidates: int | None = None,
        min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        text = query.strip() if isinstance(query, str) else ""
        if not text:
            raise ValueError("query must be a non-empty string")
        if len(text) > MAX_QUERY_CHARS:
            raise ValueError(f"query must be at most {MAX_QUERY_CHARS} characters")

        limit_value = int(limit)
        if limit_value < 1 or limit_value > MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        candidates = compute_num_candidates(limit_value, num_candidates)

        if source_type is not None:
            source_type = source_type.strip()
            if source_type not in SOURCE_TYPES:
                raise ValueError(
                    f"source_type must be one of: {', '.join(SOURCE_TYPES)}"
                )

        restaurant_id = _optional_text(restaurant_id, "restaurant_id", max_length=64)
        city = _optional_text(city, "city", max_length=80)
        cuisine = _optional_text(cuisine, "cuisine", max_length=80)

        threshold: float | None = None
        if min_score is not None:
            threshold = float(min_score)
            if not 0.0 <= threshold <= 1.0:
                raise ValueError("min_score must be between 0 and 1")

        # E5 requires the `query: ` prefix for search queries.
        try:
            query_vector = self.embedder.embed_query(text)
            vector = self._validate_query_vector(query_vector)
        except Exception as exc:
            raise SemanticSearchUnavailable(
                f"Query embedding failed: {type(exc).__name__}: {str(exc)[:200]}"
            ) from exc

        vector_filter = build_vector_filter(
            restaurant_id=restaurant_id,
            source_type=source_type,
            city=city,
            cuisine=cuisine,
            active_only=bool(active_only),
        )

        try:
            docs = self.vector_store.search(
                vector,
                limit=limit_value,
                num_candidates=candidates,
                filter=vector_filter,
                min_score=threshold,
            )
        except Exception as exc:
            raise SemanticSearchUnavailable(
                f"Vector search failed: {type(exc).__name__}: {str(exc)[:200]}"
            ) from exc

        results: list[dict[str, Any]] = []
        for doc in docs or []:
            try:
                score = float(doc.get("score", 0.0))
            except (TypeError, ValueError):
                continue
            if threshold is not None and score < threshold:
                continue
            metadata = doc.get("metadata")
            results.append(
                {
                    "chunk_id": doc.get("_id") or doc.get("chunk_id"),
                    "score": round(score, 6),
                    "restaurant_id": doc.get("restaurant_id"),
                    "source_type": doc.get("source_type"),
                    "source_id": doc.get("source_id"),
                    "chunk_index": doc.get("chunk_index"),
                    "text": doc.get("text") or "",
                    "metadata": metadata if isinstance(metadata, Mapping) else {},
                }
            )
        results.sort(key=lambda item: item["score"], reverse=True)
        return results[:limit_value]

    @staticmethod
    def _validate_query_vector(query_vector: Any) -> list[float]:
        array = np.asarray(query_vector, dtype=np.float64)
        if array.ndim != 1 or array.size != EMBEDDING_DIMENSIONS:
            raise EmbeddingDimensionError(
                f"Query embedding shape mismatch: got {array.shape}, expected ({EMBEDDING_DIMENSIONS},)"
            )
        if not np.all(np.isfinite(array)):
            raise EmbeddingDimensionError("Query embedding contains NaN/infinite values")
        norm = float(np.linalg.norm(array))
        if norm <= 0:
            raise EmbeddingDimensionError("Query embedding is a zero vector")
        return (array / norm).astype(float).tolist()
