"""Semantic search + vector pipeline status routes.

Dependencies are created lazily so importing this module (or running unit
tests with dependency overrides) never connects to MongoDB or loads the model.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.config import ConfigurationError, Settings, load_settings
from app.core.database import create_mongo_client, get_vector_db
from app.retrieval.schemas import SemanticSearchRequest, SemanticSearchResponse
from app.retrieval.checkpoint import CheckpointStore
from app.retrieval.embeddings import get_embedding_service
from app.retrieval.retriever import SemanticSearchService, SemanticSearchUnavailable
from app.retrieval.status_service import StatusService
from app.retrieval.vector_store import VectorStore

logger = logging.getLogger(__name__)

router = APIRouter()

_state_lock = threading.Lock()
_state: dict[str, Any] = {"settings": None, "client": None}


def reset_app_state() -> None:
    """Close the shared MongoClient and clear cached settings (shutdown/tests)."""
    global _state
    with _state_lock:
        client = _state.get("client")
        _state = {"settings": None, "client": None}
    if client is not None:
        try:
            client.close()
        except Exception:  # pragma: no cover
            pass


def _get_context() -> tuple[Settings, Any]:
    with _state_lock:
        settings = _state.get("settings")
        client = _state.get("client")
        if settings is None or client is None:
            try:
                settings = load_settings()
            except ConfigurationError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            client = create_mongo_client(settings)
            _state["settings"] = settings
            _state["client"] = client
        return settings, client


# --------------------------------------------------------------------------- #
# Dependency providers (overridable via app.dependency_overrides in tests)
# --------------------------------------------------------------------------- #
def get_search_service() -> SemanticSearchService:
    settings, client = _get_context()
    vector_db = get_vector_db(client, settings)
    store = VectorStore(vector_db, settings.vector_collection_name)
    return SemanticSearchService(store, get_embedding_service())


def get_status_service() -> StatusService:
    settings, client = _get_context()
    vector_db = get_vector_db(client, settings)
    store = VectorStore(vector_db, settings.vector_collection_name)
    checkpoints = CheckpointStore(
        vector_db,
        settings.checkpoint_collection_name,
        settings.checkpoint_id,
    )
    return StatusService(
        store,
        checkpoints,
        vector_db_name=settings.vector_db_name,
        embedding_model=settings.embedding_model,
        embedding_dimensions=settings.embedding_dimensions,
    )


@router.post("/search/semantic", response_model=SemanticSearchResponse, tags=["search"])
def semantic_search(
    payload: SemanticSearchRequest,
    service: SemanticSearchService = Depends(get_search_service),
) -> SemanticSearchResponse:
    try:
        results = service.search(
            payload.query,
            limit=payload.limit,
            restaurant_id=payload.restaurant_id,
            source_type=payload.source_type,
            city=payload.city,
            cuisine=payload.cuisine,
            active_only=payload.active_only,
            num_candidates=payload.num_candidates,
            min_score=payload.min_score,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SemanticSearchUnavailable as exc:
        logger.error("Semantic search unavailable: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail=(
                "Semantic search is temporarily unavailable. Verify that the Atlas vector "
                "search index is READY and that the embedding model is available."
            ),
        ) from exc
    return SemanticSearchResponse(query=payload.query, count=len(results), results=results)


@router.get("/vector/status", tags=["system"])
def vector_status(
    include_atlas_index: bool = Query(
        default=True,
        description="Set false to skip the Atlas Search index inspection (avoids search-index permissions).",
    ),
    service: StatusService = Depends(get_status_service),
) -> dict[str, Any]:
    try:
        return service.get_status(include_atlas_index=include_atlas_index)
    except Exception as exc:
        logger.error("Vector status unavailable: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Vector status is temporarily unavailable. Check the MongoDB connection and try again.",
        ) from exc


__all__ = [
    "router",
    "get_search_service",
    "get_status_service",
    "reset_app_state",
]
