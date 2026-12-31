import math

import numpy as np
import pandas as pd


# ==================================
# 1. DATA LOADING + VALIDATION
# ==================================

REQUIRED_COLUMNS = {
    "users.csv": {
        "user_id",
        "city",
        "preferred_cuisine",
        "min_budget",
        "max_budget"
    },
    "restaurants.csv": {
        "restaurant_id",
        "name",
        "city",
        "cuisine",
        "avg_cost_for_two",
        "rating",
        "is_active"
    },
    "train_interactions.csv": {
        "user_id",
        "restaurant_id",
        "timestamp",
        "interaction_weight"
    },
    "test_interactions.csv": {
        "user_id",
        "restaurant_id",
        "timestamp",
        "interaction_weight"
    }
}


def _to_bool(series):

    if series.dtype == bool:
        return series

    return (
        series.astype(str)
        .str.strip()
        .str.casefold()
        .isin(["true", "1", "yes"])
    )


def _validate_columns(df, file_name):

    required = REQUIRED_COLUMNS[file_name]
    missing = required - set(df.columns)

    if missing:
        raise ValueError(
            f"{file_name} is missing required columns: "
            f"{sorted(missing)}"
        )


def load_data(data_dir):
    """
    Load processed data with consistent ID, timestamp, and boolean types.
    """

    users = pd.read_csv(data_dir / "users.csv")
    restaurants = pd.read_csv(data_dir / "restaurants.csv")
    train = pd.read_csv(data_dir / "train_interactions.csv")
    test = pd.read_csv(data_dir / "test_interactions.csv")

    for file_name, df in [
        ("users.csv", users),
        ("restaurants.csv", restaurants),
        ("train_interactions.csv", train),
        ("test_interactions.csv", test)
    ]:
        _validate_columns(df, file_name)

    # IDs are strings everywhere
    users["user_id"] = users["user_id"].astype(str)
    restaurants["restaurant_id"] = (
        restaurants["restaurant_id"].astype(str)
    )

    for df in [train, test]:
        df["user_id"] = df["user_id"].astype(str)
        df["restaurant_id"] = (
            df["restaurant_id"].astype(str)
        )
        df["timestamp"] = pd.to_datetime(
            df["timestamp"],
            errors="coerce"
        )
        df["interaction_weight"] = pd.to_numeric(
            df["interaction_weight"],
            errors="coerce"
        ).fillna(0)

    restaurants["is_active"] = _to_bool(
        restaurants["is_active"]
    )

    for column in [
        "avg_cost_for_two",
        "rating"
    ]:
        restaurants[column] = pd.to_numeric(
            restaurants[column],
            errors="coerce"
        )

    for column in [
        "min_budget",
        "max_budget"
    ]:
        users[column] = pd.to_numeric(
            users[column],
            errors="coerce"
        )

    # Referential integrity
    user_ids = set(users["user_id"])
    restaurant_ids = set(restaurants["restaurant_id"])

    unknown_test_users = (
        set(test["user_id"]) - user_ids
    )
    unknown_test_restaurants = (
        set(test["restaurant_id"]) - restaurant_ids
    )
    unknown_train_users = (
        set(train["user_id"]) - user_ids
    )
    unknown_train_restaurants = (
        set(train["restaurant_id"]) - restaurant_ids
    )

    if unknown_test_users:
        raise ValueError(
            "Test users missing from users.csv: "
            f"{sorted(unknown_test_users)}"
        )

    if unknown_test_restaurants:
        raise ValueError(
            "Test restaurants missing from restaurants.csv: "
            f"{sorted(unknown_test_restaurants)}"
        )

    if unknown_train_users:
        raise ValueError(
            "Train users missing from users.csv: "
            f"{sorted(unknown_train_users)}"
        )

    if unknown_train_restaurants:
        raise ValueError(
            "Train restaurants missing from restaurants.csv: "
            f"{sorted(unknown_train_restaurants)}"
        )

    return users, restaurants, train, test


# ==================================
# 2. GROUND TRUTH
# ==================================

