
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

from hybrid_recommendation import (  # noqa: E402
    HybridRecommender,
    recommend_hybrid
)
from advanced_ranking import (  # noqa: E402
    recommend_advanced,
    score_candidates
)
from build_ranking_features import (  # noqa: E402
    build_ranking_features
)
from ranking_utils import (  # noqa: E402
    aggregate_metrics,
    bootstrap_ci,
    build_candidate_universe,
    build_ground_truth,
    build_strict_context_universe,
    calculate_metrics,
    get_positive_seen_ids,
    load_data,
    metric_self_test,
    recommendation_coverage,
    top_k_recommendations,
    validate_recommendation_list,
    verify_no_train_test_overlap,
    verify_ranking_features,
    verify_temporal_order
)


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

K = 5
RELEVANCE_THRESHOLD = 4

TRAIN_PATH = DATA_DIR / "train_interactions.csv"
TEST_PATH = DATA_DIR / "test_interactions.csv"
RESTAURANTS_PATH = DATA_DIR / "restaurants.csv"
FEATURES_PATH = DATA_DIR / "restaurant_ranking_features.csv"

OUTPUT_PATH = DATA_DIR / "ranking_model_evaluation.csv"


# --------------------------------------------------
# EVALUATION
# --------------------------------------------------

def main():

    metric_self_test()

    users, restaurants, train_df, test_df = load_data(
        DATA_DIR
    )

    active_restaurants = restaurants[
        restaurants["is_active"] == True
    ].copy()

    active_restaurant_ids = set(
        active_restaurants["restaurant_id"].astype(str)
    )

    print("\n" + "=" * 65)
    print("RANKING MODEL EVALUATION")
    print("=" * 65)

    print("Training interactions:", len(train_df))
    print("Test interactions:", len(test_df))
    print("Active restaurants:", len(active_restaurant_ids))

    # ----------------------------------------------
    # GROUND TRUTH
    # ----------------------------------------------

    ground_truth, diagnostics = build_ground_truth(
        test_df,
        restaurants,
        relevance_threshold=RELEVANCE_THRESHOLD
    )

    print("\nGround Truth Summary")
    print(
        "Unique test user-restaurant pairs:",
        diagnostics["unique_test_pairs"]
    )
    print(
        f"Strong test pairs (>={RELEVANCE_THRESHOLD}):",
        diagnostics["strong_pairs"]
    )
    print(
        "Strong test users:",
        diagnostics["strong_users"]
    )
    print(
        "Inactive strong pairs excluded:",
        diagnostics["inactive_strong_pairs"]
    )
    print(
        "Inactive strong users excluded:",
        diagnostics["inactive_strong_users"]
    )
    print(
        "Active strong pairs used:",
        diagnostics["active_strong_pairs"]
    )
    print(
        "Eligible users with active strong labels:",
        len(ground_truth)
    )

    if not ground_truth:
        raise ValueError(
            "No active strong test interactions found."
        )

    # ----------------------------------------------
    # LEAKAGE CHECKS
    # ----------------------------------------------

    overlap_count = verify_no_train_test_overlap(
        train_df,
        test_df
    )

    temporal_violations = verify_temporal_order(
        train_df,
        test_df
    )

    recomputed_features = build_ranking_features(
        restaurants,
        train_df
    )

    verify_ranking_features(
        recomputed_features,
        FEATURES_PATH
    )

    print("\nLeakage Checks")
    print(
        "Train/test user-restaurant overlap:",
        overlap_count
    )
    print(
        "Users with test older than train:",
        temporal_violations
    )
    print(
        "Saved ranking features match training data: True"
    )

    # ----------------------------------------------
    # SHARED MODEL
    # ----------------------------------------------

    recommender = HybridRecommender(train_df)

    model_names = [
        "Hybrid",
        "Advanced",
        "Contextual"
    ]

    model_metrics = {
        model_name: []
        for model_name in model_names
    }

    model_recommendations = {
        model_name: []
        for model_name in model_names
    }

    model_candidate_sets = {
        model_name: []
        for model_name in model_names
    }

    evaluated_users = []

    candidate_pool_sizes = []
    strict_pool_sizes = []

    users_with_enough_candidates = 0
    users_with_relevant_candidate = 0
    strict_users_with_relevant_candidate = 0
    excluded_no_candidates = 0

    # ----------------------------------------------
    # USER LOOP
    # ----------------------------------------------

    for user_id in sorted(ground_truth):

        relevant_items = ground_truth[user_id]

        candidate_universe = build_candidate_universe(
            user_id,
            active_restaurant_ids,
            train_df
        )

        candidate_pool_sizes.append(
            len(candidate_universe)
        )

        if len(candidate_universe) >= K:
            users_with_enough_candidates += 1

        if relevant_items.intersection(
            candidate_universe
        ):
            users_with_relevant_candidate += 1

        # Strict serving-context diagnostic
        user_row = users[
            users["user_id"] == user_id
        ].iloc[0]

        strict_universe = build_strict_context_universe(
            user_id,
            user_row,
            active_restaurants,
            train_df
        )

        strict_pool_sizes.append(len(strict_universe))

        if relevant_items.intersection(strict_universe):
            strict_users_with_relevant_candidate += 1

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
            base_ranking_weight=0.90
        )

        if scored.empty:
            raise ValueError(
                f"No scored candidates for user {user_id}"
            )

        scored_ids = set(
            scored["restaurant_id"].astype(str)
        )

        if scored_ids != set(candidate_universe):
            missing = (
                set(candidate_universe) - scored_ids
            )
            extra = scored_ids - set(candidate_universe)

            raise ValueError(
                f"Candidate universe mismatch for {user_id}. "
                f"Missing={sorted(missing)}, "
                f"Extra={sorted(extra)}"
            )

        for score_column in [
            "content_normalized",
            "cf_normalized",
            "hybrid_score",
            "final_score",
            "contextual_score"
        ]:
            values = pd.to_numeric(
                scored[score_column],
                errors="coerce"
            ).to_numpy()

            if not np.isfinite(values).all():
                raise ValueError(
                    f"{score_column} contains NaN or infinity "
                    f"for user {user_id}"
                )

        # Verify the public model functions agree with the shared table
        direct_hybrid = recommend_hybrid(
            user_id=user_id,
            top_n=K,
            candidate_ids=candidate_universe,
            recommender=recommender
        )

        table_hybrid = top_k_recommendations(
            scored,
            "hybrid_score",
            K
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
            ranking_features_df=recomputed_features
        )

        table_contextual = top_k_recommendations(
            scored,
            "contextual_score",
            K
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

        # ------------------------------------------
        # MODEL RANKINGS
        # ------------------------------------------

        recommendations = {
            "Hybrid": table_hybrid,
            "Advanced": top_k_recommendations(
                scored,
                "final_score",
                K
            ),
            "Contextual": table_contextual
        }

        seen_ids = get_positive_seen_ids(
            train_df,
            user_id
        )

        for model_name in model_names:

            model_recommendations[model_name].append(
                recommendations[model_name]
            )

            model_candidate_sets[model_name].append(
                set(candidate_universe)
            )

            validate_recommendation_list(
                recommendations[model_name],
                active_restaurant_ids,
                seen_ids,
                K
            )

            model_metrics[model_name].append(
                calculate_metrics(
                    recommendations[model_name],
                    relevant_items,
                    K
                )
            )

        evaluated_users.append(user_id)

    # ----------------------------------------------
    # AGGREGATE RESULTS
    # ----------------------------------------------

    if not evaluated_users:
        raise ValueError(
            "No users could be evaluated."
        )

    eligible_users = len(ground_truth)

    candidate_coverage = (
        users_with_enough_candidates / eligible_users
    )

    relevant_item_coverage = (
        users_with_relevant_candidate / eligible_users
    )

    strict_relevant_item_coverage = (
        strict_users_with_relevant_candidate /
        eligible_users
    )

    # Every model is scored on the same per-user candidate universe. Compute
    # the average pairwise Jaccard overlap as an explicit consistency check.
    jaccard_scores = []

    for index, model_a in enumerate(model_names):
        for model_b in model_names[index + 1:]:
            for set_a, set_b in zip(
                model_candidate_sets[model_a],
                model_candidate_sets[model_b]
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

    final_results = []

    for model_name in model_names:

        metrics = aggregate_metrics(
            model_metrics[model_name]
        )

        ndcg_values = [
            row["ndcg"]
            for row in model_metrics[model_name]
        ]

        ndcg_ci_low, ndcg_ci_high = bootstrap_ci(
            ndcg_values,
            n_boot=2000,
            seed=42
        )

        unique_recommendations = set()

        for recommendations in model_recommendations[
            model_name
        ]:
            unique_recommendations.update(recommendations)

        final_results.append({
            "Model": model_name,
            "Evaluated_Users": len(evaluated_users),
            "Eligible_Users": eligible_users,
            "PRECISION@5": metrics["precision"],
            "RECALL@5": metrics["recall"],
            "HIT_RATE@5": metrics["hit_rate"],
            "NDCG@5": metrics["ndcg"],
            "NDCG@5_CI_Low": ndcg_ci_low,
            "NDCG@5_CI_High": ndcg_ci_high,
            "Candidate_Coverage": candidate_coverage,
            "Relevant_Item_Coverage": relevant_item_coverage,
            "Recommendation_Coverage": recommendation_coverage(
                model_recommendations[model_name],
                active_restaurant_ids
            ),
            "Unique_Recommended_Items": len(
                unique_recommendations
            ),
            "Mean_Candidate_Pool": float(
                np.mean(candidate_pool_sizes)
            ),
            "Candidate_Universe_Jaccard": candidate_universe_jaccard,
            "Relevance_Threshold": RELEVANCE_THRESHOLD
        })

    results_df = pd.DataFrame(final_results)

    results_df.to_csv(
        OUTPUT_PATH,
        index=False
    )

    # ----------------------------------------------
    # DISPLAY RESULTS
    # ----------------------------------------------

    print("\n" + "=" * 65)
    print("EVALUATION RESULTS")
    print("=" * 65)

    display_columns = [
        "Model",
        "Evaluated_Users",
        "PRECISION@5",
        "RECALL@5",
        "HIT_RATE@5",
        "NDCG@5"
    ]

    print(
        results_df[display_columns].to_string(
            index=False,
            float_format=lambda value: f"{value:.4f}"
        )
    )

    print("\nCoverage Summary")
    print(
        "Eligible users:",
        eligible_users
    )
    print(
        "Evaluated users:",
        len(evaluated_users)
    )
    print(
        "Users excluded for fewer than K candidates:",
        excluded_no_candidates
    )
    print(
        "Candidate coverage:",
        f"{candidate_coverage:.4f}"
    )
    print(
        "Relevant-item coverage:",
        f"{relevant_item_coverage:.4f}"
    )
    print(
        "Mean candidate pool:",
        f"{np.mean(candidate_pool_sizes):.2f}"
    )
    print(
        "Candidate universe Jaccard across models:",
        f"{candidate_universe_jaccard:.4f}"
    )

    print("\nStrict City + Budget Diagnostic (not primary)")
    print(
        "Relevant-item coverage in strict universe:",
        f"{strict_users_with_relevant_candidate}/"
        f"{eligible_users}"
    )
    print(
        "Strict candidate pool min/median/max:",
        f"{min(strict_pool_sizes)}/"
        f"{np.median(strict_pool_sizes):.1f}/"
        f"{max(strict_pool_sizes)}"
    )
    print(
        "Users with fewer than K strict candidates:",
        sum(
            size < K for size in strict_pool_sizes
        )
    )

    print("\nEvaluation saved successfully:")
    print(OUTPUT_PATH)

    print("\n" + "=" * 65)
    print("EVALUATION COMPLETED")
    print("=" * 65)


if __name__ == "__main__":
    main()
