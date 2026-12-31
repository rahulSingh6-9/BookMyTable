"""Liveness endpoint (no DB access)."""
from __future__ import annotations

from fastapi import APIRouter

from app.retrieval.schemas import HealthResponse
from app.retrieval.constants import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    VECTOR_COLLECTION_NAME,
    VECTOR_DB_NAME,
)

SERVICE_NAME = "bookmytable-vector-search"

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(
        status="ok",
        service=SERVICE_NAME,
        vector_db=VECTOR_DB_NAME,
        collection=VECTOR_COLLECTION_NAME,
        embedding_model=EMBEDDING_MODEL_NAME,
        embedding_dimensions=EMBEDDING_DIMENSIONS,
    )


__all__ = ["SERVICE_NAME", "router", "health"]