def build_ground_truth(
    test_df,
    restaurants_df,
    relevance_threshold=4,
    active_only=True
):
    """
    Build binary relevance labels from test interactions.

    Duplicate user-restaurant rows are collapsed by keeping the maximum
    interaction weight. This prevents repeated rows from inflating recall.
    """

    test = test_df.copy()

    test["user_id"] = test["user_id"].astype(str)
    test["restaurant_id"] = (
        test["restaurant_id"].astype(str)
    )

    test = (
        test.sort_values(
            "interaction_weight",
            ascending=False,
            kind="mergesort"
        )
        .drop_duplicates(
            subset=["user_id", "restaurant_id"],
            keep="first"
        )
    )

    strong = test[
        test["interaction_weight"] >= relevance_threshold
    ].copy()

    active_ids = set(
        restaurants_df.loc[
            restaurants_df["is_active"] == True,
            "restaurant_id"
        ].astype(str)
    )

    if active_only:
        active_strong = strong[
            strong["restaurant_id"].isin(active_ids)
        ].copy()

        inactive_strong = strong[
            ~strong["restaurant_id"].isin(active_ids)
        ].copy()
    else:
        active_strong = strong.copy()
        inactive_strong = strong.iloc[0:0].copy()

    ground_truth = (
        active_strong
        .groupby("user_id")["restaurant_id"]
        .agg(lambda values: set(values.astype(str)))
        .to_dict()
    )

    diagnostics = {
        "test_rows": len(test_df),
        "unique_test_pairs": len(test),
        "test_users": test["user_id"].nunique(),
        "strong_pairs": len(strong),
        "strong_users": strong["user_id"].nunique(),
        "active_strong_pairs": len(active_strong),
        "active_strong_users": active_strong["user_id"].nunique(),
        "inactive_strong_pairs": len(inactive_strong),
        "inactive_strong_users": inactive_strong["user_id"].nunique(),
        "relevance_threshold": relevance_threshold
    }

    return ground_truth, diagnostics


# ==================================
# 3. CANDIDATE UNIVERSES
# ==================================

def get_positive_seen_ids(train_df, user_id):

    seen = train_df[
        (train_df["user_id"].astype(str) == str(user_id)) &
        (train_df["interaction_weight"] > 0)
    ]["restaurant_id"]

    return set(seen.astype(str))


def build_candidate_universe(
    user_id,
    active_ids,
    train_df
):
    """
    Shared evaluation universe: every active restaurant the user has not
    positively interacted with in training.
    """

    seen_ids = get_positive_seen_ids(train_df, user_id)

    return sorted(
        set(active_ids) - seen_ids
    )


def build_strict_context_universe(
    user_id,
    user_row,
    active_restaurants,
    train_df
):
    """
    Serving-time city + budget candidate universe, used only as a
    diagnostic to explain why the old evaluation could not retrieve
    the held-out test items.
    """

    user_city = str(user_row["city"]).strip().casefold()

    candidates = active_restaurants[
        active_restaurants["city"]
        .astype(str)
        .str.strip()
        .str.casefold()
        .eq(user_city)
    ].copy()

    candidates = candidates[
        (
            candidates["avg_cost_for_two"] >=
            float(user_row["min_budget"])
        ) &
        (
            candidates["avg_cost_for_two"] <=
            float(user_row["max_budget"])
        )
    ].copy()

    seen_ids = get_positive_seen_ids(train_df, user_id)

    candidates = candidates[
        ~candidates["restaurant_id"].isin(seen_ids)
    ]

    return sorted(
        candidates["restaurant_id"].astype(str).tolist()
    )


# ==================================
# 4. METRICS
# ==================================

def calculate_metrics(
    recommendations,
    relevant_items,
    k=5
):
    """
    Binary relevance metrics at K.

    Precision@K = hits / K
    Recall@K    = hits / |relevant|
    HitRate@K   = 1 if any hit else 0
    NDCG@K      = DCG@K / IDCG@K with binary gains
    """

    recommendations = [
        str(item) for item in recommendations
    ]

    relevant_items = {
        str(item) for item in relevant_items
    }

    if not relevant_items:
        raise ValueError(
            "Cannot calculate metrics without relevant items"
        )

    if len(recommendations) < k:
        raise ValueError(
            f"Expected at least {k} recommendations, "
            f"got {len(recommendations)}"
        )

    if len(set(recommendations[:k])) != k:
        raise ValueError(
            "Recommendations contain duplicate restaurant IDs"
        )

    top_k = recommendations[:k]

    hits = [
        1 if item in relevant_items else 0
        for item in top_k
    ]

    hit_count = sum(hits)

    precision = hit_count / k

    recall = hit_count / len(relevant_items)

    hit_rate = 1.0 if hit_count > 0 else 0.0

    dcg = sum(
        hit / math.log2(rank + 2)
        for rank, hit in enumerate(hits)
    )

    ideal_hit_count = min(
        len(relevant_items),
        k
    )

    idcg = sum(
        1 / math.log2(rank + 2)
        for rank in range(ideal_hit_count)
    )

    ndcg = dcg / idcg if idcg > 0 else 0.0

    return {
        "precision": precision,
        "recall": recall,
        "hit_rate": hit_rate,
        "ndcg": ndcg,
        "hits": hit_count
    }


