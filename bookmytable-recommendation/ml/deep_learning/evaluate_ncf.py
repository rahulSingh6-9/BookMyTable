"""Evaluate NCF against Phase 5 baselines under the exact same protocol.

Protocol (identical to Phase 5):

* 17 evaluated users: active strong test labels (``weight >= 4``).
* Relevance: ``interaction_weight >= 4``, binary.
* Candidate universe: active restaurants minus positive training history.
* K = 5.
* Metrics: Precision@5, Recall@5, HitRate@5, NDCG@5, coverage.

Models:

1. Item-Based CF, refit from ``train_interactions.csv`` only (the existing
   ``ml/models/item_based_cf.py`` reads a matrix that contains test signal and
   is deliberately not used).
2. Hybrid (Phase 5 baseline weights).
3. Advanced (Phase 5 baseline weights).
4. NCF (``models/deep_learning/ncf_best.pt``).

The script asserts that Hybrid and Advanced reproduce the saved Phase 5
metrics before writing any Phase 6 result.

Usage (from the project root):

    .\\venv\\Scripts\\python.exe -m ml.deep_learning.evaluate_ncf
"""

from __future__ import annotations

import argparse
import json
import sys
from itertools import combinations
from pathlib import Path

import numpy as np
import pandas as pd
import torch

BASE_DIR = Path(__file__).resolve().parents[2]

for path in [
    BASE_DIR,
    BASE_DIR / "ml" / "models",
    BASE_DIR / "ml" / "features",
    BASE_DIR / "ml" / "evaluation",
]:
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from hybrid_recommendation import (  # noqa: E402
    HybridRecommender,
    recommend_hybrid,
)
from advanced_ranking import (  # noqa: E402
    recommend_advanced,
    score_candidates,
)
from build_ranking_features import (  # noqa: E402
    build_ranking_features,
)
from ranking_utils import (  # noqa: E402
    aggregate_metrics,
    bootstrap_ci,
    bootstrap_paired_difference_ci,
    build_candidate_universe,
    build_ground_truth,
    calculate_metrics,
    get_positive_seen_ids,
    load_data,
    metric_self_test,
    recommendation_coverage,
    top_k_recommendations,
    validate_recommendation_list,
    verify_no_train_test_overlap,
    verify_ranking_features,
    verify_temporal_order,
)
from ml.deep_learning.config import (  # noqa: E402
    DATA_DIR,
    K,
    NCF_BEST_PATH,
    OUTPUT_DIR,
    RELEVANCE_THRESHOLD,
    TRAIN_PATH,
    sha256_file,
)
from ml.deep_learning.dataset import IDMapper  # noqa: E402
from ml.deep_learning.ncf_model import load_checkpoint  # noqa: E402


MODEL_NAMES = [
    "Item-Based CF",
    "Hybrid",
    "Advanced",
    "NCF",
]


# ==================================
# 1. ITEM-BASED CF BASELINE
# ==================================

