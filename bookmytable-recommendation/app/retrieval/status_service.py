"""Read-only status aggregation for the CLI and `GET /vector/status`."""
from __future__ import annotations

import logging
import re
from typing import Any, Callable

from app.retrieval.atlas_index import atlas_index_overview
from app.retrieval.constants import (
    ATLAS_VECTOR_INDEX_NAME,
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    STATUS_LAST_FULL_INDEX_ID,
    STATUS_LAST_INCREMENTAL_SYNC_ID,
    VECTOR_DB_NAME,
)

logger = logging.getLogger(__name__)


def _safe_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"mongodb(\+srv)?://\S+", "[redacted-uri]", text)
    return text[:400]


class StatusService:
    def __init__(
        self,
        vector_store,
        checkpoint_store,
        *,
        vector_db_name: str = VECTOR_DB_NAME,
        embedding_model: str = EMBEDDING_MODEL_NAME,
        embedding_dimensions: int = EMBEDDING_DIMENSIONS,
        atlas_index_inspector: Callable[[Any], dict[str, Any]] = atlas_index_overview,
    ) -> None:
        self.vector_store = vector_store
        self.checkpoint_store = checkpoint_store
        self.vector_db_name = vector_db_name
        self.embedding_model = embedding_model
        self.embedding_dimensions = embedding_dimensions
        self.atlas_index_inspector = atlas_index_inspector

    def get_status(self, *, include_atlas_index: bool = True) -> dict[str, Any]:
        counts: dict[str, Any] = {}
        counts_error: str | None = None
        try:
            counts = {
                "total_chunks": int(self.vector_store.count_all()),
                "by_source_type": self.vector_store.count_by_source_type(),
                "by_embedding_dim": self.vector_store.count_by_embedding_dim(),
                "inactive_chunks": int(self.vector_store.count_inactive()),
            }
        except Exception as exc:
            counts_error = _safe_error(exc)

        checkpoints: dict[str, Any] = {}
        try:
            checkpoints = {
                "last_full_index": self.checkpoint_store.get_run_summary(STATUS_LAST_FULL_INDEX_ID),
                "last_incremental_sync": self.checkpoint_store.get_run_summary(
                    STATUS_LAST_INCREMENTAL_SYNC_ID
                ),
                "change_stream": self.checkpoint_store.get_checkpoint_info(),
                "worker": self.checkpoint_store.get_worker_status(),
            }
        except Exception as exc:
            checkpoints = {"error": _safe_error(exc)}

        atlas_index: dict[str, Any]
        if not include_atlas_index:
            atlas_index = {"name": ATLAS_VECTOR_INDEX_NAME, "skipped": True}
        else:
            try:
                atlas_index = self.atlas_index_inspector(self.vector_store.collection)
            except Exception as exc:
                atlas_index = {
                    "name": ATLAS_VECTOR_INDEX_NAME,
                    "present": None,
                    "status": "UNKNOWN",
                    "error": _safe_error(exc),
                }

        status: dict[str, Any] = {
            "vector_db": self.vector_db_name,
            "collection": self.vector_store.collection_name,
            "checkpoint_collection": self.checkpoint_store.collection_name,
            "embedding_model": self.embedding_model,
            "embedding_dimensions": self.embedding_dimensions,
            "vector_counts": counts,
            "checkpoints": checkpoints,
            "atlas_vector_index": atlas_index,
        }
        if counts_error:
            status["vector_counts_error"] = counts_error
        return status
