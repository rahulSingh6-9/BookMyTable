import pandas as pd
import numpy as np

from pathlib import Path

from hybrid_recommendation import recommend_hybrid


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"


# ==================================
# 2. LOAD DATA
# ==================================

users = pd.read_csv(
    DATA_DIR / "users.csv"
)

ranking_features = pd.read_csv(
    DATA_DIR / "restaurant_ranking_features.csv"
)

users["user_id"] = users["user_id"].astype(str)
ranking_features["restaurant_id"] = (
    ranking_features["restaurant_id"].astype(str)
)

# Keep active restaurants only
ranking_features = ranking_features[
    ranking_features["is_active"] == True
].copy()


# ==================================
# 3. RANKING WEIGHTS
# ==================================

HYBRID_WEIGHT = 0.50
POPULARITY_WEIGHT = 0.20
RATING_WEIGHT = 0.20
RECENCY_WEIGHT = 0.10

CUISINE_CONTEXT_WEIGHT = 0.10
BASE_RANKING_WEIGHT = 0.90


# ==================================
# 4. WEIGHT VALIDATION
# ==================================

def validate_weights(
    hybrid_weight,
    popularity_weight,
    rating_weight,
    recency_weight,
    base_ranking_weight,
    cuisine_context_weight
):

    final_weight_sum = (
        hybrid_weight
        + popularity_weight
        + rating_weight
        + recency_weight
    )

    if not np.isclose(final_weight_sum, 1.0):
        raise ValueError(
            "Advanced ranking weights must sum to 1.0"
        )

    if not np.isclose(
        base_ranking_weight + cuisine_context_weight,
        1.0
    ):
        raise ValueError(
            "Base and cuisine-context weights must sum to 1.0"
        )


# ==================================
# 5. SHARED CANDIDATE SCORING
# ==================================

def score_candidates(
    user_id,
    top_n=None,
    city=None,
    min_budget=None,
    max_budget=None,
    preferred_cuisine=None,
    candidate_ids=None,
    recommender=None,
    ranking_features_df=None,
    content_weight=0.40,
    cf_weight=0.60,
    hybrid_weight=HYBRID_WEIGHT,
    popularity_weight=POPULARITY_WEIGHT,
    rating_weight=RATING_WEIGHT,
    recency_weight=RECENCY_WEIGHT,
    cuisine_context_weight=CUISINE_CONTEXT_WEIGHT,
    base_ranking_weight=BASE_RANKING_WEIGHT
):
    """
    Score every candidate for one user and return the full table.

    This is the single source of truth for Hybrid, Advanced, and
    Contextual evaluation. `recommend_advanced` truncates this table;
    offline evaluation sorts it by each model's score column.
    """

    validate_weights(
        hybrid_weight,
        popularity_weight,
        rating_weight,
        recency_weight,
        base_ranking_weight,
        cuisine_context_weight
    )

    # ----------------------------------
    # A. Load User Profile
    # ----------------------------------

    user_data = users[
        users["user_id"].astype(str) == str(user_id)
    ]

    if user_data.empty:
        return pd.DataFrame()

    user = user_data.iloc[0]

    # Use profile cuisine unless overridden
    cuisine_context = (
        preferred_cuisine
        if preferred_cuisine is not None
        else user["preferred_cuisine"]
    )

    # ----------------------------------
    # B. Ranking Features
    # ----------------------------------

    features = (
        ranking_features
        if ranking_features_df is None
        else ranking_features_df
    ).copy()

    features["restaurant_id"] = (
        features["restaurant_id"].astype(str)
    )

    features = features[
        features["is_active"] == True
    ].copy()

    if features["restaurant_id"].duplicated().any():
        raise ValueError(
            "Ranking features contain duplicate restaurant IDs"
        )

    required_feature_columns = {
        "restaurant_id",
        "rating",
        "popularity_score",
        "recency_score",
        "is_active"
    }

    missing_feature_columns = (
        required_feature_columns - set(features.columns)
    )

    if missing_feature_columns:
        raise ValueError(
            "Missing ranking feature columns: "
            f"{sorted(missing_feature_columns)}"
        )

    candidate_list = (
        [str(restaurant_id) for restaurant_id in candidate_ids]
        if candidate_ids is not None
        else None
    )

    # ----------------------------------
    # C. Get Hybrid Recommendations
    # ----------------------------------

    hybrid_candidate_limit = (
        len(candidate_list)
        if candidate_list is not None
        else len(features)
    )

    hybrid_results = recommend_hybrid(
        user_id=user_id,
        top_n=hybrid_candidate_limit,
        content_weight=content_weight,
        cf_weight=cf_weight,
        city=city,
        min_budget=min_budget,
        max_budget=max_budget,
        preferred_cuisine=preferred_cuisine,
        candidate_ids=candidate_list,
        recommender=recommender
    )

    if hybrid_results.empty:
        return pd.DataFrame()

    # ----------------------------------
    # D. Merge Ranking Features
    # ----------------------------------

    feature_columns = features[
        [
            "restaurant_id",
            "rating",
            "popularity_score",
            "recency_score"
        ]
    ]

    results = hybrid_results.merge(
        feature_columns,
        on="restaurant_id",
        how="left",
        validate="one_to_one"
    )

    missing_rating = results["rating"].isna()

    if missing_rating.any():
        missing_ids = results.loc[
            missing_rating,
            "restaurant_id"
        ].tolist()

        raise ValueError(
            "Missing ranking features for restaurant IDs: "
            f"{missing_ids}"
        )

    # ----------------------------------
    # E. Normalize Existing Features
    # ----------------------------------

    results["rating_score"] = (
        results["rating"].clip(0, 5) / 5
    )

    results["popularity_score"] = (
        results["popularity_score"].fillna(0)
    )

    results["recency_score"] = (
        results["recency_score"].fillna(0)
    )

    results["hybrid_score"] = (
        results["hybrid_score"].fillna(0)
    )

    # ----------------------------------
    # F. Calculate Advanced Ranking Score
    # ----------------------------------

    results["final_score"] = (
        hybrid_weight * results["hybrid_score"]
        +
        popularity_weight * results["popularity_score"]
        +
        rating_weight * results["rating_score"]
        +
        recency_weight * results["recency_score"]
    )

    # ----------------------------------
    # G. Calculate Cuisine Context Score
    # ----------------------------------

    if (
        pd.notna(cuisine_context)
        and str(cuisine_context).strip()
    ):

        cuisine_context = (
            str(cuisine_context).strip().casefold()
        )

        results["cuisine_match_score"] = (
            results["cuisine"]
            .astype(str)
            .str.strip()
            .str.casefold()
            .eq(cuisine_context)
            .astype(float)
        )

        results["contextual_score"] = (
            base_ranking_weight * results["final_score"]
            +
            cuisine_context_weight * results["cuisine_match_score"]
        )

    else:

        results["cuisine_match_score"] = 0.0

        results["contextual_score"] = (
            results["final_score"]
        )

    # ----------------------------------
    # H. Final Ranking
    # ----------------------------------

    results = results.sort_values(
        by=["contextual_score", "restaurant_id"],
        ascending=[False, True]
    )

    if top_n is not None:
        results = results.head(top_n)

    return results.reset_index(drop=True)