def aggregate_metrics(metric_rows):

    if not metric_rows:
        raise ValueError(
            "Cannot aggregate an empty list of metrics"
        )

    return {
        "precision": float(np.mean([
            row["precision"] for row in metric_rows
        ])),
        "recall": float(np.mean([
            row["recall"] for row in metric_rows
        ])),
        "hit_rate": float(np.mean([
            row["hit_rate"] for row in metric_rows
        ])),
        "ndcg": float(np.mean([
            row["ndcg"] for row in metric_rows
        ]))
    }


def top_k_recommendations(
    scored_df,
    score_column,
    k=5
):
    """
    Deterministic top-K extraction with restaurant_id tie-breaking.
    """

    if score_column not in scored_df.columns:
        raise ValueError(
            f"Missing score column: {score_column}"
        )

    scores = pd.to_numeric(
        scored_df[score_column],
        errors="coerce"
    )

    if not np.isfinite(scores.to_numpy()).all():
        raise ValueError(
            f"Score column {score_column} contains NaN or infinity"
        )

    ranked = scored_df.sort_values(
        by=[score_column, "restaurant_id"],
        ascending=[False, True],
        kind="mergesort"
    ).head(k)

    recommendations = (
        ranked["restaurant_id"].astype(str).tolist()
    )

    if len(recommendations) < k:
        raise ValueError(
            f"Expected at least {k} ranked candidates, "
            f"got {len(recommendations)}"
        )

    if len(set(recommendations)) != k:
        raise ValueError(
            "Duplicate restaurant IDs in top-K recommendations"
        )

    return recommendations


def validate_recommendation_list(
    recommendations,
    active_ids,
    seen_ids,
    k=5
):

    if len(recommendations) < k:
        raise ValueError(
            f"Expected at least {k} recommendations, "
            f"got {len(recommendations)}"
        )

    if len(set(recommendations)) != len(recommendations):
        raise ValueError(
            "Duplicate restaurant IDs in recommendations"
        )

    invalid_ids = (
        set(recommendations) - set(active_ids)
    )

    if invalid_ids:
        raise ValueError(
            "Recommendations contain inactive or unknown "
            f"restaurant IDs: {sorted(invalid_ids)}"
        )

    seen_recommendations = (
        set(recommendations) & set(seen_ids)
    )

    if seen_recommendations:
        raise ValueError(
            "Recommendations contain training-history items: "
            f"{sorted(seen_recommendations)}"
        )

    return True


def recommendation_coverage(
    recommendation_lists,
    active_ids
):

    unique_recommendations = set()

    for recommendations in recommendation_lists:
        unique_recommendations.update(recommendations)

    if not active_ids:
        return 0.0

    return (
        len(unique_recommendations) /
        len(active_ids)
    )


# ==================================
# 5. STATISTICAL HELPERS
# ==================================

def bootstrap_ci(
    values,
    n_boot=2000,
    seed=42
):

    values = np.asarray(values, dtype=float)

    if values.size == 0:
        raise ValueError(
            "Cannot bootstrap an empty array"
        )

    rng = np.random.default_rng(seed)

    means = np.empty(n_boot, dtype=float)

    for index in range(n_boot):
        sample = rng.choice(
            values,
            size=values.size,
            replace=True
        )
        means[index] = sample.mean()

    return (
        float(np.percentile(means, 2.5)),
        float(np.percentile(means, 97.5))
    )


def bootstrap_paired_difference_ci(
    values_a,
    values_b,
    n_boot=2000,
    seed=42
):
    """
    Paired bootstrap CI for mean(a - b).
    """

    values_a = np.asarray(values_a, dtype=float)
    values_b = np.asarray(values_b, dtype=float)

    if values_a.shape != values_b.shape:
        raise ValueError(
            "Paired arrays must have the same shape"
        )

    differences = values_a - values_b

    rng = np.random.default_rng(seed)

    means = np.empty(n_boot, dtype=float)

    for index in range(n_boot):
        sample = rng.choice(
            differences,
            size=differences.size,
            replace=True
        )
        means[index] = sample.mean()

    return (
        float(np.percentile(means, 2.5)),
        float(np.percentile(means, 97.5))
    )


# ==================================
# 6. LEAKAGE + FEATURE CHECKS
# ==================================

def verify_no_train_test_overlap(
    train_df,
    test_df
):

    overlap = train_df[
        ["user_id", "restaurant_id"]
    ].merge(
        test_df[["user_id", "restaurant_id"]],
        on=["user_id", "restaurant_id"],
        how="inner"
    )

    if not overlap.empty:
        raise ValueError(
            "Train/test user-restaurant overlap detected: "
            f"{len(overlap)} pairs"
        )

    return 0


