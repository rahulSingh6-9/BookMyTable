"""E5 embedding wrapper: prefixes, batching, dimension & norm validation.

Model: intfloat/multilingual-e5-small (384 dimensions).
E5 convention:
  - documents/passages are embedded with the "passage: " prefix
  - search queries are embedded with the "query: " prefix
Vectors are always L2-normalized float32 arrays (cosine similarity == dot product).
"""
from __future__ import annotations

import threading
from typing import Iterable, Sequence

import numpy as np

from app.retrieval.constants import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    PASSAGE_PREFIX,
    QUERY_PREFIX,
)


class EmbeddingDimensionError(RuntimeError):
    """Raised when the model output does not match the pinned 384-dim contract."""


class EmbeddingService:
    """Lazy-loading wrapper around a SentenceTransformer model.

    `model_factory` is injectable so unit tests can verify prefixing,
    batching and validation without loading the real 199M-parameter model.
    """

    def __init__(
        self,
        model_name: str = EMBEDDING_MODEL_NAME,
        *,
        model_factory=None,
        expected_dimensions: int = EMBEDDING_DIMENSIONS,
    ) -> None:
        self.model_name = model_name
        self.expected_dimensions = expected_dimensions
        self._model_factory = model_factory
        self._model = None
        self._lock = threading.Lock()

    @property
    def model(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    factory = self._model_factory or self._default_factory
                    self._model = factory(self.model_name)
        return self._model

    @staticmethod
    def _default_factory(model_name: str):
        # Imported lazily so unit tests / the API process without search calls
        # do not pay torch's import cost.
        from sentence_transformers import SentenceTransformer

        return SentenceTransformer(model_name)

    # ------------------------------------------------------------------ #
    # Public embedding API
    # ------------------------------------------------------------------ #
    def embed_passages(self, texts: Sequence[str], batch_size: int = 32) -> np.ndarray:
        """Embed document chunks using the E5 `passage: ` prefix."""
        return self._embed_prefixed(texts, PASSAGE_PREFIX, batch_size)

    def embed_query(self, text: str) -> list[float]:
        """Embed a single search query using the E5 `query: ` prefix."""
        vectors = self._embed_prefixed([text], QUERY_PREFIX, 1)
        return vectors[0].astype(float).tolist()

    def embed_queries(self, texts: Sequence[str], batch_size: int = 32) -> np.ndarray:
        return self._embed_prefixed(texts, QUERY_PREFIX, batch_size)

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    def _embed_prefixed(self, texts: Sequence[str], prefix: str, batch_size: int) -> np.ndarray:
        items = list(texts)
        if not items:
            return np.zeros((0, self.expected_dimensions), dtype=np.float32)

        cleaned: list[str] = []
        for index, text in enumerate(items):
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"text at index {index} must be a non-empty string")
            cleaned.append(prefix + text.strip())

        batch = max(1, int(batch_size or 1))
        vectors = self.model.encode(
            cleaned,
            batch_size=batch,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        array = np.asarray(vectors, dtype=np.float32)
        if array.ndim != 2 or array.shape[0] != len(cleaned):
            raise EmbeddingDimensionError(
                f"Unexpected embedding shape {array.shape}; expected ({len(cleaned)}, {self.expected_dimensions})"
            )
        if array.shape[1] != self.expected_dimensions:
            raise EmbeddingDimensionError(
                f"Embedding dimension mismatch: model {self.model_name} returned {array.shape[1]}, "
                f"expected {self.expected_dimensions} (Atlas index is configured for {self.expected_dimensions})"
            )
        if not np.all(np.isfinite(array)):
            raise EmbeddingDimensionError("Embedding output contains NaN or infinite values")

        # Defensive re-normalization (the model is asked to normalize already).
        norms = np.linalg.norm(array, axis=1, keepdims=True)
        if np.any(norms <= 0):
            raise EmbeddingDimensionError("Embedding output contains a zero vector")
        array = array / norms
        return array.astype(np.float32, copy=False)


_embedding_singleton: EmbeddingService | None = None
_embedding_lock = threading.Lock()


def get_embedding_service() -> EmbeddingService:
    """Process-wide singleton (model loaded once per process)."""
    global _embedding_singleton
    if _embedding_singleton is None:
        with _embedding_lock:
            if _embedding_singleton is None:
                _embedding_singleton = EmbeddingService()
    return _embedding_singleton


def set_embedding_service(service: EmbeddingService | None) -> None:
    """Replace/clear the singleton (tests, or custom factory injection)."""
    global _embedding_singleton
    with _embedding_lock:
        _embedding_singleton = service


def embedding_to_list(vector: Iterable[float]) -> list[float]:
    return [float(value) for value in vector]