def build_item_cf_scorer(
    train_df: pd.DataFrame,
    active_restaurant_ids: list[str],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Fit cosine item similarity on positive training interactions only.

    Returns ``(user_item_matrix, item_similarity_df)``. Restaurants outside
    the active set are dropped from the matrix, but their interactions are
    still part of the user's history for seen-item exclusion elsewhere.
    """

    active = sorted(
        {str(value) for value in active_restaurant_ids}
    )

    positive = train_df[
        train_df["interaction_weight"] > 0
    ].copy()

    if positive.empty:
        raise ValueError(
            "Item-Based CF needs at least one positive training row"
        )

    matrix = positive.pivot_table(
        index="user_id",
        columns="restaurant_id",
        values="interaction_weight",
        aggfunc="sum",
        fill_value=0,
    )

    matrix = matrix.reindex(
        columns=active,
        fill_value=0,
    ).astype(float)

    item_matrix = matrix.to_numpy(dtype=float)

    norms = np.linalg.norm(item_matrix, axis=0)
    normalized = np.divide(
        item_matrix,
        norms,
        out=np.zeros_like(item_matrix),
        where=norms > 0,
    )

    similarity = normalized.T @ normalized

    similarity_df = pd.DataFrame(
        similarity,
        index=matrix.columns,
        columns=matrix.columns,
    )

    return matrix, similarity_df


def score_item_cf(
    user_id: str,
    candidate_ids: list[str],
    user_item_matrix: pd.DataFrame,
    similarity_df: pd.DataFrame,
) -> pd.DataFrame:
    """Score candidates with weighted item-item cosine similarity."""

    candidates = [str(value) for value in candidate_ids]

    if user_id not in user_item_matrix.index:
        scores = np.zeros(len(candidates), dtype=float)
    else:
        user_vector = user_item_matrix.loc[user_id].to_numpy(
            dtype=float
        )
        denominator = float(user_vector.sum())

        if denominator <= 0:
            scores = np.zeros(len(candidates), dtype=float)
        else:
            all_scores = similarity_df.to_numpy(dtype=float) @ (
                user_vector
            )
            all_scores = all_scores / denominator
            score_map = dict(
                zip(similarity_df.index, all_scores)
            )
            scores = np.asarray(
                [
                    score_map.get(restaurant_id, 0.0)
                    for restaurant_id in candidates
                ],
                dtype=float,
            )

    if not np.isfinite(scores).all():
        raise ValueError(
            f"Item-Based CF produced non-finite scores for {user_id}"
        )

    return pd.DataFrame({
        "restaurant_id": candidates,
        "item_cf_score": scores,
    })


# ==================================
# 2. NCF SCORING
# ==================================

@torch.no_grad()
def score_ncf(
    model,
    mapper: IDMapper,
    user_id: str,
    candidate_ids: list[str],
    device: torch.device,
) -> pd.DataFrame:
    candidates = [str(value) for value in candidate_ids]

    user_index = mapper.user_index(user_id)
    item_indices = [
        mapper.restaurant_index(restaurant_id)
        for restaurant_id in candidates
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

    if not np.isfinite(scores).all():
        raise ValueError(
            f"NCF produced non-finite scores for {user_id}"
        )

    return pd.DataFrame({
        "restaurant_id": candidates,
        "ncf_score": scores,
    })


# ==================================
# 3. PHASE 5 CONSISTENCY CHECK
# ==================================

def assert_phase5_reproduction(
    results_df: pd.DataFrame,
) -> None:
    """Fail loudly if Hybrid or Advanced differ from Phase 5.

    The two baselines are deterministic under the shared protocol. A
    mismatch means the evaluation adapter changed the candidate universe,
    the feature table, or the ranking rules, so Phase 6 numbers would not be
    comparable.
    """

    phase5_path = DATA_DIR / "ranking_model_evaluation.csv"

    if not phase5_path.exists():
        raise FileNotFoundError(
            "Phase 5 baseline results are missing: "
            f"{phase5_path}"
        )

    phase5 = pd.read_csv(phase5_path).set_index("Model")
    current = results_df.set_index("Model")

    columns = [
        "Evaluated_Users",
        "Eligible_Users",
        "PRECISION@5",
        "RECALL@5",
        "HIT_RATE@5",
        "NDCG@5",
        "Candidate_Coverage",
        "Relevant_Item_Coverage",
        "Recommendation_Coverage",
        "Unique_Recommended_Items",
        "Mean_Candidate_Pool",
        "Candidate_Universe_Jaccard",
        "Relevance_Threshold",
    ]

    failures: list[str] = []

    for model_name in ["Hybrid", "Advanced"]:
        if model_name not in phase5.index:
            raise ValueError(
                f"Phase 5 results do not contain {model_name}"
            )

        for column in columns:
            expected = float(phase5.loc[model_name, column])
            actual = float(current.loc[model_name, column])

            if not np.isclose(
                actual,
                expected,
                rtol=0.0,
                atol=1e-9,
            ):
                failures.append(
                    f"{model_name}.{column}: "
                    f"Phase 6={actual} vs Phase 5={expected}"
                )

    if failures:
        raise RuntimeError(
            "Phase 5 reproduction failed:\n- "
            + "\n- ".join(failures)
        )

    print(
        "Phase 5 reproduction check: PASS "
        "(Hybrid and Advanced match exactly)"
    )


# ==================================
# 4. MAIN
# ==================================

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate the Phase 6 NCF model."
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=NCF_BEST_PATH,
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=OUTPUT_DIR,
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    checkpoint_path = args.checkpoint.resolve()
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    metric_self_test()

    users, restaurants, train_df, test_df = load_data(
        DATA_DIR
    )

    active_restaurants = restaurants[
        restaurants["is_active"] == True
    ].copy()
    active_ids = set(
        active_restaurants["restaurant_id"].astype(str)
    )

    print("\n" + "=" * 70)
    print("PHASE 6 - NCF RANKING EVALUATION")
    print("=" * 70)
    print("Training interactions:", len(train_df))
    print("Test interactions:", len(test_df))
    print("Active restaurants:", len(active_ids))
    print("Checkpoint:", checkpoint_path)

    # ----------------------------------
    # GROUND TRUTH + LEAKAGE CHECKS
    # ----------------------------------

    ground_truth, diagnostics = build_ground_truth(
        test_df,
        restaurants,
        relevance_threshold=RELEVANCE_THRESHOLD,
    )

    print("\nGround truth")
    print(
        "  Unique test pairs:",
        diagnostics["unique_test_pairs"],
    )
    print(
        "  Strong test pairs:",
        diagnostics["strong_pairs"],
    )
    print(
        "  Active strong pairs used:",
        diagnostics["active_strong_pairs"],
    )
    print(
        "  Eligible users:",
        len(ground_truth),
    )

    verify_no_train_test_overlap(train_df, test_df)
    verify_temporal_order(train_df, test_df)

    recomputed_features = build_ranking_features(
        restaurants,
        train_df,
    )
    verify_ranking_features(
        recomputed_features,
        DATA_DIR / "restaurant_ranking_features.csv",
    )

    print("  Train/test overlap: 0")
    print("  Temporal violations: 0")
    print("  Ranking feature provenance: verified")

    # ----------------------------------
    # MODELS
    # ----------------------------------

    recommender = HybridRecommender(train_df)

    user_item_matrix, item_similarity_df = build_item_cf_scorer(
        train_df,
        sorted(active_ids),
    )

    if not checkpoint_path.exists():
        raise FileNotFoundError(
            f"NCF checkpoint not found: {checkpoint_path}. "
            "Run ml.deep_learning.train_ncf first."
        )

    metadata_path = (
        checkpoint_path.parent
        / "ncf_best_metadata.json"
    )

    if (
        checkpoint_path.name == "ncf_best.pt"
        and metadata_path.exists()
    ):
        with metadata_path.open(
            "r",
            encoding="utf-8",
        ) as handle:
            checkpoint_metadata = json.load(handle)

        expected_hash = checkpoint_metadata.get(
            "train_csv_sha256"
        )

        if (
            expected_hash
            and sha256_file(TRAIN_PATH) != expected_hash
        ):
            raise RuntimeError(
                "ncf_best.pt was trained on a different "
                "train_interactions.csv"
            )

    device = torch.device("cpu")
    ncf_model, ncf_config, ncf_payload = load_checkpoint(
        checkpoint_path,
        device=device,
    )
    mapper = IDMapper.from_metadata(ncf_payload)

    if mapper.user_ids != sorted(users["user_id"].tolist()):
        raise ValueError(
            "NCF user vocabulary does not match users.csv"
        )

    if mapper.restaurant_ids != sorted(
        restaurants["restaurant_id"].tolist()
    ):
        raise ValueError(
            "NCF restaurant vocabulary does not match "
            "restaurants.csv"
        )

    print(
        "\nNCF checkpoint loaded | config "
        f"{ncf_config.config_id} | "
        f"parameters {ncf_model.count_parameters()} | "
        f"epochs {ncf_payload['metadata'].get('epochs_trained')}"
    )

    # ----------------------------------
    # USER LOOP
    # ----------------------------------

    model_metrics = {
        model_name: [] for model_name in MODEL_NAMES
    }
    model_recommendations = {
        model_name: [] for model_name in MODEL_NAMES
    }
    model_candidate_sets = {
        model_name: [] for model_name in MODEL_NAMES
    }

    per_user_rows: list[dict[str, object]] = []
    evaluated_users: list[str] = []
    candidate_pool_sizes: list[int] = []

    users_with_enough_candidates = 0
    users_with_relevant_candidate = 0
    excluded_no_candidates = 0

    restaurant_names = (
        restaurants.set_index("restaurant_id")["name"]
        .astype(str)
        .to_dict()
    )

    for user_id in sorted(ground_truth):
        relevant_items = ground_truth[user_id]

        candidate_universe = build_candidate_universe(
            user_id,
            active_ids,
            train_df,
        )

        candidate_pool_sizes.append(
            len(candidate_universe)
        )

        if len(candidate_universe) >= K:
            users_with_enough_candidates += 1

        if relevant_items.intersection(candidate_universe):
            users_with_relevant_candidate += 1

        if len(candidate_universe) < K:
            excluded_no_candidates += 1
            continue

        scored = score_candidates(
            user_id=user_id,
            top_n=None,
            candidate_ids=candidate_universe,
            recommender=recommender,
            ranking_features_df=recomputed_features,
            content_weight=0.40,
            cf_weight=0.60,
            hybrid_weight=0.50,
            popularity_weight=0.20,
            rating_weight=0.20,
            recency_weight=0.10,
            cuisine_context_weight=0.10,
            base_ranking_weight=0.90,
        )

        if scored.empty:
            raise ValueError(
                f"No scored candidates for user {user_id}"
            )

        scored_ids = set(
            scored["restaurant_id"].astype(str)
        )

        if scored_ids != set(candidate_universe):
            raise ValueError(
                f"Candidate universe mismatch for {user_id}"
            )

        for score_column in [
            "hybrid_score",
            "final_score",
        ]:
            values = pd.to_numeric(
                scored[score_column],
                errors="coerce",
            ).to_numpy()

            if not np.isfinite(values).all():
                raise ValueError(
                    f"{score_column} contains NaN/inf for {user_id}"
                )

        # Public baseline functions must agree with the shared table,
        # exactly as in Phase 5.
        direct_hybrid = recommend_hybrid(
            user_id=user_id,
            top_n=K,
            candidate_ids=candidate_universe,
            recommender=recommender,
        )
        table_hybrid = top_k_recommendations(
            scored,
            "hybrid_score",
            K,
        )

        if (
            direct_hybrid["restaurant_id"]
            .astype(str)
            .tolist()
            != table_hybrid
        ):
            raise ValueError(
                f"Hybrid ranking mismatch for {user_id}"
            )

        direct_advanced = recommend_advanced(
            user_id=user_id,
            top_n=K,
            candidate_ids=candidate_universe,
            recommender=recommender,
            ranking_features_df=recomputed_features,
        )
        # Phase 5 note: recommend_advanced() truncates the shared table
        # after sorting by contextual_score, so its public output matches
        # the Contextual column, not the Advanced final_score column.
        table_contextual = top_k_recommendations(
            scored,
            "contextual_score",
            K,
        )

        if (
            direct_advanced["restaurant_id"]
            .astype(str)
            .tolist()
            != table_contextual
        ):
            raise ValueError(
                f"Contextual ranking mismatch for {user_id}"
            )

        item_cf_table = score_item_cf(
            user_id,
            candidate_universe,
            user_item_matrix,
            item_similarity_df,
        )
        ncf_table = score_ncf(
            ncf_model,
            mapper,
            user_id,
            candidate_universe,
            device,
        )

        table_advanced = top_k_recommendations(
            scored,
            "final_score",
            K,
        )

        recommendations = {
            "Item-Based CF": top_k_recommendations(
                item_cf_table,
                "item_cf_score",
                K,
            ),
            "Hybrid": table_hybrid,
            "Advanced": table_advanced,
            "NCF": top_k_recommendations(
                ncf_table,
                "ncf_score",
                K,
            ),
        }

        score_tables = {
            "Item-Based CF": (
                item_cf_table,
                "item_cf_score",
            ),
            "Hybrid": (scored, "hybrid_score"),
            "Advanced": (scored, "final_score"),
            "NCF": (ncf_table, "ncf_score"),
        }

        seen_ids = get_positive_seen_ids(
            train_df,
            user_id,
        )

        relevant_label = ";".join(
            sorted(relevant_items)
        )

        for model_name in MODEL_NAMES:
            recs = recommendations[model_name]

            validate_recommendation_list(
                recs,
                active_ids,
                seen_ids,
                K,
            )

            metrics = calculate_metrics(
                recs,
                relevant_items,
                K,
            )

            model_metrics[model_name].append(metrics)
            model_recommendations[model_name].append(recs)
            model_candidate_sets[model_name].append(
                set(candidate_universe)
            )

            table, score_column = score_tables[model_name]
            score_map = dict(zip(
                table["restaurant_id"].astype(str),
                pd.to_numeric(
                    table[score_column],
                    errors="coerce",
                ),
            ))

            for rank, restaurant_id in enumerate(
                recs,
                start=1,
            ):
                per_user_rows.append({
                    "User_ID": user_id,
                    "Model": model_name,
                    "Rank": rank,
                    "Restaurant_ID": restaurant_id,
                    "Name": restaurant_names.get(
                        restaurant_id,
                        "",
                    ),
                    "Score": float(
                        score_map[restaurant_id]
                    ),
                    "Is_Relevant": int(
                        restaurant_id in relevant_items
                    ),
                    "User_Hit": int(
                        metrics["hit_rate"]
                    ),
                    "User_NDCG@5": float(
                        metrics["ndcg"]
                    ),
                    "Candidate_Pool": len(
                        candidate_universe
                    ),
                    "Relevant_Item": relevant_label,
                })

        evaluated_users.append(user_id)

    # ----------------------------------
    # AGGREGATE
    # ----------------------------------

    eligible_users = len(ground_truth)
    evaluated_count = len(evaluated_users)

    candidate_coverage = (
        users_with_enough_candidates / eligible_users
    )
    relevant_item_coverage = (
        users_with_relevant_candidate / eligible_users
    )

    jaccard_scores: list[float] = []

    for model_a, model_b in combinations(MODEL_NAMES, 2):
        for set_a, set_b in zip(
            model_candidate_sets[model_a],
            model_candidate_sets[model_b],
        ):
            union = set_a | set_b
            if union:
                jaccard_scores.append(
                    len(set_a & set_b) / len(union)
                )

    candidate_universe_jaccard = (
        float(np.mean(jaccard_scores))
        if jaccard_scores
        else 1.0
    )

    result_rows: list[dict[str, object]] = []

    for model_name in MODEL_NAMES:
        metrics = aggregate_metrics(
            model_metrics[model_name]
        )
        ndcg_values = [
            row["ndcg"]
            for row in model_metrics[model_name]
        ]
        ci_low, ci_high = bootstrap_ci(
            ndcg_values,
            n_boot=2000,
            seed=42,
        )

        unique_ids = set()
        for recs in model_recommendations[model_name]:
            unique_ids.update(recs)

        result_rows.append({
            "Model": model_name,
            "Evaluated_Users": evaluated_count,
            "Eligible_Users": eligible_users,
            "PRECISION@5": metrics["precision"],
            "RECALL@5": metrics["recall"],
            "HIT_RATE@5": metrics["hit_rate"],
            "NDCG@5": metrics["ndcg"],
            "NDCG@5_CI_Low": ci_low,
            "NDCG@5_CI_High": ci_high,
            "Candidate_Coverage": candidate_coverage,
            "Relevant_Item_Coverage": relevant_item_coverage,
            "Recommendation_Coverage": recommendation_coverage(
                model_recommendations[model_name],
                active_ids,
            ),
            "Unique_Recommended_Items": len(unique_ids),
            "Mean_Candidate_Pool": float(
                np.mean(candidate_pool_sizes)
            ),
            "Candidate_Universe_Jaccard": (
                candidate_universe_jaccard
            ),
            "Relevance_Threshold": RELEVANCE_THRESHOLD,
        })

    results_df = pd.DataFrame(result_rows)

    assert_phase5_reproduction(results_df)

    results_path = output_dir / "evaluation_results.csv"
    results_df.to_csv(results_path, index=False)

    # ----------------------------------
    # PAIRED COMPARISONS
    # ----------------------------------

    paired_rows: list[dict[str, object]] = []

    for model_a, model_b in combinations(MODEL_NAMES, 2):
        values_a = np.asarray([
            row["ndcg"]
            for row in model_metrics[model_a]
        ])
        values_b = np.asarray([
            row["ndcg"]
            for row in model_metrics[model_b]
        ])

        ci_low, ci_high = bootstrap_paired_difference_ci(
            values_a,
            values_b,
            n_boot=2000,
            seed=42,
        )

        paired_rows.append({
            "Comparison": f"{model_a} vs {model_b}",
            "Model_A": model_a,
            "Model_B": model_b,
            "Mean_NDCG_A": float(values_a.mean()),
            "Mean_NDCG_B": float(values_b.mean()),
            "Mean_Difference_A_minus_B": float(
                (values_a - values_b).mean()
            ),
            "Difference_CI_Low": ci_low,
            "Difference_CI_High": ci_high,
            "A_Wins": int((values_a > values_b).sum()),
            "B_Wins": int((values_b > values_a).sum()),
            "Ties": int((values_a == values_b).sum()),
            "Evaluated_Users": evaluated_count,
        })

    paired_df = pd.DataFrame(paired_rows)
    paired_df.to_csv(
        output_dir / "paired_comparisons.csv",
        index=False,
    )

    per_user_df = pd.DataFrame(per_user_rows)
    per_user_df.to_csv(
        output_dir / "per_user_recommendations.csv",
        index=False,
    )

    # ----------------------------------
    # DISPLAY
    # ----------------------------------

    print("\n" + "=" * 70)
    print("EVALUATION RESULTS")
    print("=" * 70)

    display_columns = [
        "Model",
        "Evaluated_Users",
        "PRECISION@5",
        "RECALL@5",
        "HIT_RATE@5",
        "NDCG@5",
        "NDCG@5_CI_Low",
        "NDCG@5_CI_High",
    ]

    print(
        results_df[display_columns].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )

    print("\nCoverage")
    print(
        "  Candidate coverage:",
        f"{candidate_coverage:.4f}",
    )
    print(
        "  Relevant-item coverage:",
        f"{relevant_item_coverage:.4f}",
    )
    print(
        "  Users excluded for fewer than K candidates:",
        excluded_no_candidates,
    )
    print(
        "  Mean candidate pool:",
        f"{np.mean(candidate_pool_sizes):.2f}",
    )
    print(
        "  Candidate universe Jaccard:",
        f"{candidate_universe_jaccard:.4f}",
    )
    print(
        "  Recommendation coverage:",
        ", ".join(
            f"{row['Model']}="
            f"{row['Recommendation_Coverage']:.4f}"
            for row in result_rows
        ),
    )

    print("\nPaired NDCG@5 comparisons")
    print(
        paired_df[[
            "Comparison",
            "Mean_Difference_A_minus_B",
            "Difference_CI_Low",
            "Difference_CI_High",
            "A_Wins",
            "B_Wins",
            "Ties",
        ]].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )

    print("\nPer-user NDCG@5")
    ndcg_pivot = per_user_df.pivot_table(
        index="User_ID",
        columns="Model",
        values="User_NDCG@5",
        aggfunc="first",
    ).reset_index()
    print(
        ndcg_pivot.to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}",
        )
    )

    print("\nOutputs")
    print("  Evaluation:", results_path)
    print(
        "  Paired comparisons:",
        output_dir / "paired_comparisons.csv",
    )
    print(
        "  Per-user recommendations:",
        output_dir / "per_user_recommendations.csv",
    )

    print("\n" + "=" * 70)
    print("EVALUATION COMPLETED")
    print("=" * 70)


if __name__ == "__main__":
    main()