def verify_temporal_order(
    train_df,
    test_df
):

    train_max = (
        train_df
        .groupby("user_id")["timestamp"]
        .max()
        .rename("train_max_timestamp")
    )

    # A user may have several test rows; every test interaction must be
    # newer than that user's latest training interaction.
    test_timestamps = (
        test_df
        .groupby("user_id")["timestamp"]
        .min()
        .rename("test_timestamp")
    )

    comparison = pd.concat(
        [train_max, test_timestamps],
        axis=1
    )

    violations = comparison[
        comparison["test_timestamp"] <
        comparison["train_max_timestamp"]
    ]

    if not violations.empty:
        raise ValueError(
            "Test interaction is older than a training "
            f"interaction for {len(violations)} users"
        )

    return 0


def verify_ranking_features(
    recomputed_features,
    saved_features_path
):
    """
    Verify that the saved ranking-feature artifact is identical to
    features rebuilt from the current training data.
    """

    saved_features = pd.read_csv(
        saved_features_path,
        parse_dates=["last_interaction"]
    )

    numeric_columns = [
        "interaction_count",
        "unique_users",
        "total_interaction_weight",
        "average_interaction_weight",
        "average_party_size",
        "days_since_last_interaction",
        "recency_score",
        "popularity_score",
        "avg_cost_for_two",
        "rating"
    ]

    required_columns = (
        set(numeric_columns)
        | {
            "restaurant_id",
            "name",
            "city",
            "cuisine",
            "is_active",
            "last_interaction"
        }
    )

    missing_columns = (
        required_columns - set(saved_features.columns)
    )

    if missing_columns:
        raise ValueError(
            "Saved ranking features are missing columns: "
            f"{sorted(missing_columns)}"
        )

    recomputed = recomputed_features.copy()
    saved = saved_features.copy()

    recomputed["restaurant_id"] = (
        recomputed["restaurant_id"].astype(str)
    )
    saved["restaurant_id"] = (
        saved["restaurant_id"].astype(str)
    )

    recomputed = recomputed.sort_values(
        "restaurant_id"
    ).reset_index(drop=True)

    saved = saved.sort_values(
        "restaurant_id"
    ).reset_index(drop=True)

    if not recomputed["restaurant_id"].equals(
        saved["restaurant_id"]
    ):
        raise ValueError(
            "Saved ranking features contain a different "
            "restaurant ID set"
        )

    for column in numeric_columns:
        if not np.allclose(
            recomputed[column].astype(float),
            saved[column].astype(float),
            rtol=1e-9,
            atol=1e-9,
            equal_nan=True
        ):
            raise ValueError(
                f"Saved ranking feature mismatch in column: {column}"
            )

    for column in ["name", "city", "cuisine"]:
        if not recomputed[column].astype(str).equals(
            saved[column].astype(str)
        ):
            raise ValueError(
                f"Saved ranking feature mismatch in column: {column}"
            )

    if not recomputed["is_active"].astype(bool).equals(
        saved["is_active"].astype(bool)
    ):
        raise ValueError(
            "Saved ranking feature mismatch in is_active"
        )

    return True


# ==================================
# 7. METRIC SELF-TEST
# ==================================

def metric_self_test():

    # Hand-checkable example:
    # relevant = {A, C}, recommendations = [B, A, D, C, E]
    metrics = calculate_metrics(
        ["B", "A", "D", "C", "E"],
        {"A", "C"},
        k=5
    )

    expected_dcg = (
        1 / math.log2(3) +
        1 / math.log2(5)
    )
    expected_idcg = (
        1 / math.log2(2) +
        1 / math.log2(3)
    )

    assert math.isclose(
        metrics["precision"], 0.4
    )
    assert math.isclose(
        metrics["recall"], 1.0
    )
    assert math.isclose(
        metrics["hit_rate"], 1.0
    )
    assert math.isclose(
        metrics["ndcg"],
        expected_dcg / expected_idcg
    )

    perfect = calculate_metrics(
        ["A", "B", "C", "D", "E"],
        {"A"},
        k=5
    )

    assert math.isclose(perfect["precision"], 0.2)
    assert math.isclose(perfect["recall"], 1.0)
    assert math.isclose(perfect["hit_rate"], 1.0)
    assert math.isclose(perfect["ndcg"], 1.0)

    no_hits = calculate_metrics(
        ["B", "C", "D", "E", "F"],
        {"A"},
        k=5
    )

    assert math.isclose(no_hits["precision"], 0.0)
    assert math.isclose(no_hits["recall"], 0.0)
    assert math.isclose(no_hits["hit_rate"], 0.0)
    assert math.isclose(no_hits["ndcg"], 0.0)

    try:
        calculate_metrics(
            ["A", "A", "B", "C", "D"],
            {"A"},
            k=5
        )
    except ValueError:
        pass
    else:
        raise AssertionError(
            "Duplicate recommendations were not rejected"
        )

    try:
        calculate_metrics(
            ["A", "B"],
            {"A"},
            k=5
        )
    except ValueError:
        pass
    else:
        raise AssertionError(
            "Short recommendation lists were not rejected"
        )

    return True
