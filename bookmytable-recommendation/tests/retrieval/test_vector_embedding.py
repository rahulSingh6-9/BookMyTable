"""Unit tests for the E5 embedding wrapper (fake SentenceTransformer model)."""
from __future__ import annotations

import numpy as np
import pytest

from vector.embedding import (
    EmbeddingDimensionError,
    EmbeddingService,
    get_embedding_service,
    set_embedding_service,
)
from vector.constants import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    PASSAGE_PREFIX,
    QUERY_PREFIX,
)


class FakeSTModel:
    """Mimics SentenceTransformer.encode while recording inputs."""

    def __init__(self, dims: int = EMBEDDING_DIMENSIONS, *, scale: float = 1.0, nan: bool = False, zeros: bool = False, short_rows: bool = False):
        self.dims = dims
        self.scale = scale
        self.nan = nan
        self.zeros = zeros
        self.short_rows = short_rows
        self.calls: list[dict] = []

    def encode(self, sentences, **kwargs):
        self.calls.append({"sentences": list(sentences), "kwargs": dict(kwargs)})
        rows = len(sentences) - (1 if self.short_rows and len(sentences) > 1 else 0)
        matrix = np.zeros((rows, self.dims), dtype=np.float32)
        for row in range(rows):
            matrix[row, row % self.dims] = 1.0
        if self.zeros:
            matrix[:] = 0.0
        if self.nan:
            matrix[0, 0] = np.nan
        if self.scale != 1.0:
            matrix = matrix * self.scale
        return matrix


def make_service(model, **kwargs):
    created: list[str] = []

    def factory(name: str):
        created.append(name)
        return model

    service = EmbeddingService(model_factory=factory, **kwargs)
    return service, created


def test_model_is_loaded_lazily_once_and_default_name_is_pinned():
    model = FakeSTModel()
    service, created = make_service(model)
    assert created == []
    assert service.model_name == EMBEDDING_MODEL_NAME
    assert service.expected_dimensions == 384
    service.embed_passages(["first"])
    service.embed_passages(["second"])
    service.embed_query("third")
    assert created == [EMBEDDING_MODEL_NAME]


def test_passages_use_passage_prefix_and_sentence_transformer_options():
    model = FakeSTModel()
    service, _ = make_service(model)
    vectors = service.embed_passages(["  Paneer curry  ", "Naan"], batch_size=8)
    assert vectors.shape == (2, EMBEDDING_DIMENSIONS)
    assert vectors.dtype == np.float32
    call = model.calls[0]
    assert call["sentences"] == [f"{PASSAGE_PREFIX}Paneer curry", f"{PASSAGE_PREFIX}Naan"]
    assert call["kwargs"]["normalize_embeddings"] is True
    assert call["kwargs"]["convert_to_numpy"] is True
    assert call["kwargs"]["show_progress_bar"] is False
    assert call["kwargs"]["batch_size"] == 8
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-6)


def test_query_uses_query_prefix_and_returns_python_floats():
    model = FakeSTModel()
    service, _ = make_service(model)
    vector = service.embed_query("  best biryani  ")
    assert model.calls[0]["sentences"] == [f"{QUERY_PREFIX}best biryani"]
    assert isinstance(vector, list)
    assert len(vector) == EMBEDDING_DIMENSIONS
    assert all(isinstance(value, float) for value in vector)
    assert abs(float(np.linalg.norm(vector)) - 1.0) < 1e-6


def test_query_and_passage_embeddings_are_distinct_for_same_text():
    model = FakeSTModel()
    service, _ = make_service(model)
    passage = service.embed_passages(["biryani"])[0]
    query = np.asarray(service.embed_query("biryani"))
    # FakeSTModel maps the first row to the first basis vector regardless of input,
    # so instead assert the actual input strings sent to the model differ by prefix.
    sent_passage = model.calls[0]["sentences"][0]
    sent_query = model.calls[1]["sentences"][0]
    assert sent_passage == f"{PASSAGE_PREFIX}biryani"
    assert sent_query == f"{QUERY_PREFIX}biryani"
    assert passage.shape == (EMBEDDING_DIMENSIONS,) and query.shape == (EMBEDDING_DIMENSIONS,)


def test_output_is_renormalized_defensively():
    model = FakeSTModel(scale=5.0)
    service, _ = make_service(model)
    vectors = service.embed_passages(["x", "y"])
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-6)


def test_empty_input_returns_empty_matrix_without_loading_model():
    model = FakeSTModel()
    service, created = make_service(model)
    vectors = service.embed_passages([])
    assert vectors.shape == (0, EMBEDDING_DIMENSIONS)
    assert vectors.dtype == np.float32
    assert model.calls == []
    assert created == []


@pytest.mark.parametrize("text", ["", "   ", None, 123])
def test_invalid_text_rejected(text):
    service, _ = make_service(FakeSTModel())
    with pytest.raises(ValueError):
        service.embed_passages([text])


def test_wrong_dimensions_rejected():
    service, _ = make_service(FakeSTModel(dims=768))
    with pytest.raises(EmbeddingDimensionError, match="dimension mismatch"):
        service.embed_passages(["hello"])


def test_wrong_row_count_rejected():
    service, _ = make_service(FakeSTModel(short_rows=True))
    with pytest.raises(EmbeddingDimensionError):
        service.embed_passages(["a", "b"])


def test_nan_and_zero_vectors_rejected():
    with_nan, _ = make_service(FakeSTModel(nan=True))
    with pytest.raises(EmbeddingDimensionError, match="NaN"):
        with_nan.embed_passages(["a"])
    with_zeros, _ = make_service(FakeSTModel(zeros=True))
    with pytest.raises(EmbeddingDimensionError, match="zero vector"):
        with_zeros.embed_query("a")


def test_singleton_get_and_set():
    original = get_embedding_service()
    assert get_embedding_service() is original
    replacement = EmbeddingService(model_factory=lambda name: FakeSTModel())
    try:
        set_embedding_service(replacement)
        assert get_embedding_service() is replacement
    finally:
        set_embedding_service(None)
        restored = get_embedding_service()
        assert restored is not replacement
        set_embedding_service(original)
