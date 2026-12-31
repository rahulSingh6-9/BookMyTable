import pandas as pd
import numpy as np

from pathlib import Path
from sklearn.metrics.pairwise import cosine_similarity

# Reuse existing Content-Based recommendation function
from content_based import recommend_restaurants


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "datasets" / "processed"


# ==================================
# 2. LOAD DATA
# ==================================

users = pd.read_csv(DATA_DIR / "users.csv")

restaurants = pd.read_csv(
    DATA_DIR / "restaurants.csv"
)

train_df = pd.read_csv(
    DATA_DIR / "train_interactions.csv"
)

# Keep IDs consistent across every model and evaluation module
users["user_id"] = users["user_id"].astype(str)
restaurants["restaurant_id"] = (
    restaurants["restaurant_id"].astype(str)
)
train_df["user_id"] = train_df["user_id"].astype(str)
train_df["restaurant_id"] = (
    train_df["restaurant_id"].astype(str)
)

# Keep only active restaurants
active_restaurants = restaurants[
    restaurants["is_active"] == True
].copy()

user_ids = users["user_id"].astype(str).tolist()

restaurant_ids = (
    active_restaurants["restaurant_id"]
    .astype(str)
    .tolist()
)


# ==================================
# 3. BUILD TRAINING MATRIX
# ==================================

def build_training_matrix(train_data=None):

    data = train_df if train_data is None else train_data

    positive_interactions = data[
        data["interaction_weight"] > 0
    ].copy()

    if positive_interactions.empty:
        return pd.DataFrame(
            0.0,
            index=user_ids,
            columns=restaurant_ids
        )

    matrix = positive_interactions.pivot_table(
        index="user_id",
        columns="restaurant_id",
        values="interaction_weight",
        aggfunc="sum",
        fill_value=0
    )

    # Keep all users and active restaurants
    matrix = matrix.reindex(
        index=user_ids,
        columns=restaurant_ids,
        fill_value=0
    )

    return matrix


# ==================================
# 4. SCORE NORMALIZATION
# ==================================

def normalize_scores(scores):

    scores = scores.astype(float)

    min_score = scores.min()
    max_score = scores.max()

    if np.isclose(max_score, min_score):
        return pd.Series(
            0.0,
            index=scores.index
        )

    return (
        (scores - min_score) /
        (max_score - min_score)
    )


# ==================================
# 5. ITEM-BASED CF SCORES
# ==================================

def get_item_cf_scores(
    user_id,
    candidate_ids,
    matrix=None,
    similarity_df=None
):

    if matrix is None:
        matrix = train_matrix

    if similarity_df is None:
        similarity_df = item_similarity_df

    if user_id not in matrix.index:
        return pd.Series(0.0, index=candidate_ids)

    user_vector = matrix.loc[user_id]

    # No interaction history: cold-start user
    if user_vector.sum() == 0:
        return pd.Series(0.0, index=candidate_ids)

    # Calculate scores using training interactions
    scores = similarity_df.dot(user_vector)

    scores = scores / user_vector.sum()

    return scores.reindex(
        candidate_ids,
        fill_value=0
    )


# ==================================
# 6. HYBRID RECOMMENDER
# ==================================

