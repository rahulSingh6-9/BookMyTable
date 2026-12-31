
import pandas as pd
import numpy as np

from pathlib import Path


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"


# ==================================
# 2. FEATURE COLUMNS
# ==================================

NUMERIC_FEATURE_COLUMNS = [
    "interaction_count",
    "unique_users",
    "total_interaction_weight",
    "average_interaction_weight",
    "average_party_size",
    "days_since_last_interaction",
    "recency_score"
]


# ==================================
# 3. BUILD RANKING FEATURES
# ==================================

def build_ranking_features(restaurants_df, train_df):
    """
    Build restaurant-level ranking features using training data only.

    The function is intentionally side-effect free so evaluation and
    optimization code can rebuild features for a custom training split
    without reading a stale precomputed CSV.
    """

    restaurants = restaurants_df.copy()
    train = train_df.copy()

    train["timestamp"] = pd.to_datetime(
        train["timestamp"],
        errors="coerce"
    )

    train["interaction_weight"] = pd.to_numeric(
        train["interaction_weight"],
        errors="coerce"
    ).fillna(0)

    # Party size is optional
    if "party_size" in train.columns:
        train["party_size"] = pd.to_numeric(
            train["party_size"],
            errors="coerce"
        )
    else:
        train["party_size"] = np.nan

    # Only positive interactions
    positive_df = train[
        train["interaction_weight"] > 0
    ].copy()

    popularity_features = positive_df.groupby(
        "restaurant_id"
    ).agg(
        interaction_count=(
            "user_id",
            "count"
        ),

        unique_users=(
            "user_id",
            "nunique"
        ),

        total_interaction_weight=(
            "interaction_weight",
            "sum"
        ),

        average_interaction_weight=(
            "interaction_weight",
            "mean"
        ),

        average_party_size=(
            "party_size",
            "mean"
        ),

        last_interaction=(
            "timestamp",
            "max"
        )

    ).reset_index()

    if popularity_features.empty:
        popularity_features = pd.DataFrame(
            columns=[
                "restaurant_id",
                "interaction_count",
                "unique_users",
                "total_interaction_weight",
                "average_interaction_weight",
                "average_party_size",
                "last_interaction"
            ]
        )

    # Reference time from training data only
    reference_time = positive_df["timestamp"].max()

    if pd.isna(reference_time):
        popularity_features["days_since_last_interaction"] = 0.0
        popularity_features["recency_score"] = 0.0
    else:
        popularity_features["days_since_last_interaction"] = (
            reference_time -
            popularity_features["last_interaction"]
        ).dt.total_seconds() / 86400

        # Exponential time decay
        # Half-life = 30 days
        popularity_features["recency_score"] = np.exp(
            -np.log(2) *
            popularity_features["days_since_last_interaction"] / 30
        )

    # Merge restaurant information
    ranking_features = restaurants.merge(
        popularity_features,
        on="restaurant_id",
        how="left"
    )

    # Restaurants with no positive training interactions
    ranking_features[NUMERIC_FEATURE_COLUMNS] = (
        ranking_features[NUMERIC_FEATURE_COLUMNS].fillna(0)
    )

    # Popularity normalization
    ranking_features["popularity_score"] = (
        ranking_features["unique_users"] /
        max(ranking_features["unique_users"].max(), 1)
    )

    return ranking_features


# ==================================
# 4. SCRIPT ENTRY POINT
# ==================================

if __name__ == "__main__":

    restaurants = pd.read_csv(
        DATA_DIR / "restaurants.csv"
    )

    train_df = pd.read_csv(
        DATA_DIR / "train_interactions.csv"
    )

    print("Restaurants:", len(restaurants))
    print("Training Interactions:", len(train_df))

    ranking_features = build_ranking_features(
        restaurants,
        train_df
    )

    output_path = (
        DATA_DIR / "restaurant_ranking_features.csv"
    )

    ranking_features.to_csv(
        output_path,
        index=False
    )

    print("\nRanking Features Generated Successfully")

    print("\nFeature Dataset Shape:")
    print(ranking_features.shape)

    print("\nGenerated Columns:")
    print(ranking_features.columns.tolist())

    print("\nTop 5 Popular Restaurants:")

    top_restaurants = ranking_features.sort_values(
        by="popularity_score",
        ascending=False
    )

    print(
        top_restaurants[
            [
                "restaurant_id",
                "name",
                "rating",
                "unique_users",
                "interaction_count",
                "popularity_score",
                "recency_score"
            ]
        ].head(5).to_string(index=False)
    )

    print("\nFile saved successfully:")
    print(output_path)
