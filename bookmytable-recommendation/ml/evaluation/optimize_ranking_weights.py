
from pathlib import Path
import sys

import numpy as np
import pandas as pd


# --------------------------------------------------
# PATH CONFIGURATION
# --------------------------------------------------

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"
MODEL_DIR = BASE_DIR / "ml" / "models"
FEATURES_DIR = BASE_DIR / "ml" / "features"
EVALUATION_DIR = Path(__file__).resolve().parent

sys.path.insert(0, str(MODEL_DIR))
sys.path.insert(0, str(FEATURES_DIR))
sys.path.insert(0, str(EVALUATION_DIR))

from hybrid_recommendation import HybridRecommender  # noqa: E402
from advanced_ranking import score_candidates  # noqa: E402
from build_ranking_features import (  # noqa: E402
    build_ranking_features
)
from ranking_utils import (  # noqa: E402
    aggregate_metrics,
    bootstrap_paired_difference_ci,
    build_candidate_universe,
    build_ground_truth,
    calculate_metrics,
    load_data,
    top_k_recommendations
)


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

K = 5
RELEVANCE_THRESHOLD = 4

BASELINE_CONFIG = {
    "content_weight": 0.40,
    "cf_weight": 0.60,
    "hybrid_weight": 0.50,
    "popularity_weight": 0.20,
    "rating_weight": 0.20,
    "recency_weight": 0.10,
    "cuisine_context_weight": 0.10
}

OUTPUT_PATH = DATA_DIR / "ranking_optimization_results.csv"
GRID_OUTPUT_PATH = DATA_DIR / "ranking_optimization_grid.csv"


# --------------------------------------------------
# VALIDATION SPLIT
# --------------------------------------------------

def build_validation_split(
    train_df,
    restaurants_df
):
    """
    Leave-latest-out validation split built entirely from training data.

    The latest interaction per user is held out as the validation label.
    The model and ranking features are fitted on all remaining interactions.
    """

    ordered = train_df.sort_values(
        by=["user_id", "timestamp"],
        kind="mergesort"
    )

    validation_rows = ordered.groupby(
        "user_id",
        as_index=False
    ).tail(1)

    fit_train = train_df.drop(
        validation_rows.index
    ).copy()

    active_ids = set(
        restaurants_df.loc[
            restaurants_df["is_active"] == True,
            "restaurant_id"
        ].astype(str)
    )

    positive_fit_users = set(
        fit_train.loc[
            fit_train["interaction_weight"] > 0,
            "user_id"
        ].astype(str)
    )

    validation_rows = validation_rows[
        (validation_rows["interaction_weight"] >=
         RELEVANCE_THRESHOLD) &
        (validation_rows["restaurant_id"].isin(active_ids)) &
        (validation_rows["user_id"].isin(positive_fit_users))
    ].copy()

    validation_ground_truth = (
        validation_rows
        .groupby("user_id")["restaurant_id"]
        .agg(lambda values: set(values.astype(str)))
        .to_dict()
    )

    diagnostics = {
        "fit_rows": len(fit_train),
        "validation_rows_total": len(
            ordered.groupby("user_id").tail(1)
        ),
        "validation_strong_active_users": len(
            validation_ground_truth
        ),
        "positive_fit_users": len(positive_fit_users)
    }

    return fit_train, validation_ground_truth, diagnostics


# --------------------------------------------------
# CONFIGURATION EVALUATION
# --------------------------------------------------