class HybridRecommender:
    """
    Hybrid content-based + item-CF recommender.

    The class accepts a custom training dataframe so evaluation and
    optimization code can fit on a training-only split without mutating
    the module-level defaults used by the application.
    """

    def __init__(self, train_data=None):

        self.train_df = (
            train_df.copy()
            if train_data is None
            else train_data.copy()
        )

        self.train_df["user_id"] = (
            self.train_df["user_id"].astype(str)
        )
        self.train_df["restaurant_id"] = (
            self.train_df["restaurant_id"].astype(str)
        )

        self.train_matrix = build_training_matrix(
            self.train_df
        )

        item_similarity = cosine_similarity(
            self.train_matrix.T
        )

        self.item_similarity_df = pd.DataFrame(
            item_similarity,
            index=self.train_matrix.columns,
            columns=self.train_matrix.columns
        )

    def recommend(
        self,
        user_id,
        top_n=5,
        content_weight=0.40,
        cf_weight=0.60,
        city=None,
        min_budget=None,
        max_budget=None,
        preferred_cuisine=None,
        candidate_ids=None
    ):

        if not np.isclose(
            content_weight + cf_weight,
            1.0
        ):
            raise ValueError(
                "Content and CF weights must sum to 1.0"
            )

        candidate_list = (
            [str(restaurant_id) for restaurant_id in candidate_ids]
            if candidate_ids is not None
            else None
        )

        # ----------------------------------
        # A. Content-Based Recommendations
        # ----------------------------------

        content_candidate_limit = (
            len(candidate_list)
            if candidate_list is not None
            else len(active_restaurants)
        )

        content_results = recommend_restaurants(
            user_id=user_id,
            train_df=self.train_df,
            top_n=content_candidate_limit,
            city=city,
            min_budget=min_budget,
            max_budget=max_budget,
            preferred_cuisine=preferred_cuisine,
            candidate_ids=candidate_list
        )

        if content_results.empty:
            return pd.DataFrame()

        content_results = content_results.copy()

        candidate_ids_for_scores = (
            content_results["restaurant_id"]
            .astype(str)
            .tolist()
        )

        # ----------------------------------
        # B. Item-Based CF Scores
        # ----------------------------------

        cf_scores = get_item_cf_scores(
            user_id,
            candidate_ids_for_scores,
            self.train_matrix,
            self.item_similarity_df
        )

        content_results = content_results.set_index(
            "restaurant_id"
        )

        # Align scores by restaurant ID
        cf_scores = cf_scores.reindex(
            content_results.index,
            fill_value=0
        )

        # ----------------------------------
        # C. Normalize Both Scores
        # ----------------------------------

        content_results["content_normalized"] = (
            normalize_scores(
                content_results["similarity_score"]
            )
        )

        content_results["cf_score"] = cf_scores

        content_results["cf_normalized"] = (
            normalize_scores(
                content_results["cf_score"]
            )
        )

        # ----------------------------------
        # D. Calculate Hybrid Score
        # ----------------------------------

        content_results["hybrid_score"] = (
            content_weight *
            content_results["content_normalized"]
            +
            cf_weight *
            content_results["cf_normalized"]
        )

        # ----------------------------------
        # E. Final Ranking
        # ----------------------------------

        result = content_results.reset_index()

        result = result.sort_values(
            by=["hybrid_score", "restaurant_id"],
            ascending=[False, True]
        ).head(top_n)

        return result[
            [
                "restaurant_id",
                "name",
                "city",
                "cuisine",
                "avg_cost_for_two",
                "similarity_score",
                "cf_score",
                "content_normalized",
                "cf_normalized",
                "hybrid_score"
            ]
        ].reset_index(drop=True)


# ==================================
# 7. DEFAULT MODEL + COMPATIBILITY
# ==================================

_default_recommender = HybridRecommender(train_df)

train_matrix = _default_recommender.train_matrix
item_similarity_df = _default_recommender.item_similarity_df


def recommend_hybrid(
    user_id,
    top_n=5,
    content_weight=0.40,
    cf_weight=0.60,
    city=None,
    min_budget=None,
    max_budget=None,
    preferred_cuisine=None,
    candidate_ids=None,
    train_data=None,
    recommender=None
):
    """
    Backward-compatible wrapper around HybridRecommender.

    Existing callers keep the original signature and behavior. Evaluation
    code can pass a pre-fitted `recommender` or a custom `train_data`.
    """

    if recommender is None:
        recommender = (
            HybridRecommender(train_data)
            if train_data is not None
            else _default_recommender
        )

    return recommender.recommend(
        user_id=user_id,
        top_n=top_n,
        content_weight=content_weight,
        cf_weight=cf_weight,
        city=city,
        min_budget=min_budget,
        max_budget=max_budget,
        preferred_cuisine=preferred_cuisine,
        candidate_ids=candidate_ids
    )


# ==================================
# 8. LOCAL TESTING
# ==================================

if __name__ == "__main__":

    print("Training Matrix Shape:")
    print(train_matrix.shape)

    print("\nHybrid Recommendations")

    for user_id in ["U001", "U002", "U003"]:

        print(f"\nRecommendations for {user_id}\n")

        result = recommend_hybrid(
            user_id=user_id,
            top_n=5
        )

        if result.empty:
            print("No matching restaurants found.")
        else:
            print(result.to_string(index=False))
