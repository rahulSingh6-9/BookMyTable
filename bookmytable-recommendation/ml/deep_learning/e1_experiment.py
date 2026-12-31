"""Phase 6.1 E1 — weighted positive label experiment for NeuMF.

Scope (E1 only):

* E1a_binary     : binary control, target = 1 when interaction_weight > 0
* E1b_k0/k1/k2/k4: same targets, BCE sample weight = 1 + k * 1[weight >= 4]
* E1c_strong_only: diagnostic only, positives restricted to weight >= 4

The existing C6 NeuMF architecture, seed, negative ratio, split, validation
protocol, active-item universe, K and test relevance threshold are unchanged.
This module never imports test data in the train/validation path: ``main_train``
uses ``load_training_only_data`` only. ``main_evaluate`` is a separate command
that may be run once, after validation selection, and refuses to overwrite its
own test outputs.

Commands (from project root):

    .\\venv\\Scripts\\python.exe -m ml.deep_learning.e1_experiment train
    .\\venv\\Scripts\\python.exe -m ml.deep_learning.e1_experiment evaluate
    .\\venv\\Scripts\\python.exe -m ml.deep_learning.e1_experiment finalize
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F
from torch import nn
from torch.utils.data import DataLoader, Dataset

BASE_DIR = Path(__file__).resolve().parents[2]

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ml.deep_learning.config import (  # noqa: E402
    DATA_DIR,
    DEFAULT_SEED,
    GRID_CONFIGS,
    K,
    NCFConfig,
    OUTPUT_DIR,
    RELEVANCE_THRESHOLD,
    ensure_output_dirs,
    seed_everything,
    select_device,
    sha256_file,
)
from ml.deep_learning.dataset import (  # noqa: E402
    IDMapper,
    NCFDataset,
    get_active_restaurant_ids,
    load_training_only_data,
    split_train_validation,
)
from ml.deep_learning.negative_sampling import (  # noqa: E402
    build_validation_universes,
    sample_training_examples,
)
from ml.deep_learning.ncf_model import (  # noqa: E402
    build_model,
    load_checkpoint,
    save_checkpoint,
)
from ml.deep_learning.train_ncf import (  # noqa: E402
    ValidationEvaluator,
    train_one_epoch,
)
from ml.evaluation.ranking_utils import (  # noqa: E402
    aggregate_metrics,
    bootstrap_ci,
    bootstrap_paired_difference_ci,
    build_candidate_universe,
    build_ground_truth,
    calculate_metrics,
    get_positive_seen_ids,
    load_data,
    recommendation_coverage,
    top_k_recommendations,
    validate_recommendation_list,
    verify_no_train_test_overlap,
    verify_temporal_order,
)


# ==================================
# 1. PATHS / PROTECTED ARTIFACTS
# ==================================

E1_MODEL_DIR = BASE_DIR / "models" / "phase_6_1" / "e1"
E1_OUTPUT_DIR = BASE_DIR / "outputs" / "phase_6_1" / "e1"

BEFORE_HASH_PATH = E1_OUTPUT_DIR / "baseline_hashes_before.json"
AFTER_HASH_PATH = E1_OUTPUT_DIR / "baseline_hashes_after.json"

EXPERIMENT_CONFIGS_PATH = E1_OUTPUT_DIR / "experiment_configs.csv"
TRAINING_HISTORY_PATH = E1_OUTPUT_DIR / "training_history.csv"
VALIDATION_RESULTS_PATH = E1_OUTPUT_DIR / "validation_results.csv"
VALIDATION_PER_USER_PATH = E1_OUTPUT_DIR / "validation_per_user_ndcg.csv"
FINAL_HISTORY_PATH = E1_OUTPUT_DIR / "final_training_history.csv"
SELECTION_PATH = E1_OUTPUT_DIR / "selection.json"
TEST_RESULTS_PATH = E1_OUTPUT_DIR / "test_results.csv"
PAIRED_COMPARISONS_PATH = E1_OUTPUT_DIR / "paired_comparisons.csv"
E1_PER_USER_PATH = E1_OUTPUT_DIR / "per_user_recommendations.csv"

SELECTED_CHECKPOINT_PATH = E1_MODEL_DIR / "e1_selected.pt"
SELECTED_METADATA_PATH = E1_MODEL_DIR / "e1_selected_metadata.json"

PROTECTED_RELATIVE_PATHS: tuple[str, ...] = (
    "models/deep_learning/ncf_best.pt",
    "models/deep_learning/ncf_best_metadata.json",
    "models/deep_learning/ncf_validation_best.pt",
    "models/deep_learning/ncf_validation_best_metadata.json",
    "outputs/deep_learning/evaluation_results.csv",
    "outputs/deep_learning/hyperparameter_search.csv",
    "outputs/deep_learning/paired_comparisons.csv",
    "outputs/deep_learning/per_user_recommendations.csv",
    "outputs/deep_learning/training_history.csv",
    "outputs/deep_learning/final_training_history.csv",
    "datasets/processed/train_interactions.csv",
    "datasets/processed/test_interactions.csv",
    "datasets/processed/ranking_model_evaluation.csv",
    "datasets/processed/restaurant_ranking_features.csv",
    "datasets/processed/users.csv",
    "datasets/processed/restaurants.csv",
    "ml/deep_learning/train_ncf.py",
    "ml/deep_learning/evaluate_ncf.py",
    "ml/deep_learning/config.py",
    "ml/deep_learning/dataset.py",
    "ml/deep_learning/negative_sampling.py",
    "ml/deep_learning/ncf_model.py",
    "ml/deep_learning/inference.py",
    "ml/evaluation/ranking_utils.py",
    "ml/evaluation/PHASE_5_EVALUATION_REPORT.md",
    "ml/evaluation/PHASE_6_1_AUDIT_AND_IMPROVEMENT_PLAN.md",
)


def sha256_relative(relative_path: str) -> str:
    return sha256_file(BASE_DIR / relative_path)


def verify_baseline_hashes(strict: bool = True) -> dict[str, Any]:
    """Compare protected artifacts with the pre-implementation hash record."""

    if not BEFORE_HASH_PATH.exists():
        raise FileNotFoundError(
            "Before-hash record is missing: " f"{BEFORE_HASH_PATH}"
        )

    with BEFORE_HASH_PATH.open("r", encoding="utf-8") as handle:
        before = json.load(handle)

    missing = set(PROTECTED_RELATIVE_PATHS) - set(before)
    if missing:
        raise ValueError(
            "Before-hash record is incomplete: " f"{sorted(missing)}"
        )

    after = {
        relative_path: sha256_relative(relative_path)
        for relative_path in PROTECTED_RELATIVE_PATHS
    }
    changed = sorted(
        path for path in PROTECTED_RELATIVE_PATHS
        if before[path] != after[path]
    )

    result = {
        "checked_utc": datetime.now(timezone.utc).isoformat(),
        "checked_files": len(PROTECTED_RELATIVE_PATHS),
        "changed_files": changed,
        "all_unchanged": not changed,
        "before": before,
        "after": after,
    }

    AFTER_HASH_PATH.parent.mkdir(parents=True, exist_ok=True)
    with AFTER_HASH_PATH.open("w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, sort_keys=True)

    if changed and strict:
        raise RuntimeError(
            "Protected baseline artifacts changed: " + ", ".join(changed)
        )

    return result


# ==================================
# 2. EXPERIMENT SPECIFICATIONS
# ==================================

E1_SPECS: tuple[dict[str, Any], ...] = (
    {
        "experiment_id": "E1a_binary",
        "label_strategy": "binary_control",
        "k": 0,
        "strong_only": False,
        "use_weighted_loss": False,
        "eligible_for_selection": True,
        "note": "Existing Phase 6 behavior: weight>0 => label 1, plain BCE mean.",
    },
    {
        "experiment_id": "E1b_k0",
        "label_strategy": "weighted_bce",
        "k": 0,
        "strong_only": False,
        "use_weighted_loss": True,
        "eligible_for_selection": True,
        "note": "All sample weights are 1; must match binary control behavior.",
    },
    {
        "experiment_id": "E1b_k1",
        "label_strategy": "weighted_bce",
        "k": 1,
        "strong_only": False,
        "use_weighted_loss": True,
        "eligible_for_selection": True,
        "note": "Strong positives have sample weight 2.",
    },
    {
        "experiment_id": "E1b_k2",
        "label_strategy": "weighted_bce",
        "k": 2,
        "strong_only": False,
        "use_weighted_loss": True,
        "eligible_for_selection": True,
        "note": "Strong positives have sample weight 3.",
    },
    {
        "experiment_id": "E1b_k4",
        "label_strategy": "weighted_bce",
        "k": 4,
        "strong_only": False,
        "use_weighted_loss": True,
        "eligible_for_selection": True,
        "note": "Strong positives have sample weight 5.",
    },
    {
        "experiment_id": "E1c_strong_only",
        "label_strategy": "strong_only_diagnostic",
        "k": 0,
        "strong_only": True,
        "use_weighted_loss": False,
        "eligible_for_selection": False,
        "note": (
            "Diagnostic only: positives restricted to weight>=4; leaves warm "
            "users without any training example and is not eligible to win."
        ),
    },
)


def c6_config(seed: int = DEFAULT_SEED) -> NCFConfig:
    """Return the unchanged C6 architecture with the requested seed."""

    base = next(
        config for config in GRID_CONFIGS
        if config.config_id == "C6"
    )
    return replace(base, seed=seed)


def strong_pair_set(df: pd.DataFrame) -> set[tuple[str, str]]:
    strong = df[df["interaction_weight"] >= RELEVANCE_THRESHOLD]
    return set(zip(
        strong["user_id"].astype(str),
        strong["restaurant_id"].astype(str),
    ))


def build_sample_weights(
    examples: pd.DataFrame,
    strong_pairs: set[tuple[str, str]],
    k: int,
) -> np.ndarray:
    """Return ``1 + k * I(positive AND training weight >= 4)`` per example.

    Weak positives and all sampled negatives keep weight 1. The binary target
    is never altered.
    """

    if k < 0:
        raise ValueError("k must be non-negative")

    pairs = zip(
        examples["user_id"].astype(str),
        examples["restaurant_id"].astype(str),
    )
    labels = examples["label"].to_numpy()
    weights = np.ones(len(examples), dtype=np.float64)

    for index, (pair, label) in enumerate(zip(pairs, labels)):
        if float(label) == 1.0 and pair in strong_pairs:
            weights[index] = 1.0 + float(k)

    return weights


def build_e1_examples(
    fit_source: pd.DataFrame,
    all_train_df: pd.DataFrame,
    active_ids: list[str],
    k: int,
    seed: int,
    num_negatives: int = 8,
    strong_only: bool = False,
) -> tuple[pd.DataFrame, np.ndarray, set[tuple[str, str]]]:
    """Build identical negatives for comparable variants and their weights."""

    source = fit_source.copy()

    if strong_only:
        source = source[
            source["interaction_weight"] >= RELEVANCE_THRESHOLD
        ].copy()

    if source.empty:
        raise ValueError("No positive training rows for this label strategy")

    examples = sample_training_examples(
        fit_df=source,
        all_train_df=all_train_df,
        active_restaurant_ids=active_ids,
        num_negatives=num_negatives,
        seed=seed,
    )
    strong_pairs = strong_pair_set(source)
    weights = build_sample_weights(examples, strong_pairs, k)

    return examples, weights, strong_pairs


def example_diagnostics(
    examples: pd.DataFrame,
    mapper: IDMapper,
    all_train_df: pd.DataFrame,
    fit_source: pd.DataFrame,
    strong_pairs: set[tuple[str, str]],
) -> dict[str, Any]:
    """Quantify untrained embeddings and label-strategy coverage."""

    trained_users = set(examples["user_id"].astype(str))
    trained_items = set(examples["restaurant_id"].astype(str))
    warm_users = set(
        all_train_df.loc[
            all_train_df["interaction_weight"] > 0,
            "user_id",
        ].astype(str)
    )
    cold_users = (
        set(mapper.user_ids)
        - set(all_train_df["user_id"].astype(str))
    )
    strong_fit_users = set(
        fit_source.loc[
            fit_source["interaction_weight"] >= RELEVANCE_THRESHOLD,
            "user_id",
        ].astype(str)
    )

    return {
        "training_examples": int(len(examples)),
        "positive_examples": int((examples["label"] == 1).sum()),
        "strong_positive_examples": sum(
            1
            for label, pair in zip(
                examples["label"].to_numpy(),
                zip(
                    examples["user_id"].astype(str),
                    examples["restaurant_id"].astype(str),
                ),
            )
            if float(label) == 1.0 and pair in strong_pairs
        ),
        "negative_examples": int((examples["label"] == 0).sum()),
        "users_represented": int(len(trained_users)),
        "restaurants_represented": int(len(trained_items)),
        "cold_users_no_training_rows": sorted(cold_users),
        "warm_users_without_any_example": sorted(warm_users - trained_users),
        "users_with_strong_fit_positive": sorted(strong_fit_users),
        "items_without_any_example": sorted(
            set(mapper.restaurant_ids) - trained_items
        ),
    }


# ==================================
# 3. WEIGHTED BCE + DATASET
# ==================================

class WeightedNCFDataset(Dataset):
    """Pointwise examples carrying a per-example BCE sample weight."""

    def __init__(
        self,
        user_indices: list[int] | np.ndarray,
        item_indices: list[int] | np.ndarray,
        labels: list[int] | np.ndarray,
        weights: list[float] | np.ndarray,
    ) -> None:
        users = np.asarray(user_indices, dtype=np.int64)
        items = np.asarray(item_indices, dtype=np.int64)
        targets = np.asarray(labels, dtype=np.float32)
        sample_weights = np.asarray(weights, dtype=np.float32)

        if not (users.shape == items.shape == targets.shape == sample_weights.shape):
            raise ValueError(
                "User indices, item indices, labels and weights must have "
                "the same shape"
            )
        if users.size == 0:
            raise ValueError("Cannot create an empty WeightedNCFDataset")
        if np.any(users < 0) or np.any(items < 0):
            raise ValueError("Indices must be non-negative")
        if not np.isin(targets, [0.0, 1.0]).all():
            raise ValueError("Labels must be binary")
        if not np.isfinite(sample_weights).all() or np.any(sample_weights < 0):
            raise ValueError("Sample weights must be finite and non-negative")

        self.user_indices = torch.as_tensor(users, dtype=torch.long)
        self.item_indices = torch.as_tensor(items, dtype=torch.long)
        self.labels = torch.as_tensor(targets, dtype=torch.float32)
        self.weights = torch.as_tensor(sample_weights, dtype=torch.float32)

    def __len__(self) -> int:
        return int(self.user_indices.shape[0])

    def __getitem__(
        self,
        index: int,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        return (
            self.user_indices[index],
            self.item_indices[index],
            self.labels[index],
            self.weights[index],
        )


def weighted_bce_with_logits(
    logits: torch.Tensor,
    targets: torch.Tensor,
    weights: torch.Tensor | np.ndarray,
) -> torch.Tensor:
    """Sample-weighted BCE: weight each per-example loss, then average.

    Equivalent to ``F.binary_cross_entropy_with_logits(logits, targets)``
    when every weight is 1. The binary target is never modified.
    """

    per_example = F.binary_cross_entropy_with_logits(
        logits,
        targets,
        reduction="none",
    )
    sample_weights = torch.as_tensor(
        weights,
        dtype=per_example.dtype,
        device=per_example.device,
    )

    if sample_weights.shape != per_example.shape:
        raise ValueError(
            "Weights must have the same shape as per-example losses"
        )

    total_weight = sample_weights.sum()
    if float(total_weight.item()) <= 0.0:
        raise ValueError("Total sample weight must be positive")

    return (per_example * sample_weights).sum() / total_weight


def train_one_epoch_weighted(
    model: NCFModel,
    loader: DataLoader,
    optimizer: torch.optim.Optimizer,
    device: torch.device,
    max_grad_norm: float = 1.0,
) -> float:
    """One training epoch with per-example weighted BCE reduction."""

    model.train()
    total_loss = 0.0
    total_examples = 0

    for user_batch, item_batch, label_batch, weight_batch in loader:
        user_batch = user_batch.to(device)
        item_batch = item_batch.to(device)
        label_batch = label_batch.to(device)
        weight_batch = weight_batch.to(device)

        optimizer.zero_grad(set_to_none=True)
        logits = model(user_batch, item_batch)
        loss = weighted_bce_with_logits(
            logits,
            label_batch,
            weight_batch,
        )
        loss.backward()

        if max_grad_norm > 0:
            torch.nn.utils.clip_grad_norm_(
                model.parameters(),
                max_grad_norm,
            )

        optimizer.step()

        batch_size = int(label_batch.shape[0])
        total_loss += float(loss.item()) * batch_size
        total_examples += batch_size

    if total_examples == 0:
        raise ValueError("Weighted training loader produced no examples")

    return total_loss / total_examples


def build_weighted_dataset(
    examples: pd.DataFrame,
    weights: np.ndarray,
    mapper: IDMapper,
) -> WeightedNCFDataset:
    return WeightedNCFDataset(
        user_indices=[
            mapper.user_index(str(value))
            for value in examples["user_id"].astype(str)
        ],
        item_indices=[
            mapper.restaurant_index(str(value))
            for value in examples["restaurant_id"].astype(str)
        ],
        labels=examples["label"].astype(int).tolist(),
        weights=weights,
    )


def build_dataset_for_spec(
    examples: pd.DataFrame,
    weights: np.ndarray,
    mapper: IDMapper,
    use_weighted_loss: bool,
) -> Dataset:
    """Use the original 3-tensor Dataset for plain BCE, 4-tensor for weighted."""

    user_indices = [
        mapper.user_index(str(value))
        for value in examples["user_id"].astype(str)
    ]
    item_indices = [
        mapper.restaurant_index(str(value))
        for value in examples["restaurant_id"].astype(str)
    ]
    labels = examples["label"].astype(int).tolist()

    if use_weighted_loss:
        return WeightedNCFDataset(
            user_indices,
            item_indices,
            labels,
            weights,
        )

    return NCFDataset(user_indices, item_indices, labels)


# ==================================
# 4. VALIDATION HELPERS
# ==================================

def validation_ndcg_values(
    model: NCFModel,
    universes: list[dict[str, object]],
    mapper: IDMapper,
    device: torch.device,
) -> np.ndarray:
    """Per-user validation NDCG@5 for the 13 strong validation users.

    Uses the same ranking rule as ValidationEvaluator: score descending,
    restaurant ID ascending for ties; one relevant item per universe.
    """

    model.eval()
    values: list[float] = []

    with torch.no_grad():
        for universe in universes:
            if not bool(universe["strong"]):
                continue

            candidates = list(universe["candidates"])
            relevant_id = str(universe["restaurant_id"])
            user_index = mapper.user_index(str(universe["user_id"]))
            item_indices = [
                mapper.restaurant_index(str(item)) for item in candidates
            ]

            user_tensor = torch.full(
                (len(item_indices),),
                user_index,
                dtype=torch.long,
                device=device,
            )
            item_tensor = torch.as_tensor(
                item_indices,
                dtype=torch.long,
                device=device,
            )
            scores = (
                model.predict_proba(user_tensor, item_tensor)
                .cpu()
                .numpy()
                .astype(float)
            )

            order = sorted(
                range(len(candidates)),
                key=lambda index: (
                    -float(scores[index]),
                    candidates[index],
                ),
            )
            top_k = [candidates[index] for index in order[:K]]
            values.append(
                calculate_metrics(top_k, {relevant_id}, k=K)["ndcg"]
            )

    if not values:
        raise ValueError("No strong validation users")

    return np.asarray(values, dtype=float)


def run_e1_configuration(
    spec: dict[str, Any],
    dataset: Dataset,
    evaluator: ValidationEvaluator,
    mapper: IDMapper,
    device: torch.device,
    config: NCFConfig,
    diagnostics: dict[str, Any],
    seed: int = DEFAULT_SEED,
    verbose: bool = True,
) -> tuple[NCFModel, pd.DataFrame, dict[str, Any], np.ndarray]:
    """Train one E1 variant with unchanged early-stopping logic."""

    seed_everything(seed)
    generator = torch.Generator()
    generator.manual_seed(seed)

    loader = DataLoader(
        dataset,
        batch_size=config.batch_size,
        shuffle=True,
        generator=generator,
        num_workers=0,
        drop_last=False,
    )

    model = build_model(
        mapper.num_users,
        mapper.num_restaurants,
        config,
    ).to(device)
    optimizer = torch.optim.Adam(
        model.parameters(),
        lr=config.learning_rate,
        weight_decay=config.weight_decay,
    )
    plain_loss = nn.BCEWithLogitsLoss()

    best_auc = -np.inf
    best_epoch = 0
    best_state: dict[str, torch.Tensor] | None = None
    best_metrics: dict[str, float] | None = None
    best_train_loss = 0.0
    best_ndcg = -np.inf
    best_ndcg_epoch = 0
    epochs_without_improvement = 0
    start_time = time.perf_counter()
    epochs_run = 0
    history_rows: list[dict[str, Any]] = []

    for epoch in range(1, config.max_epochs + 1):
        if spec["use_weighted_loss"]:
            train_loss = train_one_epoch_weighted(
                model,
                loader,
                optimizer,
                device,
            )
        else:
            train_loss = train_one_epoch(
                model,
                loader,
                optimizer,
                plain_loss,
                device,
            )

        validation = evaluator.evaluate(model)
        epochs_run = epoch

        if validation["ndcg@5"] > best_ndcg:
            best_ndcg = float(validation["ndcg@5"])
            best_ndcg_epoch = epoch

        improved = validation["auc"] > best_auc + 1e-12
        if improved:
            best_auc = float(validation["auc"])
            best_epoch = epoch
            best_train_loss = train_loss
            best_metrics = dict(validation)
            best_state = {
                key: value.detach().cpu().clone()
                for key, value in model.state_dict().items()
            }
            epochs_without_improvement = 0
        else:
            epochs_without_improvement += 1

        history_rows.append({
            "Experiment_ID": spec["experiment_id"],
            "Epoch": epoch,
            "Train_Loss": train_loss,
            "Val_Loss": validation["loss"],
            "Val_AUC": validation["auc"],
            "Val_NDCG@5": validation["ndcg@5"],
            "Val_HR@5": validation["hr@5"],
            "Val_MRR": validation["mrr@5"],
            "Epochs_Without_Improvement": epochs_without_improvement,
            "Sample_Weight_Strong": 1.0 + float(spec["k"]),
            "Training_Examples": diagnostics["training_examples"],
            "Strong_Positive_Examples": (
                diagnostics["strong_positive_examples"]
            ),
        })

        if verbose:
            print(
                f"  epoch {epoch:03d} | train {train_loss:.4f} | "
                f"val {validation['loss']:.4f} | "
                f"auc {validation['auc']:.4f} | "
                f"ndcg@5 {validation['ndcg@5']:.4f} | "
                f"hr@5 {validation['hr@5']:.4f}"
                + (" *" if improved else "")
            )

        if epochs_without_improvement >= config.patience:
            break

    elapsed = time.perf_counter() - start_time

    if best_state is None or best_metrics is None:
        raise RuntimeError(
            f"Configuration {spec['experiment_id']} never improved"
        )

    model.load_state_dict(best_state)
    model.eval()
    val_ndcg_values = validation_ndcg_values(
        model,
        evaluator.universes,
        mapper,
        device,
    )

    summary: dict[str, Any] = {
        "Experiment_ID": spec["experiment_id"],
        "Label_Strategy": spec["label_strategy"],
        "K": spec["k"],
        "Strong_Only": spec["strong_only"],
        "Use_Weighted_Loss": spec["use_weighted_loss"],
        "Eligible_For_Selection": spec["eligible_for_selection"],
        "Parameters": model.count_parameters(),
        "Best_Epoch": best_epoch,
        "Best_NDCG_Epoch": best_ndcg_epoch,
        "Epochs_Run": epochs_run,
        "Best_Val_AUC": best_metrics["auc"],
        "Best_Val_NDCG@5": best_metrics["ndcg@5"],
        "Best_Val_HR@5": best_metrics["hr@5"],
        "Best_Val_MRR": best_metrics["mrr@5"],
        "Best_Val_Loss": best_metrics["loss"],
        "Train_Loss_At_Best_Epoch": best_train_loss,
        "Validation_NDCG@5_Recomputed": float(val_ndcg_values.mean()),
        "Train_Seconds": elapsed,
    }
    summary.update(diagnostics)

    return (
        model,
        pd.DataFrame(history_rows),
        summary,
        val_ndcg_values,
    )


def retrain_selected(
    spec: dict[str, Any],
    train_df: pd.DataFrame,
    active_ids: list[str],
    mapper: IDMapper,
    device: torch.device,
    config: NCFConfig,
    epochs: int,
    seed: int = DEFAULT_SEED,
    verbose: bool = True,
) -> tuple[NCFModel, pd.DataFrame, dict[str, Any]]:
    """Retrain the selected variant on all training rows for fixed epochs."""

    examples, weights, strong_pairs = build_e1_examples(
        fit_source=train_df,
        all_train_df=train_df,
        active_ids=active_ids,
        k=spec["k"],
        seed=seed,
        num_negatives=config.num_negatives,
        strong_only=spec["strong_only"],
    )
    diagnostics = example_diagnostics(
        examples,
        mapper,
        train_df,
        train_df,
        strong_pairs,
    )
    dataset = build_dataset_for_spec(
        examples,
        weights,
        mapper,
        spec["use_weighted_loss"],
    )

    seed_everything(seed)
    generator = torch.Generator()
    generator.manual_seed(seed)
    loader = DataLoader(
        dataset,
        batch_size=config.batch_size,
        shuffle=True,
        generator=generator,
        num_workers=0,
        drop_last=False,
    )

    model = build_model(
        mapper.num_users,
        mapper.num_restaurants,
        config,
    ).to(device)
    optimizer = torch.optim.Adam(
        model.parameters(),
        lr=config.learning_rate,
        weight_decay=config.weight_decay,
    )
    plain_loss = nn.BCEWithLogitsLoss()
    history_rows: list[dict[str, Any]] = []

    for epoch in range(1, epochs + 1):
        if spec["use_weighted_loss"]:
            train_loss = train_one_epoch_weighted(
                model,
                loader,
                optimizer,
                device,
            )
        else:
            train_loss = train_one_epoch(
                model,
                loader,
                optimizer,
                plain_loss,
                device,
            )
        history_rows.append({
            "Experiment_ID": spec["experiment_id"],
            "Epoch": epoch,
            "Train_Loss": train_loss,
            "Training_Examples": diagnostics["training_examples"],
            "Strong_Positive_Examples": (
                diagnostics["strong_positive_examples"]
            ),
        })
        if verbose:
            print(f"  final epoch {epoch:03d} | train {train_loss:.4f}")

    model.eval()
    return (
        model,
        pd.DataFrame(history_rows),
        diagnostics,
    )


# ==================================
# 5. TRAIN / SELECT COMMAND
# ==================================

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Phase 6.1 E1 weighted positive label experiment."
    )
    parser.add_argument(
        "command",
        choices=["train", "evaluate", "finalize"],
        help=(
            "train: run validation experiments and select; "
            "evaluate: single final test evaluation of the selected model; "
            "finalize: complete paired reports from saved outputs without "
            "re-scoring test data"
        ),
    )
    parser.add_argument(
        "--device",
        choices=["auto", "cpu", "cuda"],
        default="auto",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args()


def main_train(
    device: torch.device,
    seed: int,
    verbose: bool,
) -> None:
    hash_report = verify_baseline_hashes(strict=True)
    ensure_output_dirs(E1_MODEL_DIR, E1_OUTPUT_DIR)

    print("\n" + "=" * 72)
    print("PHASE 6.1 - E1 WEIGHTED POSITIVE LABEL EXPERIMENT (TRAIN)")
    print("=" * 72)
    print("Protected artifacts checked:", hash_report["checked_files"])
    print("Protected artifacts changed:", hash_report["changed_files"])
    print("Device:", device)
    print("Seed:", seed)
    print("Model directory:", E1_MODEL_DIR)
    print("Output directory:", E1_OUTPUT_DIR)

    users, restaurants, train_df = load_training_only_data()
    mapper = IDMapper.from_dataframes(users, restaurants)
    active_ids = get_active_restaurant_ids(restaurants)

    fit_df, validation_df = split_train_validation(train_df)
    universes = build_validation_universes(
        validation_df,
        fit_df,
        active_ids,
    )
    evaluator = ValidationEvaluator(
        universes,
        mapper,
        device,
    )

    config = c6_config(seed)
    specs = [
        dict(spec) for spec in E1_SPECS
    ]

    config_rows: list[dict[str, Any]] = []
    for spec in specs:
        config_rows.append({
            "Experiment_ID": spec["experiment_id"],
            "Label_Strategy": spec["label_strategy"],
            "Sample_Weight_K": spec["k"],
            "Effective_Weight_Strong": 1.0 + float(spec["k"]),
            "Effective_Weight_Weak": 1.0,
            "Strong_Only": spec["strong_only"],
            "Use_Weighted_Loss": spec["use_weighted_loss"],
            "Eligible_For_Selection": spec["eligible_for_selection"],
            "Architecture": "C6_unchanged",
            "GMF_Dim": config.gmf_dim,
            "MLP_Dim": config.mlp_dim,
            "MLP_Layers": "-".join(
                str(layer) for layer in config.mlp_layers
            ),
            "Dropout": config.dropout,
            "Learning_Rate": config.learning_rate,
            "Weight_Decay": config.weight_decay,
            "Batch_Size": config.batch_size,
            "Num_Negatives": config.num_negatives,
            "Max_Epochs": config.max_epochs,
            "Patience": config.patience,
            "Seed": seed,
            "Relevance_Threshold": RELEVANCE_THRESHOLD,
            "K": K,
            "Note": spec["note"],
        })

    pd.DataFrame(config_rows).to_csv(
        EXPERIMENT_CONFIGS_PATH,
        index=False,
    )

    print("\n" + "=" * 72)
    print("VALIDATION EXPERIMENTS")
    print("=" * 72)

    histories: list[pd.DataFrame] = []
    summaries: list[dict[str, Any]] = []
    ndcg_by_experiment: dict[str, np.ndarray] = {}
    models_by_experiment: dict[str, NCFModel] = {}

    for spec in specs:
        experiment_id = spec["experiment_id"]
        examples, weights, strong_pairs = build_e1_examples(
            fit_source=fit_df,
            all_train_df=train_df,
            active_ids=active_ids,
            k=spec["k"],
            seed=seed,
            num_negatives=config.num_negatives,
            strong_only=spec["strong_only"],
        )
        diagnostics = example_diagnostics(
            examples,
            mapper,
            train_df,
            fit_df,
            strong_pairs,
        )
        dataset = build_dataset_for_spec(
            examples,
            weights,
            mapper,
            spec["use_weighted_loss"],
        )

        print(
            f"\n[{experiment_id}] k={spec['k']} "
            f"strong_only={spec['strong_only']} "
            f"weighted_loss={spec['use_weighted_loss']}"
        )
        print(
            "  examples:",
            diagnostics["training_examples"],
            "| positives:",
            diagnostics["positive_examples"],
            "| strong positives:",
            diagnostics["strong_positive_examples"],
            "| users:",
            diagnostics["users_represented"],
            "| restaurants:",
            diagnostics["restaurants_represented"],
        )
        print(
            "  warm users without any example:",
            len(diagnostics["warm_users_without_any_example"]),
            "| items without any example:",
            len(diagnostics["items_without_any_example"]),
        )

        model, history, summary, ndcg_values = run_e1_configuration(
            spec=spec,
            dataset=dataset,
            evaluator=evaluator,
            mapper=mapper,
            device=device,
            config=config,
            diagnostics=diagnostics,
            seed=seed,
            verbose=verbose,
        )

        histories.append(history)
        summaries.append(summary)
        ndcg_by_experiment[experiment_id] = ndcg_values
        models_by_experiment[experiment_id] = model

        checkpoint_path = E1_MODEL_DIR / f"{experiment_id}.pt"
        metadata_path = E1_MODEL_DIR / f"{experiment_id}_metadata.json"
        metadata: dict[str, Any] = {
            "experiment_id": experiment_id,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "checkpoint_role": "validation_best_fit_only",
            "architecture": "C6_unchanged",
            "seed": seed,
            "device": str(device),
            "torch_version": str(torch.__version__),
            "train_csv_sha256": sha256_relative(
                "datasets/processed/train_interactions.csv"
            ),
            "eligible_for_selection": spec["eligible_for_selection"],
            "selection_metric": "validation NDCG@5",
            "validation_best_epoch": summary["Best_Epoch"],
            "validation_metrics": {
                "auc": summary["Best_Val_AUC"],
                "ndcg@5": summary["Best_Val_NDCG@5"],
                "hr@5": summary["Best_Val_HR@5"],
                "mrr@5": summary["Best_Val_MRR"],
                "loss": summary["Best_Val_Loss"],
            },
            "example_diagnostics": diagnostics,
            "test_evaluated": False,
        }
        save_checkpoint(
            checkpoint_path,
            model,
            config,
            mapper.user_ids,
            mapper.restaurant_ids,
            metadata,
        )
        with metadata_path.open("w", encoding="utf-8") as handle:
            json.dump(metadata, handle, indent=2, sort_keys=True)

        print(
            f"  best epoch {summary['Best_Epoch']} | "
            f"val AUC {summary['Best_Val_AUC']:.4f} | "
            f"val NDCG@5 {summary['Best_Val_NDCG@5']:.4f} | "
            f"eligible={spec['eligible_for_selection']}"
        )

    pd.concat(histories, ignore_index=True).to_csv(
        TRAINING_HISTORY_PATH,
        index=False,
    )
    validation_df_out = pd.DataFrame(summaries)
    validation_df_out.to_csv(
        VALIDATION_RESULTS_PATH,
        index=False,
    )

    ndcg_frame = pd.DataFrame(ndcg_by_experiment)
    ndcg_frame.insert(0, "User_Index", range(1, len(ndcg_frame) + 1))
    ndcg_frame.to_csv(
        VALIDATION_PER_USER_PATH,
        index=False,
    )

    # Selection: primary validation NDCG@5, secondary AUC. E1c is ineligible.
    eligible = [
        summary for summary, spec in zip(summaries, specs)
        if spec["eligible_for_selection"]
    ]
    if not eligible:
        raise RuntimeError("No eligible E1 experiment for selection")

    ranked = sorted(
        eligible,
        key=lambda row: (
            -float(row["Best_Val_NDCG@5"]),
            -float(row["Best_Val_AUC"]),
            int(row["Parameters"]),
            str(row["Experiment_ID"]),
        ),
    )
    selected_summary = ranked[0]
    selected_spec = next(
        spec for spec in specs
        if spec["experiment_id"]
        == selected_summary["Experiment_ID"]
    )

    control_values = ndcg_by_experiment["E1a_binary"]
    comparisons: list[dict[str, Any]] = []
    for experiment_id, values in ndcg_by_experiment.items():
        if experiment_id == "E1a_binary":
            continue
        low, high = bootstrap_paired_difference_ci(
            values,
            control_values,
            n_boot=2000,
            seed=seed,
        )
        comparisons.append({
            "Experiment_ID": experiment_id,
            "Compared_To": "E1a_binary",
            "Mean_NDCG_Difference": float(
                values.mean() - control_values.mean()
            ),
            "Difference_CI_Low": low,
            "Difference_CI_High": high,
            "CI_Excludes_Zero": bool(low > 0 or high < 0),
            "Considered_For_Selection": bool(
                next(
                    spec["eligible_for_selection"] for spec in specs
                    if spec["experiment_id"] == experiment_id
                )
            ),
        })

    selection = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "selection_metric_primary": "validation NDCG@5",
        "selection_metric_secondary": "validation AUC",
        "selected_experiment_id": selected_summary["Experiment_ID"],
        "selected_k": selected_spec["k"],
        "selected_strong_only": selected_spec["strong_only"],
        "selected_validation_ndcg@5": float(
            selected_summary["Best_Val_NDCG@5"]
        ),
        "selected_validation_auc": float(
            selected_summary["Best_Val_AUC"]
        ),
        "selection_rationale": (
            "Highest validation NDCG@5 among eligible variants; AUC used "
            "only as secondary diagnostic. E1c excluded by design because "
            "it leaves warm users without any training example."
        ),
        "eligible_experiment_ids": [
            spec["experiment_id"] for spec in specs
            if spec["eligible_for_selection"]
        ],
        "ineligible_experiment_ids": [
            spec["experiment_id"] for spec in specs
            if not spec["eligible_for_selection"]
        ],
        "validation_ndcg_paired_vs_binary_control": comparisons,
        "test_evaluated": False,
        "test_evaluation_note": (
            "Set to true only by the separate `evaluate` command, which "
            "refuses to overwrite existing test outputs."
        ),
    }
    with SELECTION_PATH.open("w", encoding="utf-8") as handle:
        json.dump(selection, handle, indent=2, sort_keys=True)

    print("\n" + "=" * 72)
    print("VALIDATION RESULTS")
    print("=" * 72)
    display_columns = [
        "Experiment_ID",
        "Best_Epoch",
        "Best_Val_AUC",
        "Best_Val_NDCG@5",
        "Best_Val_HR@5",
        "Best_Val_MRR",
        "Best_Val_Loss",
        "Eligible_For_Selection",
    ]
    print(
        validation_df_out[display_columns].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )
    print("\nSelected:", selected_summary["Experiment_ID"])
    print("Selection rationale:", selection["selection_rationale"])

    print("\n" + "=" * 72)
    print("FINAL RETRAIN ON ALL TRAINING ROWS")
    print("=" * 72)
    final_model, final_history, final_diagnostics = retrain_selected(
        spec=selected_spec,
        train_df=train_df,
        active_ids=active_ids,
        mapper=mapper,
        device=device,
        config=config,
        epochs=int(selected_summary["Best_Epoch"]),
        seed=seed,
        verbose=verbose,
    )
    final_history.to_csv(FINAL_HISTORY_PATH, index=False)

    final_metadata: dict[str, Any] = {
        "experiment_id": selected_summary["Experiment_ID"],
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "checkpoint_role": "e1_selected_final",
        "selected_from_validation": selection,
        "architecture": "C6_unchanged",
        "seed": seed,
        "device": str(device),
        "torch_version": str(torch.__version__),
        "train_csv_sha256": sha256_relative(
            "datasets/processed/train_interactions.csv"
        ),
        "validation_best_epoch": int(selected_summary["Best_Epoch"]),
        "validation_metrics": {
            "auc": selected_summary["Best_Val_AUC"],
            "ndcg@5": selected_summary["Best_Val_NDCG@5"],
            "hr@5": selected_summary["Best_Val_HR@5"],
            "mrr@5": selected_summary["Best_Val_MRR"],
            "loss": selected_summary["Best_Val_Loss"],
        },
        "final_example_diagnostics": final_diagnostics,
        "test_evaluated": False,
    }
    save_checkpoint(
        SELECTED_CHECKPOINT_PATH,
        final_model,
        config,
        mapper.user_ids,
        mapper.restaurant_ids,
        final_metadata,
    )
    with SELECTED_METADATA_PATH.open("w", encoding="utf-8") as handle:
        json.dump(final_metadata, handle, indent=2, sort_keys=True)

    print(
        "\nSelected checkpoint:",
        SELECTED_CHECKPOINT_PATH,
    )
    print(
        "Full example diagnostics:",
        json.dumps(final_diagnostics, indent=2),
    )
    print("\nThe test set was not read by the train command.")
    print("Protected artifacts unchanged:", hash_report["all_unchanged"])


# ==================================
# 6. SINGLE FINAL TEST EVALUATION
# ==================================

def mrr_from_recommendations(
    per_user_df: pd.DataFrame,
    model_name: str,
) -> np.ndarray:
    subset = per_user_df[per_user_df["Model"] == model_name]
    values: list[float] = []
    for user_id, group in subset.groupby("User_ID", sort=True):
        hits = group[group["Is_Relevant"] == 1]
        if hits.empty:
            values.append(0.0)
        else:
            values.append(1.0 / float(hits["Rank"].min()))
    return np.asarray(values, dtype=float)


def baseline_test_metrics() -> tuple[pd.DataFrame, dict[str, np.ndarray]]:
    """Read existing Phase 6/5 artifacts; no model is re-evaluated here."""

    phase6_results = pd.read_csv(OUTPUT_DIR / "evaluation_results.csv")
    phase6_per_user = pd.read_csv(
        OUTPUT_DIR / "per_user_recommendations.csv"
    )
    phase5_results = pd.read_csv(
        DATA_DIR / "ranking_model_evaluation.csv"
    )

    rows: list[dict[str, Any]] = []
    per_user_ndcg: dict[str, np.ndarray] = {}
    phase5_lookup = phase5_results.set_index("Model")

    for _, row in phase6_results.iterrows():
        model_name = str(row["Model"])
        model_rows = (
            phase6_per_user.loc[
                phase6_per_user["Model"] == model_name,
                ["User_ID", "User_NDCG@5"],
            ]
            .groupby("User_ID", sort=True)["User_NDCG@5"]
            .first()
        )
        if len(model_rows) != 17:
            raise ValueError(
                f"Expected 17 per-user NDCG values for {model_name}, "
                f"got {len(model_rows)}"
            )
        values = np.asarray(model_rows.to_numpy(dtype=float))
        per_user_ndcg[model_name] = values
        rows.append({
            "Model": model_name,
            "Source": "Phase 6 executed evaluation",
            "Evaluated_Users": int(row["Evaluated_Users"]),
            "PRECISION@5": float(row["PRECISION@5"]),
            "RECALL@5": float(row["RECALL@5"]),
            "HIT_RATE@5": float(row["HIT_RATE@5"]),
            "NDCG@5": float(row["NDCG@5"]),
            "MRR@5": float(mrr_from_recommendations(
                phase6_per_user,
                model_name,
            ).mean()),
            "NDCG@5_CI_Low": float(row["NDCG@5_CI_Low"]),
            "NDCG@5_CI_High": float(row["NDCG@5_CI_High"]),
            "Recommendation_Coverage": float(
                row["Recommendation_Coverage"]
            ),
            "Unique_Recommended_Items": int(
                row["Unique_Recommended_Items"]
            ),
            "Relevance_Threshold": int(row["Relevance_Threshold"]),
        })

    if "Contextual" in phase5_lookup.index:
        contextual = phase5_lookup.loc["Contextual"]
        rows.append({
            "Model": "Contextual (Phase 5 only)",
            "Source": "Phase 5 executed evaluation",
            "Evaluated_Users": int(contextual["Evaluated_Users"]),
            "PRECISION@5": float(contextual["PRECISION@5"]),
            "RECALL@5": float(contextual["RECALL@5"]),
            "HIT_RATE@5": float(contextual["HIT_RATE@5"]),
            "NDCG@5": float(contextual["NDCG@5"]),
            "MRR@5": float("nan"),
            "NDCG@5_CI_Low": float(contextual["NDCG@5_CI_Low"]),
            "NDCG@5_CI_High": float(contextual["NDCG@5_CI_High"]),
            "Recommendation_Coverage": float(
                contextual["Recommendation_Coverage"]
            ),
            "Unique_Recommended_Items": int(
                contextual["Unique_Recommended_Items"]
            ),
            "Relevance_Threshold": int(
                contextual["Relevance_Threshold"]
            ),
        })

    return pd.DataFrame(rows), per_user_ndcg


def paired_rows_for_e1(
    e1_ndcg: np.ndarray,
    baseline_per_user: dict[str, np.ndarray],
) -> list[dict[str, Any]]:
    """Paired bootstrap CIs from per-user NDCG values only (no re-scoring)."""

    paired_rows: list[dict[str, Any]] = []

    for model_name, baseline_values in baseline_per_user.items():
        if baseline_values.shape != e1_ndcg.shape:
            raise ValueError(
                f"Paired arrays differ in shape for {model_name}"
            )
        low, high = bootstrap_paired_difference_ci(
            e1_ndcg,
            baseline_values,
            n_boot=2000,
            seed=DEFAULT_SEED,
        )
        paired_rows.append({
            "Comparison": f"E1_Selected vs {model_name}",
            "Model_A": "E1_Selected",
            "Model_B": model_name,
            "Mean_NDCG_A": float(e1_ndcg.mean()),
            "Mean_NDCG_B": float(baseline_values.mean()),
            "Mean_Difference_A_minus_B": float(
                (e1_ndcg - baseline_values).mean()
            ),
            "Difference_CI_Low": low,
            "Difference_CI_High": high,
            "CI_Includes_Zero": bool(low <= 0 <= high),
            "Evaluated_Users": len(e1_ndcg),
        })

    return paired_rows


def finalize_reporting() -> None:
    """Complete paired CIs from already-saved test outputs; never re-scores."""

    verify_baseline_hashes(strict=True)

    if not TEST_RESULTS_PATH.exists():
        raise FileNotFoundError("No saved test results to finalize")
    if not E1_PER_USER_PATH.exists():
        raise FileNotFoundError("No saved per-user test rows to finalize")
    if PAIRED_COMPARISONS_PATH.exists():
        raise RuntimeError("Paired comparisons already exist; refusing overwrite")
    if not SELECTION_PATH.exists():
        raise FileNotFoundError("Validation selection is missing")

    with SELECTION_PATH.open("r", encoding="utf-8") as handle:
        selection = json.load(handle)

    if selection.get("test_evaluated"):
        raise RuntimeError("Selection record already marked test_evaluated")

    e1_per_user = pd.read_csv(E1_PER_USER_PATH)
    e1_ndcg = np.asarray(
        e1_per_user.groupby("User_ID", sort=True)["User_NDCG@5"]
        .first()
        .to_numpy(dtype=float)
    )
    if e1_ndcg.shape != (17,):
        raise ValueError(
            f"Expected 17 per-user E1 values, got {e1_ndcg.shape}"
        )

    _, baseline_per_user = baseline_test_metrics()
    paired_df = pd.DataFrame(
        paired_rows_for_e1(e1_ndcg, baseline_per_user)
    )
    paired_df.to_csv(PAIRED_COMPARISONS_PATH, index=False)

    results_df = pd.read_csv(TEST_RESULTS_PATH)
    e1_result = results_df[
        results_df["Model"] == "E1_Selected"
    ].iloc[0]

    selection["test_evaluated"] = True
    selection["test_evaluated_utc"] = (
        datetime.now(timezone.utc).isoformat()
    )
    selection["test_summary"] = {
        "model": "E1_Selected",
        "ndcg@5": float(e1_result["NDCG@5"]),
        "mrr@5": float(e1_result["MRR@5"]),
        "coverage": float(e1_result["Recommendation_Coverage"]),
        "note": (
            "Single scoring pass. Paired comparisons were finalized from "
            "saved outputs without re-scoring the test set."
        ),
    }
    with SELECTION_PATH.open("w", encoding="utf-8") as handle:
        json.dump(selection, handle, indent=2, sort_keys=True)

    print("\n" + "=" * 72)
    print("E1 REPORT FINALIZED (NO RE-SCORING)")
    print("=" * 72)
    print(
        paired_df[[
            "Comparison",
            "Mean_Difference_A_minus_B",
            "Difference_CI_Low",
            "Difference_CI_High",
        ]].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )
    print("\nPaired comparisons:", PAIRED_COMPARISONS_PATH)


def main_evaluate(device: torch.device) -> None:
    hash_report = verify_baseline_hashes(strict=True)

    if not SELECTION_PATH.exists():
        raise FileNotFoundError(
            "Validation selection is missing. Run `train` first."
        )
    if TEST_RESULTS_PATH.exists():
        raise RuntimeError(
            "Final test results already exist. The E1 protocol permits "
            "exactly one final test evaluation; refusing to overwrite."
        )
    if not SELECTED_CHECKPOINT_PATH.exists():
        raise FileNotFoundError(
            f"Selected checkpoint missing: {SELECTED_CHECKPOINT_PATH}"
        )

    with SELECTION_PATH.open("r", encoding="utf-8") as handle:
        selection = json.load(handle)

    if selection.get("test_evaluated"):
        raise RuntimeError("Selection record already marked test_evaluated")

    print("\n" + "=" * 72)
    print("PHASE 6.1 - E1 SINGLE FINAL TEST EVALUATION")
    print("=" * 72)
    print("Selected experiment:", selection["selected_experiment_id"])
    print("Selected checkpoint:", SELECTED_CHECKPOINT_PATH)
    print("Protected artifacts changed:", hash_report["changed_files"])

    model, config, payload = load_checkpoint(
        SELECTED_CHECKPOINT_PATH,
        device=device,
    )
    mapper = IDMapper.from_metadata(payload)

    users, restaurants, train_df, test_df = load_data(DATA_DIR)
    active_ids = set(
        restaurants.loc[
            restaurants["is_active"] == True,
            "restaurant_id",
        ].astype(str)
    )

    ground_truth, diagnostics = build_ground_truth(
        test_df,
        restaurants,
        relevance_threshold=RELEVANCE_THRESHOLD,
    )
    verify_no_train_test_overlap(train_df, test_df)
    verify_temporal_order(train_df, test_df)

    if len(ground_truth) != 17:
        raise RuntimeError(
            f"Expected 17 eligible users, got {len(ground_truth)}"
        )

    print("Eligible test users:", len(ground_truth))
    print("Strong test pairs:", diagnostics["strong_pairs"])
    print("Active strong test pairs:", diagnostics["active_strong_pairs"])
    print("Train/test overlap: 0 | Temporal violations: 0")

    metric_rows: list[dict[str, float]] = []
    per_user_rows: list[dict[str, object]] = []
    recommendation_lists: list[list[str]] = []
    restaurant_names = (
        restaurants.set_index("restaurant_id")["name"]
        .astype(str)
        .to_dict()
    )
    from ml.deep_learning.evaluate_ncf import score_ncf

    for user_id in sorted(ground_truth):
        relevant_items = ground_truth[user_id]
        candidates = build_candidate_universe(
            user_id,
            active_ids,
            train_df,
        )
        if len(candidates) < K:
            raise ValueError(
                f"User {user_id} has fewer than {K} candidates"
            )

        scored = score_ncf(
            model,
            mapper,
            user_id,
            candidates,
            device,
        )
        recommendations = top_k_recommendations(
            scored,
            "ncf_score",
            K,
        )
        seen_ids = get_positive_seen_ids(train_df, user_id)
        validate_recommendation_list(
            recommendations,
            active_ids,
            seen_ids,
            K,
        )

        metrics = calculate_metrics(
            recommendations,
            relevant_items,
            K,
        )
        metric_rows.append(metrics)
        recommendation_lists.append(recommendations)

        score_map = dict(zip(
            scored["restaurant_id"].astype(str),
            scored["ncf_score"].astype(float),
        ))
        for rank, restaurant_id in enumerate(recommendations, start=1):
            per_user_rows.append({
                "User_ID": user_id,
                "Model": "E1_Selected",
                "Rank": rank,
                "Restaurant_ID": restaurant_id,
                "Name": restaurant_names.get(restaurant_id, ""),
                "Score": float(score_map[restaurant_id]),
                "Is_Relevant": int(restaurant_id in relevant_items),
                "User_Hit": int(metrics["hit_rate"]),
                "User_NDCG@5": float(metrics["ndcg"]),
                "Candidate_Pool": len(candidates),
                "Relevant_Item": ";".join(sorted(relevant_items)),
            })

    pd.DataFrame(per_user_rows).to_csv(
        E1_PER_USER_PATH,
        index=False,
    )

    aggregate = aggregate_metrics(metric_rows)
    e1_ndcg = np.asarray(
        [row["ndcg"] for row in metric_rows],
        dtype=float,
    )
    ci_low, ci_high = bootstrap_ci(
        e1_ndcg,
        n_boot=2000,
        seed=DEFAULT_SEED,
    )
    e1_metrics = {
        "precision": aggregate["precision"],
        "recall": aggregate["recall"],
        "hit_rate": aggregate["hit_rate"],
        "ndcg": aggregate["ndcg"],
        "mrr": float(mrr_from_recommendations(
            pd.DataFrame(per_user_rows),
            "E1_Selected",
        ).mean()),
        "coverage": recommendation_coverage(
            recommendation_lists,
            active_ids,
        ),
        "unique_items": len(set().union(*recommendation_lists)),
        "ndcg_ci_low": ci_low,
        "ndcg_ci_high": ci_high,
    }

    baseline_df, baseline_per_user = baseline_test_metrics()
    baseline_rows = baseline_df.to_dict(orient="records")

    result_rows: list[dict[str, Any]] = [{
        "Model": "E1_Selected",
        "Source": "Phase 6.1 E1 executed evaluation",
        "Evaluated_Users": len(ground_truth),
        "PRECISION@5": e1_metrics["precision"],
        "RECALL@5": e1_metrics["recall"],
        "HIT_RATE@5": e1_metrics["hit_rate"],
        "NDCG@5": e1_metrics["ndcg"],
        "MRR@5": e1_metrics["mrr"],
        "NDCG@5_CI_Low": e1_metrics["ndcg_ci_low"],
        "NDCG@5_CI_High": e1_metrics["ndcg_ci_high"],
        "Recommendation_Coverage": e1_metrics["coverage"],
        "Unique_Recommended_Items": e1_metrics["unique_items"],
        "Relevance_Threshold": RELEVANCE_THRESHOLD,
    }]
    result_rows.extend(baseline_rows)
    result_df = pd.DataFrame(result_rows)
    result_df.to_csv(TEST_RESULTS_PATH, index=False)

    paired_rows = paired_rows_for_e1(
        e1_ndcg,
        baseline_per_user,
    )
    pd.DataFrame(paired_rows).to_csv(
        PAIRED_COMPARISONS_PATH,
        index=False,
    )

    selection["test_evaluated"] = True
    selection["test_evaluated_utc"] = (
        datetime.now(timezone.utc).isoformat()
    )
    selection["test_summary"] = {
        "model": "E1_Selected",
        "ndcg@5": e1_metrics["ndcg"],
        "mrr@5": e1_metrics["mrr"],
        "coverage": e1_metrics["coverage"],
        "note": (
            "Single evaluation. No experimental checkpoint other than the "
            "validation-selected model was evaluated on test data."
        ),
    }
    with SELECTION_PATH.open("w", encoding="utf-8") as handle:
        json.dump(selection, handle, indent=2, sort_keys=True)

    print("\n" + "=" * 72)
    print("FINAL TEST RESULTS (SINGLE EVALUATION)")
    print("=" * 72)
    print(
        result_df[[
            "Model",
            "NDCG@5",
            "MRR@5",
            "Recommendation_Coverage",
            "NDCG@5_CI_Low",
            "NDCG@5_CI_High",
        ]].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )
    print("\nPaired NDCG@5 comparisons")
    print(
        pd.DataFrame(paired_rows)[[
            "Comparison",
            "Mean_Difference_A_minus_B",
            "Difference_CI_Low",
            "Difference_CI_High",
        ]].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )
    print(
        "\nStatistical limitation: 17 users, one relevant item each; "
        "all confidence intervals are wide."
    )
    print("Protected artifacts unchanged:", hash_report["all_unchanged"])


def main() -> None:
    args = parse_args()
    device = select_device(args.device)

    if args.command == "train":
        main_train(device, args.seed, not args.quiet)
    elif args.command == "evaluate":
        main_evaluate(device)
    else:
        finalize_reporting()


if __name__ == "__main__":
    main()
