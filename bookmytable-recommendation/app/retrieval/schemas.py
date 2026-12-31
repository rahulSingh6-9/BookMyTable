"""Pydantic request/response schemas for the Vector Search API."""
from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.retrieval.constants import SOURCE_TYPES
from app.retrieval.retriever import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_NUM_CANDIDATES,
    MAX_QUERY_CHARS,
)

_RESTAURANT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class SemanticSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(
        min_length=1,
        max_length=MAX_QUERY_CHARS,
        description="Natural-language search query (embedded with the E5 `query: ` prefix).",
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    restaurant_id: str | None = Field(default=None, min_length=1, max_length=64)
    source_type: str | None = Field(default=None, description="Optional chunk source type filter.")
    city: str | None = Field(default=None, min_length=1, max_length=80)
    cuisine: str | None = Field(default=None, min_length=1, max_length=80)
    active_only: bool = Field(
        default=True,
        description="When true (default) only active/approved content is returned.",
    )
    num_candidates: int | None = Field(default=None, ge=1, le=MAX_NUM_CANDIDATES)
    min_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional minimum Atlas vectorSearchScore (0..1 for cosine).",
    )

    @field_validator("source_type")
    @classmethod
    def _validate_source_type(cls, value: str | None) -> str | None:
        if value is not None and value not in SOURCE_TYPES:
            raise ValueError(f"source_type must be one of: {', '.join(SOURCE_TYPES)}")
        return value

    @field_validator("restaurant_id")
    @classmethod
    def _validate_restaurant_id(cls, value: str | None) -> str | None:
        if value is not None and not _RESTAURANT_ID_RE.match(value):
            raise ValueError("restaurant_id must be 1-64 characters of letters, digits, '_' or '-'")
        return value

    @model_validator(mode="after")
    def _validate_candidates(self) -> "SemanticSearchRequest":
        if self.num_candidates is not None and self.num_candidates < self.limit:
            raise ValueError("num_candidates must be greater than or equal to limit")
        return self


class SearchResultItem(BaseModel):
    chunk_id: str
    score: float
    restaurant_id: str | None = None
    source_type: str
    source_id: str | None = None
    chunk_index: int | None = None
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class SemanticSearchResponse(BaseModel):
    query: str
    count: int
    results: list[SearchResultItem]


class HealthResponse(BaseModel):
    status: str
    service: str
    vector_db: str
    collection: str
    embedding_model: str
    embedding_dimensions: int