def evaluate_configuration(
    tables,
    ground_truth,
    config,
    score_mode
):
    """
    Evaluate a weight configuration on cached candidate tables.

    score_mode:
      - "hybrid"     -> hybrid_score
      - "final"      -> advanced final_score
      - "contextual" -> contextual_score
    """

    content_weight = config["content_weight"]
    cf_weight = config["cf_weight"]
    hybrid_weight = config["hybrid_weight"]
    popularity_weight = config["popularity_weight"]
    rating_weight = config["rating_weight"]
    recency_weight = config["recency_weight"]
    cuisine_context_weight = config[
        "cuisine_context_weight"
    ]

    if not np.isclose(
        content_weight + cf_weight,
        1.0
    ):
        raise ValueError(
            "Content and CF weights must sum to 1.0"
        )

    if not np.isclose(
        hybrid_weight
        + popularity_weight
        + rating_weight
        + recency_weight,
        1.0
    ):
        raise ValueError(
            "Advanced ranking weights must sum to 1.0"
        )

    if not np.isclose(
        (1.0 - cuisine_context_weight)
        + cuisine_context_weight,
        1.0
    ):
        raise ValueError(
            "Contextual weights must sum to 1.0"
        )

    metric_rows = []
    per_user_ndcg = []

    for user_id in sorted(ground_truth):

        table = tables[user_id]

        hybrid_score = (
            content_weight * table["content_normalized"]
            +
            cf_weight * table["cf_normalized"]
        )

        final_score = (
            hybrid_weight * hybrid_score
            +
            popularity_weight * table["popularity_score"]
            +
            rating_weight * table["rating_score"]
            +
            recency_weight * table["recency_score"]
        )

        if score_mode == "hybrid":
            score = hybrid_score
        elif score_mode == "final":
            score = final_score
        elif score_mode == "contextual":
            score = (
                (1.0 - cuisine_context_weight) * final_score
                +
                cuisine_context_weight *
                table["cuisine_match_score"]
            )
        else:
            raise ValueError(
                f"Unknown score mode: {score_mode}"
            )

        ranking_table = pd.DataFrame({
            "restaurant_id": table["restaurant_id"],
            "score": score
        })

        recommendations = top_k_recommendations(
            ranking_table,
            "score",
            K
        )

        metrics = calculate_metrics(
            recommendations,
            ground_truth[user_id],
            K
        )

        metric_rows.append(metrics)
        per_user_ndcg.append(metrics["ndcg"])

    aggregated = aggregate_metrics(metric_rows)

    return {
        "metrics": aggregated,
        "per_user_ndcg": per_user_ndcg,
        "evaluated_users": len(ground_truth)
    }


def configuration_distance(config, reference):

    return sum(
        abs(
            config[key] - reference[key]
        )
        for key in [
            "content_weight",
            "hybrid_weight",
            "popularity_weight",
            "rating_weight",
            "recency_weight"
        ]
    )


def result_row(
    stage,
    model,
    configuration,
    config,
    evaluation,
    selected=False,
    adopted=False,
    notes=""
):

    metrics = evaluation["metrics"]

    return {
        "Stage": stage,
        "Model": model,
        "Configuration": configuration,
        "Content_Weight": config["content_weight"],
        "CF_Weight": config["cf_weight"],
        "Hybrid_Weight": config["hybrid_weight"],
        "Popularity_Weight": config["popularity_weight"],
        "Rating_Weight": config["rating_weight"],
        "Recency_Weight": config["recency_weight"],
        "Cuisine_Context_Weight": config[
            "cuisine_context_weight"
        ],
        "Evaluated_Users": evaluation["evaluated_users"],
        "Precision@5": metrics["precision"],
        "Recall@5": metrics["recall"],
        "HitRate@5": metrics["hit_rate"],
        "NDCG@5": metrics["ndcg"],
        "Selected": selected,
        "Adopted": adopted,
        "Notes": notes
    }


# --------------------------------------------------
# TEST EVALUATION
# --------------------------------------------------

