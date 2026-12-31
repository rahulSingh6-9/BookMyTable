import pandas as pd
import numpy as np

from pathlib import Path
from sklearn.preprocessing import MinMaxScaler
from sklearn.metrics.pairwise import cosine_similarity


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "datasets" / "processed"

users = pd.read_csv(DATA_DIR / "users.csv")
restaurants = pd.read_csv(DATA_DIR / "restaurants.csv")


# ==================================
# 2. ACTIVE RESTAURANTS
# ==================================

restaurants = restaurants[
    restaurants["is_active"] == True
].copy()

restaurants["restaurant_id"] = (
    restaurants["restaurant_id"].astype(str)
)

restaurants = restaurants.reset_index(drop=True)


# ==================================
# 3. RESTAURANT FEATURES
# ==================================

categorical_features = pd.get_dummies(
    restaurants[["city", "cuisine"]],
    dtype=float
)

scaler = MinMaxScaler()

numeric_features = scaler.fit_transform(
    restaurants[["avg_cost_for_two", "rating"]]
)

numeric_features = pd.DataFrame(
    numeric_features,
    columns=["cost_scaled", "rating_scaled"]
)

restaurant_features = pd.concat(
    [categorical_features, numeric_features],
    axis=1
)

feature_matrix = restaurant_features.to_numpy()

restaurant_ids = restaurants["restaurant_id"].tolist()

feature_index = {
    rid: index
    for index, rid in enumerate(restaurant_ids)
}


# ==================================
# 4. EXPLICIT PREFERENCE PROFILE
# ==================================

def build_preference_profile(user):

    user_city = str(user["city"]).strip().casefold()
    user_cuisine = str(user["preferred_cuisine"]).strip().casefold()

    city_matches = (
        restaurants["city"].astype(str).str.strip().str.casefold()
        == user_city
    )

    cuisine_matches = (
        restaurants["cuisine"].astype(str).str.strip().str.casefold()
        == user_cuisine
    )

    # First try: city + preferred cuisine
    matching = restaurants[
        city_matches & cuisine_matches
    ]

    # Fallback: city only
    if matching.empty:
        matching = restaurants[city_matches]

    # Final fallback: all active restaurants
    if matching.empty:
        matching = restaurants

    indices = [
        feature_index[rid]
        for rid in matching["restaurant_id"]
    ]

    return feature_matrix[indices].mean(axis=0)


# ==================================
# 5. RECOMMENDATION FUNCTION
# ==================================

def recommend_restaurants(
    user_id,
    train_df,
    top_n=5,
    city=None,
    min_budget=None,
    max_budget=None,
    preferred_cuisine=None,
    candidate_ids=None
):

    # ----------------------------------
    # A. Get User Profile
    # ----------------------------------

    user_data = users[
        users["user_id"].astype(str) == str(user_id)
    ]

    if user_data.empty:
        return pd.DataFrame()

    user = user_data.iloc[0].copy()

    # ----------------------------------
    # B. Apply Context Overrides
    # ----------------------------------

    if city is not None:
        user["city"] = city

    if min_budget is not None:
        user["min_budget"] = min_budget

    if max_budget is not None:
        user["max_budget"] = max_budget

    if preferred_cuisine is not None:
        user["preferred_cuisine"] = preferred_cuisine

    # Validate budget
    try:
        min_budget_value = float(user["min_budget"])
        max_budget_value = float(user["max_budget"])
    except (TypeError, ValueError):
        raise ValueError("User budget must contain valid numeric values.")

    if min_budget_value > max_budget_value:
        raise ValueError("min_budget cannot be greater than max_budget.")

    # ----------------------------------
    # C. Interaction History
    # ----------------------------------

    history = train_df[
        (train_df["user_id"].astype(str) == str(user_id)) &
        (train_df["interaction_weight"] > 0)
    ].copy()

    history = history[
        history["restaurant_id"].isin(feature_index)
    ]

    # Build preference profile using
    # the effective user context
    preference_profile = build_preference_profile(user)

    # ----------------------------------
    # D. User Profile
    # ----------------------------------

    if history.empty:

        # Cold-start user
        user_profile = preference_profile

    else:

        history_indices = [
            feature_index[rid]
            for rid in history["restaurant_id"]
        ]

        weights = history[
            "interaction_weight"
        ].to_numpy()

        history_features = feature_matrix[
            history_indices
        ]

        interaction_profile = np.average(
            history_features,
            axis=0,
            weights=weights
        )

        # Combine interaction + explicit preferences
        user_profile = (
            0.80 * interaction_profile
            + 0.20 * preference_profile
        )

    # ----------------------------------
    # E. Similarity
    # ----------------------------------

    similarities = cosine_similarity(
        user_profile.reshape(1, -1),
        feature_matrix
    )[0]

    # ----------------------------------
    # F. Candidate Filtering
    # ----------------------------------

    if candidate_ids is not None:

        # Explicit candidate universe. This is used by offline evaluation
        # and optimization so every model is scored on exactly the same
        # restaurants. Serving-time callers should leave this as None.
        candidate_set = {
            str(restaurant_id)
            for restaurant_id in candidate_ids
        }

        candidates = restaurants[
            restaurants["restaurant_id"].isin(candidate_set)
        ].copy()

    else:

        user_city = str(user["city"]).strip().casefold()

        city_mask = (
            restaurants["city"].astype(str).str.strip().str.casefold()
            == user_city
        )

        candidates = restaurants[city_mask].copy()

        candidates = candidates[
            (candidates["avg_cost_for_two"] >= min_budget_value) &
            (candidates["avg_cost_for_two"] <= max_budget_value)
        ].copy()

    # ----------------------------------
    # G. Exclude Seen Restaurants
    # ----------------------------------

    seen_restaurants = set(
        history["restaurant_id"]
    )

    candidates = candidates[
        ~candidates["restaurant_id"].isin(seen_restaurants)
    ]

    if candidates.empty:
        return pd.DataFrame()

    # ----------------------------------
    # H. Ranking
    # ----------------------------------

    candidates["similarity_score"] = candidates[
        "restaurant_id"
    ].map(
        lambda rid: similarities[feature_index[rid]]
    )

    return candidates.sort_values(
        by="similarity_score",
        ascending=False
    )[
        [
            "restaurant_id",
            "name",
            "city",
            "cuisine",
            "avg_cost_for_two",
            "similarity_score"
        ]
    ].head(top_n).reset_index(drop=True)


# ==================================
# 6. LOCAL TESTING
# ==================================

if __name__ == "__main__":

    train_df = pd.read_csv(
        DATA_DIR / "train_interactions.csv"
    )

    print("Content-Based Recommendation Model")

    for user_id in ["U001", "U002", "U003"]:

        print(f"\nRecommendations for {user_id}\n")

        result = recommend_restaurants(
            user_id=user_id,
            train_df=train_df,
            top_n=5
        )

        if result.empty:
            print("No matching restaurants found.")
        else:
            print(result.to_string(index=False))