# ==================================
# 6. ADVANCED RANKING FUNCTION
# ==================================

def recommend_advanced(
    user_id,
    top_n=5,
    city=None,
    min_budget=None,
    max_budget=None,
    preferred_cuisine=None,
    candidate_ids=None,
    recommender=None,
    ranking_features_df=None,
    content_weight=0.40,
    cf_weight=0.60,
    hybrid_weight=HYBRID_WEIGHT,
    popularity_weight=POPULARITY_WEIGHT,
    rating_weight=RATING_WEIGHT,
    recency_weight=RECENCY_WEIGHT,
    cuisine_context_weight=CUISINE_CONTEXT_WEIGHT,
    base_ranking_weight=BASE_RANKING_WEIGHT
):

    results = score_candidates(
        user_id=user_id,
        top_n=top_n,
        city=city,
        min_budget=min_budget,
        max_budget=max_budget,
        preferred_cuisine=preferred_cuisine,
        candidate_ids=candidate_ids,
        recommender=recommender,
        ranking_features_df=ranking_features_df,
        content_weight=content_weight,
        cf_weight=cf_weight,
        hybrid_weight=hybrid_weight,
        popularity_weight=popularity_weight,
        rating_weight=rating_weight,
        recency_weight=recency_weight,
        cuisine_context_weight=cuisine_context_weight,
        base_ranking_weight=base_ranking_weight
    )

    if results.empty:
        return results

    return results[
        [
            "restaurant_id",
            "name",
            "city",
            "cuisine",
            "rating",
            "hybrid_score",
            "popularity_score",
            "rating_score",
            "recency_score",
            "final_score",
            "cuisine_match_score",
            "contextual_score"
        ]
    ].reset_index(drop=True)


# ==================================
# 7. TESTING
# ==================================

if __name__ == "__main__":

    print("Contextual Recommendation Model")
    print("--------------------------------")

    # ----------------------------------
    # TEST 1: DEFAULT USER PROFILE
    # ----------------------------------

    print("\nDefault Context - U001\n")

    result = recommend_advanced(
        user_id="U001",
        top_n=5
    )

    if result.empty:
        print("No recommendations available.")
    else:
        print(result.to_string(index=False))

    # ----------------------------------
    # TEST 2: CUSTOM USER CONTEXT
    # ----------------------------------

    print("\nCustom Context - U001\n")

    result = recommend_advanced(
        user_id="U001",
        city="Jaipur",
        min_budget=300,
        max_budget=1000,
        preferred_cuisine="Indian",
        top_n=5
    )

    if result.empty:
        print("No matching restaurants found.")
    else:
        print(result.to_string(index=False))
