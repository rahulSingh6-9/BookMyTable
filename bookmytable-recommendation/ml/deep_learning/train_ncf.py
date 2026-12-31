"""Train the Phase 6 NeuMF model on training data only.

Pipeline:

1. Load users, restaurants, and ``train_interactions.csv`` (never test).
2. Split training rows into fit / validation (leave-latest-out for users
   with at least two rows).
3. Run a six-configuration grid, selecting by validation AUC and using
   validation NDCG@5 only as a tie-breaker.
4. Early-stop each configuration on validation AUC.
5. Retrain the selected configuration on all training rows for the selected
   epoch count and save ``ncf_best.pt``.
6. Also save the fit-only validation-best checkpoint for audit.

Usage (from the project root):

    .\\venv\\Scripts\\python.exe -m ml.deep_learning.train_ncf --quick
    .\\venv\\Scripts\\python.exe -m ml.deep_learning.train_ncf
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
from torch.utils.data import DataLoader

BASE_DIR = Path(__file__).resolve().parents[2]

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ml.deep_learning.config import (  # noqa: E402
    DEFAULT_SEED,
    FINAL_TRAINING_HISTORY_PATH,
    GRID_CONFIGS,
    HYPERPARAMETER_SEARCH_PATH,
    MODEL_DIR,
    NCF_BEST_METADATA_PATH,
    NCF_BEST_PATH,
    NCF_VALIDATION_BEST_METADATA_PATH,
    NCF_VALIDATION_BEST_PATH,
    NCFConfig,
    OUTPUT_DIR,
    RELEVANCE_THRESHOLD,
    TRAINING_HISTORY_PATH,
    TRAIN_PATH,
    ensure_output_dirs,
    seed_everything,
    select_device,
    sha256_file,
)
from ml.deep_learning.dataset import (  # noqa: E402
    IDMapper,
    build_dataset_from_examples,
    get_active_restaurant_ids,
    load_training_only_data,
    split_train_validation,
)
from ml.deep_learning.negative_sampling import (  # noqa: E402
    build_validation_universes,
    sample_training_examples,
)
from ml.deep_learning.ncf_model import (  # noqa: E402
    NCFModel,
    build_model,
    save_checkpoint,
)
from ml.evaluation.ranking_utils import calculate_metrics  # noqa: E402


# ==================================
# 1. VALIDATION EVALUATION
# ==================================

class ValidationEvaluator:
    """Score validation candidates for every validation user.

    AUC is the mean per-user AUC over validation rows with an active,
    positive (weight > 0) label. NDCG@5 / HR@5 / MRR@5 are computed only on
    strong validation labels (weight >= 4), matching the Phase 5 relevance
    definition.
    """

    def __init__(
        self,
        universes: list[dict[str, object]],
        mapper: IDMapper,
        device: torch.device,
        batch_size: int = 4096,
    ) -> None:
        if not universes:
            raise ValueError(
                "Validation evaluator needs at least one universe"
            )

        self.universes = universes
        self.mapper = mapper
        self.device = device
        self.batch_size = batch_size

        user_parts: list[np.ndarray] = []
        item_parts: list[np.ndarray] = []
        offsets: list[int] = []

        cursor = 0

        for universe in universes:
            user_index = mapper.user_index(
                str(universe["user_id"])
            )
            candidate_ids = list(universe["candidates"])
            item_indices = np.asarray(
                [
                    mapper.restaurant_index(str(restaurant_id))
                    for restaurant_id in candidate_ids
                ],
                dtype=np.int64,
            )

            user_parts.append(
                np.full(
                    item_indices.shape[0],
                    user_index,
                    dtype=np.int64,
                )
            )
            item_parts.append(item_indices)
            offsets.append(cursor)
            cursor += item_indices.shape[0]

        self.user_index_tensor = torch.as_tensor(
            np.concatenate(user_parts),
            dtype=torch.long,
            device=device,
        )
        self.item_index_tensor = torch.as_tensor(
            np.concatenate(item_parts),
            dtype=torch.long,
            device=device,
        )
        self.offsets = offsets

    @torch.no_grad()
    def evaluate(self, model: NCFModel) -> dict[str, float]:
        model.eval()

        logits_parts: list[torch.Tensor] = []
        total = self.user_index_tensor.shape[0]

        for start in range(0, total, self.batch_size):
            end = min(start + self.batch_size, total)
            logits_parts.append(
                model(
                    self.user_index_tensor[start:end],
                    self.item_index_tensor[start:end],
                )
            )

        logits = torch.cat(logits_parts).cpu().numpy()

        if not np.isfinite(logits).all():
            raise ValueError("Validation logits contain NaN or infinity")

        probabilities = torch.sigmoid(
            torch.as_tensor(logits, dtype=torch.float32)
        ).numpy()

        labels = np.zeros(total, dtype=np.float32)
        auc_values: list[float] = []
        metric_rows: list[dict[str, float]] = []
        mrr_values: list[float] = []
        strong_users = 0

        for position, universe in enumerate(self.universes):
            start = self.offsets[position]
            end = (
                self.offsets[position + 1]
                if position + 1 < len(self.offsets)
                else total
            )

            candidate_ids = list(universe["candidates"])
            relevant_id = str(universe["restaurant_id"])
            positive_position = candidate_ids.index(relevant_id)
            positive_index = start + positive_position

            labels[positive_index] = 1.0

            user_scores = probabilities[start:end]
            positive_score = user_scores[positive_position]
            negative_scores = np.delete(
                user_scores,
                positive_position,
            )

            if negative_scores.size:
                auc_values.append(float(
                    (
                        (negative_scores < positive_score).sum()
                        + 0.5 * (negative_scores == positive_score).sum()
                    )
                    / negative_scores.size
                ))

            if not bool(universe["strong"]):
                continue

            strong_users += 1

            # Primary score descending, restaurant ID ascending.
            order = sorted(
                range(len(candidate_ids)),
                key=lambda index: (
                    -float(user_scores[index]),
                    candidate_ids[index],
                ),
            )
            ranked_ids = [
                candidate_ids[index] for index in order
            ]
            top_k = ranked_ids[:5]

            metrics = calculate_metrics(
                top_k,
                {relevant_id},
                k=5,
            )
            metric_rows.append(metrics)
            mrr_values.append(
                1.0 / (top_k.index(relevant_id) + 1)
                if relevant_id in top_k
                else 0.0
            )

        if not auc_values:
            raise ValueError(
                "No validation users with an active positive label"
            )

        if not metric_rows:
            raise ValueError(
                "No strong validation users for NDCG@5"
            )

        validation_loss = float(
            F.binary_cross_entropy_with_logits(
                torch.as_tensor(logits, dtype=torch.float32),
                torch.as_tensor(labels, dtype=torch.float32),
            ).item()
        )

        return {
            "loss": validation_loss,
            "auc": float(np.mean(auc_values)),
            "auc_users": len(auc_values),
            "ndcg@5": float(np.mean([
                row["ndcg"] for row in metric_rows
            ])),
            "hr@5": float(np.mean([
                row["hit_rate"] for row in metric_rows
            ])),
            "mrr@5": float(np.mean(mrr_values)),
            "strong_users": strong_users,
        }


# ==================================
# 2. TRAINING
# ==================================

def train_one_epoch(
    model: NCFModel,
    loader: DataLoader,
    optimizer: torch.optim.Optimizer,
    loss_function: nn.Module,
    device: torch.device,
    max_grad_norm: float = 1.0,
) -> float:
    model.train()

    total_loss = 0.0
    total_examples = 0

    for user_batch, item_batch, label_batch in loader:
        user_batch = user_batch.to(device)
        item_batch = item_batch.to(device)
        label_batch = label_batch.to(device)

        optimizer.zero_grad(set_to_none=True)

        logits = model(user_batch, item_batch)
        loss = loss_function(logits, label_batch)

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
        raise ValueError("Training loader produced no examples")

    return total_loss / total_examples


def run_configuration(
    config: NCFConfig,
    dataset,
    evaluator: ValidationEvaluator,
    mapper: IDMapper,
    device: torch.device,
    verbose: bool = True,
) -> tuple[NCFModel, pd.DataFrame, dict[str, Any]]:
    """Train one configuration with early stopping on validation AUC."""

    seed_everything(config.seed)

    generator = torch.Generator()
    generator.manual_seed(config.seed)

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
    loss_function = nn.BCEWithLogitsLoss()

    history_rows: list[dict[str, Any]] = []

    best_auc = -np.inf
    best_epoch = 0
    best_state: dict[str, torch.Tensor] | None = None
    best_metrics: dict[str, float] | None = None
    epochs_without_improvement = 0

    start_time = time.perf_counter()
    epochs_run = 0

    for epoch in range(1, config.max_epochs + 1):
        train_loss = train_one_epoch(
            model,
            loader,
            optimizer,
            loss_function,
            device,
        )
        validation = evaluator.evaluate(model)
        epochs_run = epoch

        improved = validation["auc"] > best_auc + 1e-12

        if improved:
            best_auc = validation["auc"]
            best_epoch = epoch
            best_metrics = dict(validation)
            best_state = {
                key: value.detach().cpu().clone()
                for key, value in model.state_dict().items()
            }
            epochs_without_improvement = 0
        else:
            epochs_without_improvement += 1

        history_rows.append({
            "Config_ID": config.config_id,
            "Epoch": epoch,
            "Train_Loss": train_loss,
            "Val_Loss": validation["loss"],
            "Val_AUC": validation["auc"],
            "Val_NDCG@5": validation["ndcg@5"],
            "Val_HR@5": validation["hr@5"],
            "Val_MRR": validation["mrr@5"],
            "Epochs_Without_Improvement": (
                epochs_without_improvement
            ),
        })

        if verbose:
            print(
                f"  epoch {epoch:03d} | "
                f"train {train_loss:.4f} | "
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
            f"Configuration {config.config_id} never improved"
        )

    model.load_state_dict(best_state)
    model.eval()

    summary = {
        "Config_ID": config.config_id,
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
        "Parameters": model.count_parameters(),
        "Best_Epoch": best_epoch,
        "Epochs_Run": epochs_run,
        "Best_Val_AUC": best_metrics["auc"],
        "Best_Val_NDCG@5": best_metrics["ndcg@5"],
        "Best_Val_HR@5": best_metrics["hr@5"],
        "Best_Val_MRR": best_metrics["mrr@5"],
        "Best_Val_Loss": best_metrics["loss"],
        "Train_Seconds": elapsed,
        "Selected": False,
    }

    return model, pd.DataFrame(history_rows), summary


# ==================================
# 3. METADATA
# ==================================

def build_metadata(
    *,
    mapper: IDMapper,
    train_df: pd.DataFrame,
    fit_df: pd.DataFrame,
    validation_df: pd.DataFrame,
    universes: list[dict[str, object]],
    active_ids: list[str],
    selected_config: NCFConfig,
    selected_summary: dict[str, Any],
    trained_on: str,
    epochs_trained: int,
    final_train_loss: float | None,
    device: torch.device,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "model_name": "NeuMF",
        "trained_on": trained_on,
        "seed": selected_config.seed,
        "device": str(device),
        "torch_version": str(torch.__version__),
        "train_csv_sha256": sha256_file(TRAIN_PATH),
        "num_users": mapper.num_users,
        "num_restaurants": mapper.num_restaurants,
        "num_active_restaurants": len(active_ids),
        "training_rows": int(len(train_df)),
        "training_positives": int(
            (train_df["interaction_weight"] > 0).sum()
        ),
        "fit_rows": int(len(fit_df)),
        "fit_positives": int(
            (fit_df["interaction_weight"] > 0).sum()
        ),
        "validation_rows": int(len(validation_df)),
        "validation_users": int(
            validation_df["user_id"].nunique()
        ),
        "validation_active_positives": len(universes),
        "validation_strong_users": int(sum(
            bool(universe["strong"]) for universe in universes
        )),
        "num_negatives_per_positive": (
            selected_config.num_negatives
        ),
        "selected_config_id": selected_config.config_id,
        "selected_config": selected_config.to_dict(),
        "validation_best_epoch": int(
            selected_summary["Best_Epoch"]
        ),
        "validation_best_auc": float(
            selected_summary["Best_Val_AUC"]
        ),
        "validation_best_ndcg@5": float(
            selected_summary["Best_Val_NDCG@5"]
        ),
        "validation_best_hr@5": float(
            selected_summary["Best_Val_HR@5"]
        ),
        "validation_best_mrr": float(
            selected_summary["Best_Val_MRR"]
        ),
        "epochs_trained": int(epochs_trained),
        "relevance_threshold": RELEVANCE_THRESHOLD,
    }

    if final_train_loss is not None:
        metadata["final_train_loss"] = float(final_train_loss)

    return metadata


# ==================================
# 4. MAIN
# ==================================

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Train the Phase 6 NeuMF recommender."
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help=(
            "Smoke run: one configuration, five epochs, outputs under "
            "the smoke/ subdirectories."
        ),
    )
    parser.add_argument(
        "--device",
        choices=["auto", "cpu", "cuda"],
        default="auto",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
    )
    parser.add_argument(
        "--model-dir",
        type=Path,
        default=None,
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress per-epoch output.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    device = select_device(args.device)

    if args.quick:
        model_dir = (
            args.model_dir
            if args.model_dir is not None
            else MODEL_DIR / "smoke"
        )
        output_dir = (
            args.output_dir
            if args.output_dir is not None
            else OUTPUT_DIR / "smoke"
        )
        configs = [
            replace(
                GRID_CONFIGS[0],
                config_id="SMOKE",
                max_epochs=5,
                patience=2,
                seed=args.seed,
            )
        ]
    else:
        model_dir = (
            args.model_dir
            if args.model_dir is not None
            else MODEL_DIR
        )
        output_dir = (
            args.output_dir
            if args.output_dir is not None
            else OUTPUT_DIR
        )
        configs = [
            replace(config, seed=args.seed)
            for config in GRID_CONFIGS
        ]

    model_dir = model_dir.resolve()
    output_dir = output_dir.resolve()

    ensure_output_dirs(model_dir, output_dir)

    verbose = not args.quiet

    print("\n" + "=" * 70)
    print("PHASE 6 - NEURAL COLLABORATIVE FILTERING TRAINING")
    print("=" * 70)
    print("Mode:", "QUICK SMOKE RUN" if args.quick else "FULL RUN")
    print("Device:", device)
    print("Torch:", torch.__version__)
    print("Seed:", args.seed)
    print("Model directory:", model_dir)
    print("Output directory:", output_dir)

    # ----------------------------------
    # DATA
    # ----------------------------------

    users, restaurants, train_df = load_training_only_data()

    mapper = IDMapper.from_dataframes(users, restaurants)
    active_ids = get_active_restaurant_ids(restaurants)

    fit_df, validation_df = split_train_validation(train_df)

    universes = build_validation_universes(
        validation_df,
        fit_df,
        active_ids,
    )

    print("\nData")
    print("  Training rows:", len(train_df))
    print(
        "  Training positives (weight > 0):",
        int((train_df["interaction_weight"] > 0).sum()),
    )
    print("  Users in vocabulary:", mapper.num_users)
    print("  Restaurants in vocabulary:", mapper.num_restaurants)
    print("  Active restaurants:", len(active_ids))
    print("  Fit rows:", len(fit_df))
    print(
        "  Fit positives:",
        int((fit_df["interaction_weight"] > 0).sum()),
    )
    print("  Validation rows:", len(validation_df))
    print(
        "  Validation users:",
        int(validation_df["user_id"].nunique()),
    )
    print(
        "  Validation active positive labels:",
        len(universes),
    )
    print(
        "  Validation strong users (weight >= "
        f"{RELEVANCE_THRESHOLD}):",
        sum(bool(universe["strong"]) for universe in universes),
    )

    evaluator = ValidationEvaluator(
        universes,
        mapper,
        device,
    )

    # ----------------------------------
    # GRID
    # ----------------------------------

    histories: list[pd.DataFrame] = []
    summaries: list[dict[str, Any]] = []
    validation_models: dict[str, NCFModel] = {}

    print("\n" + "=" * 70)
    print("VALIDATION-ONLY HYPERPARAMETER GRID")
    print("=" * 70)

    for config in configs:
        examples = sample_training_examples(
            fit_df=fit_df,
            all_train_df=train_df,
            active_restaurant_ids=active_ids,
            num_negatives=config.num_negatives,
            seed=config.seed,
        )
        dataset = build_dataset_from_examples(
            examples,
            mapper,
        )

        print(
            f"\n[{config.config_id}] "
            f"gmf={config.gmf_dim} mlp={config.mlp_dim} "
            f"layers={list(config.mlp_layers)} "
            f"dropout={config.dropout} lr={config.learning_rate} "
            f"neg={config.num_negatives}"
        )
        print(
            "  examples:",
            len(dataset),
            "| positives:",
            int(examples["label"].sum()),
            "| negatives:",
            int((examples["label"] == 0).sum()),
        )

        model, history, summary = run_configuration(
            config=config,
            dataset=dataset,
            evaluator=evaluator,
            mapper=mapper,
            device=device,
            verbose=verbose,
        )

        histories.append(history)
        summaries.append(summary)
        validation_models[config.config_id] = model

        print(
            f"  best epoch {summary['Best_Epoch']} | "
            f"val AUC {summary['Best_Val_AUC']:.4f} | "
            f"val NDCG@5 {summary['Best_Val_NDCG@5']:.4f} | "
            f"parameters {summary['Parameters']} | "
            f"{summary['Train_Seconds']:.2f}s"
        )

    training_history = pd.concat(
        histories,
        ignore_index=True,
    )
    training_history.to_csv(
        output_dir / "training_history.csv",
        index=False,
    )

    # Selection: highest validation AUC, then highest validation NDCG@5,
    # then fewer parameters, then config ID for determinism.
    ranked_summaries = sorted(
        summaries,
        key=lambda row: (
            -float(row["Best_Val_AUC"]),
            -float(row["Best_Val_NDCG@5"]),
            int(row["Parameters"]),
            str(row["Config_ID"]),
        ),
    )
    selected_summary = ranked_summaries[0]

    for summary in summaries:
        summary["Selected"] = (
            summary["Config_ID"]
            == selected_summary["Config_ID"]
        )

    search_df = pd.DataFrame(summaries)

    # Put the selected configuration first for readability.
    search_df["_selected_order"] = (
        ~search_df["Selected"].astype(bool)
    )
    search_df = (
        search_df.sort_values(
            ["_selected_order", "Config_ID"],
            kind="mergesort",
        )
        .drop(columns=["_selected_order"])
        .reset_index(drop=True)
    )

    search_df.to_csv(
        output_dir / "hyperparameter_search.csv",
        index=False,
    )

    selected_config = next(
        config
        for config in configs
        if config.config_id
        == selected_summary["Config_ID"]
    )
    selected_model = validation_models[
        selected_config.config_id
    ]

    print("\n" + "=" * 70)
    print("HYPERPARAMETER SEARCH RESULTS (VALIDATION ONLY)")
    print("=" * 70)
    print(
        search_df[[
            "Config_ID",
            "Parameters",
            "Best_Epoch",
            "Best_Val_AUC",
            "Best_Val_NDCG@5",
            "Best_Val_HR@5",
            "Selected",
        ]].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )
    print("\nSelected configuration:", selected_config.config_id)
    print("Selected epochs:", selected_summary["Best_Epoch"])

    # ----------------------------------
    # FINAL RETRAIN ON ALL TRAINING ROWS
    # ----------------------------------

    print("\n" + "=" * 70)
    print("FINAL RETRAIN ON ALL TRAINING ROWS")
    print("=" * 70)

    final_examples = sample_training_examples(
        fit_df=train_df,
        all_train_df=train_df,
        active_restaurant_ids=active_ids,
        num_negatives=selected_config.num_negatives,
        seed=selected_config.seed,
    )
    final_dataset = build_dataset_from_examples(
        final_examples,
        mapper,
    )

    print("  examples:", len(final_dataset))
    print(
        "  positives:",
        int(final_examples["label"].sum()),
    )
    print(
        "  negatives:",
        int((final_examples["label"] == 0).sum()),
    )
    print(
        "  epochs:",
        int(selected_summary["Best_Epoch"]),
    )

    seed_everything(selected_config.seed)
    final_generator = torch.Generator()
    final_generator.manual_seed(selected_config.seed)

    final_loader = DataLoader(
        final_dataset,
        batch_size=selected_config.batch_size,
        shuffle=True,
        generator=final_generator,
        num_workers=0,
        drop_last=False,
    )

    final_model = build_model(
        mapper.num_users,
        mapper.num_restaurants,
        selected_config,
    ).to(device)

    final_optimizer = torch.optim.Adam(
        final_model.parameters(),
        lr=selected_config.learning_rate,
        weight_decay=selected_config.weight_decay,
    )
    final_loss_function = nn.BCEWithLogitsLoss()

    final_history_rows: list[dict[str, Any]] = []
    final_train_loss = 0.0

    for epoch in range(
        1,
        int(selected_summary["Best_Epoch"]) + 1,
    ):
        final_train_loss = train_one_epoch(
            final_model,
            final_loader,
            final_optimizer,
            final_loss_function,
            device,
        )
        final_history_rows.append({
            "Config_ID": selected_config.config_id,
            "Epoch": epoch,
            "Train_Loss": final_train_loss,
            "Training_Rows": len(final_dataset),
            "Positives": int(final_examples["label"].sum()),
            "Negatives": int(
                (final_examples["label"] == 0).sum()
            ),
        })

        if verbose:
            print(
                f"  final epoch {epoch:03d} | "
                f"train {final_train_loss:.4f}"
            )

    final_model.eval()

    pd.DataFrame(final_history_rows).to_csv(
        output_dir / "final_training_history.csv",
        index=False,
    )

    # ----------------------------------
    # CHECKPOINTS
    # ----------------------------------

    final_metadata = build_metadata(
        mapper=mapper,
        train_df=train_df,
        fit_df=fit_df,
        validation_df=validation_df,
        universes=universes,
        active_ids=active_ids,
        selected_config=selected_config,
        selected_summary=selected_summary,
        trained_on="all_training_rows",
        epochs_trained=int(selected_summary["Best_Epoch"]),
        final_train_loss=final_train_loss,
        device=device,
    )
    final_metadata["checkpoint_role"] = "final"
    final_metadata["validation_best_checkpoint"] = str(
        NCF_VALIDATION_BEST_PATH.name
    )

    final_checkpoint_path = model_dir / "ncf_best.pt"
    final_metadata_path = model_dir / "ncf_best_metadata.json"

    save_checkpoint(
        final_checkpoint_path,
        final_model,
        selected_config,
        mapper.user_ids,
        mapper.restaurant_ids,
        final_metadata,
    )

    with final_metadata_path.open("w", encoding="utf-8") as handle:
        json.dump(
            final_metadata,
            handle,
            indent=2,
            sort_keys=True,
        )

    validation_metadata = build_metadata(
        mapper=mapper,
        train_df=train_df,
        fit_df=fit_df,
        validation_df=validation_df,
        universes=universes,
        active_ids=active_ids,
        selected_config=selected_config,
        selected_summary=selected_summary,
        trained_on="fit_partition_only",
        epochs_trained=int(selected_summary["Best_Epoch"]),
        final_train_loss=None,
        device=device,
    )
    validation_metadata["checkpoint_role"] = "validation_best"
    validation_metadata["final_checkpoint"] = str(
        NCF_BEST_PATH.name
    )

    validation_checkpoint_path = (
        model_dir / "ncf_validation_best.pt"
    )
    validation_metadata_path = (
        model_dir / "ncf_validation_best_metadata.json"
    )

    save_checkpoint(
        validation_checkpoint_path,
        selected_model,
        selected_config,
        mapper.user_ids,
        mapper.restaurant_ids,
        validation_metadata,
    )

    with validation_metadata_path.open(
        "w",
        encoding="utf-8",
    ) as handle:
        json.dump(
            validation_metadata,
            handle,
            indent=2,
            sort_keys=True,
        )

    # ----------------------------------
    # SUMMARY
    # ----------------------------------

    print("\n" + "=" * 70)
    print("TRAINING COMPLETED")
    print("=" * 70)
    print("Final checkpoint:", final_checkpoint_path)
    print("Final metadata:", final_metadata_path)
    print(
        "Validation-best checkpoint:",
        validation_checkpoint_path,
    )
    print(
        "Validation-best metadata:",
        validation_metadata_path,
    )
    print("Training history:", output_dir / "training_history.csv")
    print(
        "Final training history:",
        output_dir / "final_training_history.csv",
    )
    print(
        "Hyperparameter search:",
        output_dir / "hyperparameter_search.csv",
    )
    print("\nValidation-best metrics for selected config:")
    print(
        "  AUC:",
        f"{selected_summary['Best_Val_AUC']:.4f}",
    )
    print(
        "  NDCG@5:",
        f"{selected_summary['Best_Val_NDCG@5']:.4f}",
    )
    print(
        "  HR@5:",
        f"{selected_summary['Best_Val_HR@5']:.4f}",
    )
    print(
        "  MRR:",
        f"{selected_summary['Best_Val_MRR']:.4f}",
    )
    print(
        "  Validation loss:",
        f"{selected_summary['Best_Val_Loss']:.4f}",
    )
    print("\nThe test set was not read by this script.")


if __name__ == "__main__":
    main()
