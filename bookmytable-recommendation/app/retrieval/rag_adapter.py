"""Clean adapter around the existing E5 + Atlas Vector Search implementation.

Reuses ``app.retrieval.retriever.SemanticSearchService`` unchanged (same embedding
model, same ``query: `` prefix, same 384-dim index). No re-embedding and no
schema/index changes are performed here.
"""
from __future__ import annotations

import logging
from typing import Any

from app.core.exceptions import RetrievalUnavailableError
from app.core.text import clean_text

logger = logging.getLogger(__name__)

ALLOWED_SOURCE_TYPES = ("restaurant_description", "menu_category", "menu_item", "review")


class VectorAdapter:
    def __init__(self, search_service=None, *, enabled: bool = True) -> None:
        self._search_service = search_service
        self.enabled = bool(enabled)

    def retrieve(
        self,
        query: str,
        *,
        limit: int = 5,
        restaurant_id: str | None = None,
        source_type: str | None = None,
        city: str | None = None,
        min_score: float | None = None,
        num_candidates: int | None = None,
    ) -> list[dict[str, Any]]:
        if not self.enabled:
            raise RetrievalUnavailableError("RAG is disabled")
        if self._search_service is None:
            raise RetrievalUnavailableError("Vector search service is not configured")
        if source_type is not None and source_type not in ALLOWED_SOURCE_TYPES:
            raise ValueError("source_type is not supported")
        safe_query = clean_text(query, max_length=500)
        if not safe_query:
            raise ValueError("query must be non-empty")
        try:
            docs = self._search_service.search(
                safe_query,
                limit=max(1, min(10, int(limit))),
                restaurant_id=restaurant_id,
                source_type=source_type,
                city=city,
                cuisine=None,  # metadata.cuisine is not consistently populated; never filter on it
                active_only=True,
                num_candidates=num_candidates,
                min_score=min_score,
            )
        except ValueError:
            raise
        except Exception as exc:
            # Never leak raw backend errors to users; keep class name for logs.
            logger.warning("vector_retrieval_failed error_type=%s", type(exc).__name__)
            raise RetrievalUnavailableError(f"Vector retrieval failed: {type(exc).__name__}") from exc

        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for doc in docs or []:
            chunk_id = str(doc.get("chunk_id") or doc.get("_id") or "")
            if not chunk_id or chunk_id in seen:
                continue
            seen.add(chunk_id)
            metadata = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
            try:
                score = float(doc.get("score", 0.0))
            except (TypeError, ValueError):
                continue
            if min_score is not None and score < float(min_score):
                continue
            results.append(
                {
                    "chunk_id": chunk_id,
                    "score": round(score, 4),
                    "restaurant_id": str(doc.get("restaurant_id") or "") or None,
                    "restaurant_name": clean_text(metadata.get("restaurant_name"), max_length=120) or None,
                    "source_type": doc.get("source_type"),
                    "text": clean_text(doc.get("text"), max_length=700),
                    "metadata": {
                        "city": metadata.get("city"),
                        "rating": metadata.get("rating"),
                        "item_name": metadata.get("item_name"),
                        "category_name": metadata.get("category_name"),
                        "source_type": doc.get("source_type"),
                    },
                }
            )
            if len(results) >= max(1, min(10, int(limit))):
                break
        return results


__all__ = ["VectorAdapter", "ALLOWED_SOURCE_TYPES"]