def build_test_tables(
    restaurants,
    train_df,
    test_df
):
    active_restaurants = restaurants[
        restaurants["is_active"] == True
    ].copy()

    active_ids = set(
        active_restaurants["restaurant_id"].astype(str)
    )

    ground_truth, _ = build_ground_truth(
        test_df,
        restaurants,
        relevance_threshold=RELEVANCE_THRESHOLD
    )

    recommender = HybridRecommender(train_df)

    features = build_ranking_features(
        restaurants,
        train_df
    )

    tables = {}

    for user_id in sorted(ground_truth):

        candidate_universe = build_candidate_universe(
            user_id,
            active_ids,
            train_df
        )

        scored = score_candidates(
            user_id=user_id,
            top_n=None,
            candidate_ids=candidate_universe,
            recommender=recommender,
            ranking_features_df=features
        )

        if scored.empty:
            raise ValueError(
                f"No scored candidates for test user {user_id}"
            )

        tables[user_id] = scored

    return ground_truth, tables


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():

    _, restaurants, train_df, test_df = load_data(
        DATA_DIR
    )

    active_restaurants = restaurants[
        restaurants["is_active"] == True
    ].copy()

    active_ids = set(
        active_restaurants["restaurant_id"].astype(str)
    )

    print("\n" + "=" * 65)
    print("RANKING WEIGHT OPTIMIZATION")
    print("=" * 65)

    # ----------------------------------------------
    # VALIDATION DATA
    # ----------------------------------------------

    fit_train, validation_gt, split_diagnostics = (
        build_validation_split(
            train_df,
            restaurants
        )
    )

    print("Fit interactions:", len(fit_train))
    print(
        "Validation users with strong active labels:",
        split_diagnostics[
            "validation_strong_active_users"
        ]
    )

    if len(validation_gt) < 5:
        raise ValueError(
            "Not enough validation users for weight optimization"
        )

    validation_recommender = HybridRecommender(fit_train)

    validation_features = build_ranking_features(
        restaurants,
        fit_train
    )

    validation_tables = {}

    for user_id in sorted(validation_gt):

        candidate_universe = build_candidate_universe(
            user_id,
            active_ids,
            fit_train
        )

        scored = score_candidates(
            user_id=user_id,
            top_n=None,
            candidate_ids=candidate_universe,
            recommender=validation_recommender,
            ranking_features_df=validation_features
        )

        if scored.empty:
            raise ValueError(
                f"No validation candidates for {user_id}"
            )

        validation_tables[user_id] = scored

    # ----------------------------------------------
    # BASELINE VALIDATION
    # ----------------------------------------------

    baseline_validation = {
        "Hybrid": evaluate_configuration(
            validation_tables,
            validation_gt,
            BASELINE_CONFIG,
            "hybrid"
        ),
        "Advanced": evaluate_configuration(
            validation_tables,
            validation_gt,
            BASELINE_CONFIG,
            "final"
        ),
        "Contextual": evaluate_configuration(
            validation_tables,
            validation_gt,
            BASELINE_CONFIG,
            "contextual"
        )
    }

    print("\nValidation Baseline")
    for model_name, evaluation in baseline_validation.items():
        metrics = evaluation["metrics"]
        print(
            f"{model_name:10s} "
            f"NDCG@5={metrics['ndcg']:.4f} "
            f"HR@5={metrics['hit_rate']:.4f}"
        )

    # ----------------------------------------------
    # GRID SEARCH
    # ----------------------------------------------

    content_weights = [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
    hybrid_weights = [0.4, 0.5, 0.6, 0.7, 0.8]
    popularity_weights = [0.0, 0.1, 0.2, 0.3]
    rating_weights = [0.0, 0.1, 0.2, 0.3]

    grid_results = []

    for content_weight in content_weights:
        for hybrid_weight in hybrid_weights:
            for popularity_weight in popularity_weights:
                for rating_weight in rating_weights:

                    recency_weight = round(
                        1.0
                        - hybrid_weight
                        - popularity_weight
                        - rating_weight,
                        4
                    )

                    if recency_weight < -1e-9:
                        continue

                    if recency_weight > 0.3 + 1e-9:
                        continue

                    config = {
                        "content_weight": content_weight,
                        "cf_weight": round(
                            1.0 - content_weight,
                            4
                        ),
                        "hybrid_weight": hybrid_weight,
                        "popularity_weight": popularity_weight,
                        "rating_weight": rating_weight,
                        "recency_weight": recency_weight,
                        "cuisine_context_weight": 0.0
                    }

                    evaluation = evaluate_configuration(
                        validation_tables,
                        validation_gt,
                        config,
                        "final"
                    )

                    grid_results.append({
                        "config": config,
                        "evaluation": evaluation
                    })

    grid_results.sort(
        key=lambda row: (
            row["evaluation"]["metrics"]["ndcg"],
            row["evaluation"]["metrics"]["hit_rate"],
            row["evaluation"]["metrics"]["recall"],
            -configuration_distance(
                row["config"],
                BASELINE_CONFIG
            )
        ),
        reverse=True
    )

    best_grid = grid_results[0]

    print(
        "\nGrid configurations evaluated:",
        len(grid_results)
    )
    print(
        "Best validation grid config NDCG@5:",
        f"{best_grid['evaluation']['metrics']['ndcg']:.4f}"
    )

    # ----------------------------------------------
    # CUISINE CONTEXT WEIGHT
    # ----------------------------------------------

    cuisine_context_weights = [
        0.0,
        0.05,
        0.1,
        0.2,
        0.3
    ]

    contextual_results = []

    for cuisine_context_weight in cuisine_context_weights:

        config = best_grid["config"].copy()
        config["cuisine_context_weight"] = (
            cuisine_context_weight
        )

        evaluation = evaluate_configuration(
            validation_tables,
            validation_gt,
            config,
            "contextual"
        )

        contextual_results.append({
            "config": config,
            "evaluation": evaluation
        })

    contextual_results.sort(
        key=lambda row: (
            row["evaluation"]["metrics"]["ndcg"],
            row["evaluation"]["metrics"]["hit_rate"],
            -abs(
                row["config"]["cuisine_context_weight"]
                - BASELINE_CONFIG[
                    "cuisine_context_weight"
                ]
            )
        ),
        reverse=True
    )

    best_contextual = contextual_results[0]
    selected_config = best_contextual["config"].copy()

    # ----------------------------------------------
    # FEATURE ABLATIONS
    # ----------------------------------------------

    ablation_configs = [
        (
            "Popularity only",
            {
                **BASELINE_CONFIG,
                "hybrid_weight": 0.0,
                "popularity_weight": 1.0,
                "rating_weight": 0.0,
                "recency_weight": 0.0
            },
            "final"
        ),
        (
            "Rating only",
            {
                **BASELINE_CONFIG,
                "hybrid_weight": 0.0,
                "popularity_weight": 0.0,
                "rating_weight": 1.0,
                "recency_weight": 0.0
            },
            "final"
        ),
        (
            "Recency only",
            {
                **BASELINE_CONFIG,
                "hybrid_weight": 0.0,
                "popularity_weight": 0.0,
                "rating_weight": 0.0,
                "recency_weight": 1.0
            },
            "final"
        ),
        (
            "Hybrid only",
            {
                **BASELINE_CONFIG,
                "hybrid_weight": 1.0,
                "popularity_weight": 0.0,
                "rating_weight": 0.0,
                "recency_weight": 0.0
            },
            "final"
        ),
        (
            "Hybrid + Popularity",
            {
                **BASELINE_CONFIG,
                "hybrid_weight": 0.8,
                "popularity_weight": 0.2,
                "rating_weight": 0.0,
                "recency_weight": 0.0
            },
            "final"
        ),
        (
            "Hybrid + Rating",
            {
                **BASELINE_CONFIG,
                "hybrid_weight": 0.8,
                "popularity_weight": 0.0,
                "rating_weight": 0.2,
                "recency_weight": 0.0
            },
            "final"
        ),
        (
            "Hybrid + Recency",
            {
                **BASELINE_CONFIG,
                "hybrid_weight": 0.9,
                "popularity_weight": 0.0,
                "rating_weight": 0.0,
                "recency_weight": 0.1
            },
            "final"
        ),
        (
            "Full baseline",
            BASELINE_CONFIG,
            "final"
        ),
        (
            "Contextual baseline",
            BASELINE_CONFIG,
            "contextual"
        )
    ]

    ablation_results = []

    for name, config, score_mode in ablation_configs:

        evaluation = evaluate_configuration(
            validation_tables,
            validation_gt,
            config,
            score_mode
        )

        ablation_results.append({
            "name": name,
            "config": config,
            "evaluation": evaluation,
            "score_mode": score_mode
        })

    # ----------------------------------------------
    # SELECTION EVIDENCE
    # ----------------------------------------------

    selected_advanced_validation = evaluate_configuration(
        validation_tables,
        validation_gt,
        selected_config,
        "final"
    )

    selected_contextual_validation = evaluate_configuration(
        validation_tables,
        validation_gt,
        selected_config,
        "contextual"
    )

    validation_difference_ci = bootstrap_paired_difference_ci(
        selected_advanced_validation["per_user_ndcg"],
        baseline_validation["Advanced"]["per_user_ndcg"],
        n_boot=2000,
        seed=42
    )

    validation_improvement = (
        selected_advanced_validation["metrics"]["ndcg"]
        - baseline_validation["Advanced"]["metrics"]["ndcg"]
    )

    validation_evidence_supports = (
        validation_difference_ci[0] > 0
    )

    print("\nValidation Selection")
    print(
        "Selected config:",
        selected_config
    )
    print(
        "Baseline Advanced NDCG@5:",
        f"{baseline_validation['Advanced']['metrics']['ndcg']:.4f}"
    )
    print(
        "Selected Advanced NDCG@5:",
        f"{selected_advanced_validation['metrics']['ndcg']:.4f}"
    )
    print(
        "Validation improvement:",
        f"{validation_improvement:+.4f}"
    )
    print(
        "Paired bootstrap 95% CI:",
        f"[{validation_difference_ci[0]:.4f}, "
        f"{validation_difference_ci[1]:.4f}]"
    )
    print(
        "Validation evidence supports adoption:",
        validation_evidence_supports
    )

    # ----------------------------------------------
    # TEST EVALUATION
    # ----------------------------------------------

    test_gt, test_tables = build_test_tables(
        restaurants,
        train_df,
        test_df
    )

    test_results = {
        "Hybrid": evaluate_configuration(
            test_tables,
            test_gt,
            BASELINE_CONFIG,
            "hybrid"
        ),
        "Advanced": evaluate_configuration(
            test_tables,
            test_gt,
            BASELINE_CONFIG,
            "final"
        ),
        "Contextual": evaluate_configuration(
            test_tables,
            test_gt,
            BASELINE_CONFIG,
            "contextual"
        )
    }

    selected_test_advanced = evaluate_configuration(
        test_tables,
        test_gt,
        selected_config,
        "final"
    )

    selected_test_contextual = evaluate_configuration(
        test_tables,
        test_gt,
        selected_config,
        "contextual"
    )

    test_not_worse = (
        selected_test_advanced["metrics"]["ndcg"] >=
        test_results["Advanced"]["metrics"]["ndcg"]
    )

    # Adoption is decided on validation evidence only. The test result is
    # a post-selection sanity check and is not a decision input.
    adopt_selected = validation_evidence_supports

    print("\nTest Baseline")
    for model_name, evaluation in test_results.items():
        metrics = evaluation["metrics"]
        print(
            f"{model_name:10s} "
            f"NDCG@5={metrics['ndcg']:.4f} "
            f"HR@5={metrics['hit_rate']:.4f}"
        )

    print("\nTest Validation-Selected Config")
    print(
        "Advanced NDCG@5:",
        f"{selected_test_advanced['metrics']['ndcg']:.4f}"
    )
    print(
        "Contextual NDCG@5:",
        f"{selected_test_contextual['metrics']['ndcg']:.4f}"
    )
    print(
        "Adopt selected config:",
        adopt_selected
    )
    print(
        "Test non-regression check (diagnostic only):",
        test_not_worse
    )

    # ----------------------------------------------
    # SAVE RESULTS
    # ----------------------------------------------

    output_rows = []

    for model_name in ["Hybrid", "Advanced", "Contextual"]:
        output_rows.append(
            result_row(
                "validation",
                model_name,
                "baseline",
                BASELINE_CONFIG,
                baseline_validation[model_name],
                selected=False,
                adopted=not adopt_selected,
                notes="Baseline validation configuration"
            )
        )

    for ablation in ablation_results:
        output_rows.append(
            result_row(
                "validation",
                (
                    "Contextual"
                    if ablation["score_mode"] == "contextual"
                    else "Advanced"
                ),
                f"ablation: {ablation['name']}",
                ablation["config"],
                ablation["evaluation"],
                selected=False,
                adopted=False,
                notes="Feature ablation on validation data"
            )
        )

    for rank, grid_row in enumerate(
        grid_results[:10],
        start=1
    ):
        output_rows.append(
            result_row(
                "validation",
                "Advanced",
                f"grid_rank_{rank}",
                grid_row["config"],
                grid_row["evaluation"],
                selected=False,
                adopted=False,
                notes="Top validation grid configuration"
            )
        )

    output_rows.append(
        result_row(
            "validation",
            "Advanced",
            "validation_selected",
            selected_config,
            selected_advanced_validation,
            selected=True,
            adopted=adopt_selected,
            notes=(
                "Selected by validation NDCG@5; "
                f"paired bootstrap CI "
                f"[{validation_difference_ci[0]:.4f}, "
                f"{validation_difference_ci[1]:.4f}]"
            )
        )
    )

    output_rows.append(
        result_row(
            "validation",
            "Contextual",
            "validation_selected",
            selected_config,
            selected_contextual_validation,
            selected=True,
            adopted=adopt_selected,
            notes=(
                "Cuisine-context weight selected on validation; "
                f"paired bootstrap CI "
                f"[{validation_difference_ci[0]:.4f}, "
                f"{validation_difference_ci[1]:.4f}]"
            )
        )
    )

    for model_name in ["Hybrid", "Advanced", "Contextual"]:
        output_rows.append(
            result_row(
                "test",
                model_name,
                "baseline",
                BASELINE_CONFIG,
                test_results[model_name],
                selected=False,
                adopted=not adopt_selected,
                notes="Baseline test configuration"
            )
        )

    output_rows.append(
        result_row(
            "test",
            "Advanced",
            "validation_selected",
            selected_config,
            selected_test_advanced,
            selected=True,
            adopted=adopt_selected,
            notes=(
                "Post-selection test check; "
                "not used for grid search"
            )
        )
    )

    output_rows.append(
        result_row(
            "test",
            "Contextual",
            "validation_selected",
            selected_config,
            selected_test_contextual,
            selected=True,
            adopted=adopt_selected,
            notes=(
                "Post-selection test check; "
                "not used for grid search"
            )
        )
    )

    results_df = pd.DataFrame(output_rows)

    results_df.to_csv(
        OUTPUT_PATH,
        index=False
    )

    grid_rows = []

    for rank, grid_row in enumerate(
        grid_results,
        start=1
    ):
        config = grid_row["config"]
        evaluation = grid_row["evaluation"]
        metrics = evaluation["metrics"]

        grid_rows.append({
            "Grid_Rank": rank,
            "Content_Weight": config["content_weight"],
            "CF_Weight": config["cf_weight"],
            "Hybrid_Weight": config["hybrid_weight"],
            "Popularity_Weight": config["popularity_weight"],
            "Rating_Weight": config["rating_weight"],
            "Recency_Weight": config["recency_weight"],
            "Evaluated_Users": evaluation["evaluated_users"],
            "Precision@5": metrics["precision"],
            "Recall@5": metrics["recall"],
            "HitRate@5": metrics["hit_rate"],
            "NDCG@5": metrics["ndcg"]
        })

    grid_df = pd.DataFrame(grid_rows)

    grid_df.to_csv(
        GRID_OUTPUT_PATH,
        index=False
    )

    # ----------------------------------------------
    # DISPLAY
    # ----------------------------------------------

    print("\n" + "=" * 65)
    print("OPTIMIZATION SUMMARY")
    print("=" * 65)

    print("\nValidation ablations")
    for ablation in ablation_results:
        metrics = ablation["evaluation"]["metrics"]
        print(
            f"{ablation['name']:22s} "
            f"NDCG@5={metrics['ndcg']:.4f} "
            f"HR@5={metrics['hit_rate']:.4f}"
        )

    print("\nSaved optimization results:")
    print(OUTPUT_PATH)
    print("Saved full validation grid:")
    print(GRID_OUTPUT_PATH)

    print("\n" + "=" * 65)
    print("OPTIMIZATION COMPLETED")
    print("=" * 65)


if __name__ == "__main__":
    main()
