# ml/evaluation/evaluate_model.py

import pandas as pd
import math

from pathlib import Path
from ml.models.content_based import recommend_restaurants


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"

train_df = pd.read_csv(
    DATA_DIR / "train_interactions.csv"
)

test_df = pd.read_csv(
    DATA_DIR / "test_interactions.csv"
)


# ==================================
# 2. EVALUATION SETTINGS
# ==================================

K = 3

# Only positive interactions are relevant
test_df = test_df[
    test_df["interaction_weight"] > 0
]


# ==================================
# 3. METRIC FUNCTIONS
# ==================================

def precision_at_k(recommended, relevant, k):

    hits = len(set(recommended[:k]) & relevant)

    return hits / k


def recall_at_k(recommended, relevant, k):

    hits = len(set(recommended[:k]) & relevant)

    if not relevant:
        return 0

    return hits / len(relevant)


def hit_rate_at_k(recommended, relevant, k):

    hits = set(recommended[:k]) & relevant

    return 1 if hits else 0


def ndcg_at_k(recommended, relevant, k):

    dcg = 0

    for rank, restaurant_id in enumerate(
        recommended[:k], start=1
    ):

        if restaurant_id in relevant:

            dcg += 1 / math.log2(rank + 1)

    ideal_hits = min(len(relevant), k)

    idcg = sum(
        1 / math.log2(rank + 1)
        for rank in range(1, ideal_hits + 1)
    )

    if idcg == 0:
        return 0

    return dcg / idcg


# ==================================
# 4. EVALUATION
# ==================================

results = []

for user_id, user_test in test_df.groupby("user_id"):

    relevant_restaurants = set(
        user_test["restaurant_id"]
    )

    recommendations = recommend_restaurants(
        user_id=user_id,
        train_df=train_df,
        top_n=K
    )

    recommended_ids = (
        recommendations["restaurant_id"].tolist()
    )

    precision = precision_at_k(
        recommended_ids,
        relevant_restaurants,
        K
    )

    recall = recall_at_k(
        recommended_ids,
        relevant_restaurants,
        K
    )

    hit_rate = hit_rate_at_k(
        recommended_ids,
        relevant_restaurants,
        K
    )

    ndcg = ndcg_at_k(
        recommended_ids,
        relevant_restaurants,
        K
    )

    results.append({
        "user_id": user_id,
        "relevant_restaurants": list(relevant_restaurants),
        "recommended_restaurants": recommended_ids,
        "precision": precision,
        "recall": recall,
        "hit_rate": hit_rate,
        "ndcg": ndcg
    })


# ==================================
# 5. FINAL RESULTS
# ==================================

results_df = pd.DataFrame(results)

if results_df.empty:

    print("No eligible users found for evaluation.")

else:

    print("\nUSER-WISE EVALUATION")
    print(results_df.to_string(index=False))

    print("\nOVERALL MODEL PERFORMANCE")

    print(f"Precision@{K}: {results_df['precision'].mean():.4f}")
    print(f"Recall@{K}:    {results_df['recall'].mean():.4f}")
    print(f"Hit Rate@{K}:  {results_df['hit_rate'].mean():.4f}")
    print(f"NDCG@{K}:      {results_df['ndcg'].mean():.4f}")