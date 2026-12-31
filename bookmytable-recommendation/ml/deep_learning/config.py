"""Shared configuration for the Phase 6 Neural Collaborative Filtering model.

This module contains paths, the model/training configuration dataclass, the
validation-only hyperparameter grid, reproducibility helpers, and small file
utilities. It deliberately does not read any data file at import time, so it
is safe to import from tests and from the training/evaluation scripts.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"

USERS_PATH = DATA_DIR / "users.csv"
RESTAURANTS_PATH = DATA_DIR / "restaurants.csv"
TRAIN_PATH = DATA_DIR / "train_interactions.csv"
TEST_PATH = DATA_DIR / "test_interactions.csv"

MODEL_DIR = BASE_DIR / "models" / "deep_learning"
OUTPUT_DIR = BASE_DIR / "outputs" / "deep_learning"

NCF_BEST_PATH = MODEL_DIR / "ncf_best.pt"
NCF_BEST_METADATA_PATH = MODEL_DIR / "ncf_best_metadata.json"
NCF_VALIDATION_BEST_PATH = MODEL_DIR / "ncf_validation_best.pt"
NCF_VALIDATION_BEST_METADATA_PATH = (
    MODEL_DIR / "ncf_validation_best_metadata.json"
)

TRAINING_HISTORY_PATH = OUTPUT_DIR / "training_history.csv"
FINAL_TRAINING_HISTORY_PATH = OUTPUT_DIR / "final_training_history.csv"
HYPERPARAMETER_SEARCH_PATH = OUTPUT_DIR / "hyperparameter_search.csv"
EVALUATION_RESULTS_PATH = OUTPUT_DIR / "evaluation_results.csv"
PAIRED_COMPARISONS_PATH = OUTPUT_DIR / "paired_comparisons.csv"
PER_USER_RECOMMENDATIONS_PATH = (
    OUTPUT_DIR / "per_user_recommendations.csv"
)


# ==================================
# 2. SHARED EVALUATION CONSTANTS
# ==================================

K = 5
RELEVANCE_THRESHOLD = 4
DEFAULT_SEED = 42


# ==================================
# 3. MODEL / TRAINING CONFIGURATION
# ==================================

@dataclass(frozen=True)
class NCFConfig:
    """One NeuMF configuration.

    The defaults are intentionally small: the dataset has 100 users, 50
    restaurants, and 239 training interactions. A large model would memorise
    the training rows immediately.
    """

    config_id: str = "C1"
    gmf_dim: int = 8
    mlp_dim: int = 16
    mlp_layers: tuple[int, ...] = (32, 16)
    dropout: float = 0.2
    learning_rate: float = 1e-3
    weight_decay: float = 1e-5
    batch_size: int = 256
    num_negatives: int = 4
    max_epochs: int = 100
    patience: int = 10
    seed: int = DEFAULT_SEED

    def __post_init__(self) -> None:
        # JSON stores tuples as lists, so normalise after loading.
        object.__setattr__(
            self,
            "mlp_layers",
            tuple(int(layer) for layer in self.mlp_layers),
        )

        if self.gmf_dim < 1 or self.mlp_dim < 1:
            raise ValueError("Embedding dimensions must be positive")

        if not self.mlp_layers:
            raise ValueError("At least one MLP hidden layer is required")

        if any(layer < 1 for layer in self.mlp_layers):
            raise ValueError("MLP hidden layers must be positive")

        if not 0.0 <= self.dropout < 1.0:
            raise ValueError("Dropout must be in [0, 1)")

        if self.learning_rate <= 0:
            raise ValueError("Learning rate must be positive")

        if self.weight_decay < 0:
            raise ValueError("Weight decay cannot be negative")

        if self.batch_size < 1:
            raise ValueError("Batch size must be positive")

        if self.num_negatives < 1:
            raise ValueError("At least one negative sample is required")

        if self.max_epochs < 1 or self.patience < 1:
            raise ValueError("max_epochs and patience must be positive")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, values: dict[str, Any]) -> "NCFConfig":
        return cls(**values)


# Validation-only grid. Test data is never consulted to build or run it.
GRID_CONFIGS: tuple[NCFConfig, ...] = (
    NCFConfig(config_id="C1"),
    NCFConfig(
        config_id="C2",
        gmf_dim=16,
        mlp_dim=32,
        mlp_layers=(64, 32),
    ),
    NCFConfig(config_id="C3", dropout=0.0),
    NCFConfig(
        config_id="C4",
        dropout=0.3,
        learning_rate=5e-4,
    ),
    NCFConfig(
        config_id="C5",
        gmf_dim=4,
        mlp_dim=8,
        mlp_layers=(16, 8),
        dropout=0.1,
    ),
    NCFConfig(config_id="C6", num_negatives=8),
)


# ==================================
# 4. REPRODUCIBILITY / DEVICE
# ==================================

def seed_everything(seed: int = DEFAULT_SEED) -> None:
    """Seed Python, NumPy, and PyTorch for reproducible CPU training."""

    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)

    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def select_device(preference: str = "auto") -> torch.device:
    """Choose CUDA when available, otherwise CPU."""

    if preference == "cpu":
        return torch.device("cpu")

    if preference == "cuda":
        if not torch.cuda.is_available():
            raise RuntimeError(
                "CUDA was requested but is not available in this environment"
            )
        return torch.device("cuda")

    if preference == "auto":
        return torch.device(
            "cuda" if torch.cuda.is_available() else "cpu"
        )

    raise ValueError(f"Unknown device preference: {preference}")


def ensure_output_dirs(
    model_dir: Path = MODEL_DIR,
    output_dir: Path = OUTPUT_DIR,
) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)


# ==================================
# 5. FILE INTEGRITY
# ==================================

def sha256_file(path: Path) -> str:
    """Return the SHA-256 digest of a file, read in binary chunks."""

    digest = hashlib.sha256()

    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()
