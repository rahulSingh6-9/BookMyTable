"""Real-model contract test for intfloat/multilingual-e5-small (384 dims).

Uses the locally cached model (no test fixture downloads). Skips only when the
model cannot be loaded in the current environment.
"""
from __future__ import annotations

import numpy as np
import pytest

from vector.constants import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL_NAME
from vector.embedding import EmbeddingService

pytest.importorskip("sentence_transformers")


@pytest.fixture(scope="module")
def service():
    svc = EmbeddingService()
    try:
        svc.embed_query("warm up")
    except Exception as exc:  # model not cached and offline
        pytest.skip(f"real embedding model unavailable in this environment: {type(exc).__name__}")
    return svc


def _cosine(a, b) -> float:
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def test_real_model_produces_384_dim_normalized_vectors(service):
    assert EMBEDDING_MODEL_NAME == "intfloat/multilingual-e5-small"
    passages = service.embed_passages(
        [
            "Paneer Butter Masala is a creamy North Indian curry served with naan.",
            "Fresh salmon sushi rolls with avocado and sesame.",
        ]
    )
    assert passages.shape == (2, EMBEDDING_DIMENSIONS)
    assert passages.dtype == np.float32
    assert np.all(np.isfinite(passages))
    assert np.allclose(np.linalg.norm(passages, axis=1), 1.0, atol=1e-4)

    query = service.embed_query("creamy curry")
    assert len(query) == EMBEDDING_DIMENSIONS
    assert all(isinstance(value, float) for value in query)
    assert abs(float(np.linalg.norm(query)) - 1.0) < 1e-4


def test_real_model_query_passage_similarity_is_meaningful(service):
    passages = service.embed_passages(
        [
            "Paneer Butter Masala is a creamy North Indian curry served with naan.",
            "Fresh salmon sushi rolls with avocado and sesame.",
        ]
    )
    query = service.embed_query("creamy curry")
    curry_score = _cosine(query, passages[0])
    sushi_score = _cosine(query, passages[1])
    assert curry_score > sushi_score
    assert curry_score > 0.7
