
import sys
import pandas as pd
import numpy as np

from pathlib import Path


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"

MODELS_DIR = BASE_DIR / "ml" / "models"

# Add models folder to Python import path
sys.path.insert(0, str(MODELS_DIR))


# ==================================
# 2. IMPORT HYBRID MODEL
# ==================================

from hybrid_recommendation import (
    recommend_hybrid,
    train_matrix
)


# ==================================
# 3. LOAD TEST DATA
# ==================================

test_df = pd.read_csv(
    DATA_DIR / "test_interactions.csv"
)

test_df["user_id"] = (
    test_df["user_id"].astype(str)
)

test_df["restaurant_id"] = (
    test_df["restaurant_id"].astype(str)
)

K = 5


# ==================================
# 4. CALCULATE METRICS
# ==================================

def calculate_metrics(
    recommended_items,
    relevant_items
):

    recommended_items = list(recommended_items)

    relevant_items = set(relevant_items)

    hits = [
        1 if item in relevant_items else 0
        for item in recommended_items
    ]

    # Precision@5
    precision = sum(hits) / K

    # Recall@5
    recall = (
        sum(hits) / len(relevant_items)
        if relevant_items
        else 0
    )

    # HitRate@5
    hit_rate = (
        1 if sum(hits) > 0 else 0
    )

    # DCG
    dcg = sum(
        hit / np.log2(rank + 2)
        for rank, hit in enumerate(hits)
    )

    # Ideal DCG
    ideal_hits = min(
        len(relevant_items),
        K
    )

    idcg = sum(
        1 / np.log2(rank + 2)
        for rank in range(ideal_hits)
    )

    # NDCG@5
    ndcg = (
        dcg / idcg
        if idcg > 0
        else 0
    )

    return (
        precision,
        recall,
        hit_rate,
        ndcg
    )


# ==================================
# 5. EVALUATE HYBRID MODEL
# ==================================

def evaluate_hybrid():

    results = []

    test_users = test_df[
        "user_id"
    ].unique()

    evaluated_users = 0

    for user_id in test_users:

        # User must exist in training matrix
        if user_id not in train_matrix.index:
            continue

        # Skip users without training history
        if train_matrix.loc[user_id].sum() <= 0:
            continue

        # Actual relevant restaurants from test data
        relevant_items = set(
            test_df.loc[
                test_df["user_id"] == user_id,
                "restaurant_id"
            ]
        )

        # Generate hybrid recommendations
        recommendations = recommend_hybrid(
            user_id=user_id,
            top_n=K
        )

        if recommendations.empty:

            recommended_items = []

        else:

            recommended_items = (
                recommendations["restaurant_id"]
                .astype(str)
                .tolist()
            )

        # Calculate evaluation metrics
        metrics = calculate_metrics(
            recommended_items,
            relevant_items
        )

        results.append(metrics)

        evaluated_users += 1

    # ==================================
    # 6. CHECK EVALUATION RESULTS
    # ==================================

    if not results:

        print("No users available for evaluation.")

        return

    metrics_df = pd.DataFrame(
        results,
        columns=[
            "Precision@5",
            "Recall@5",
            "HitRate@5",
            "NDCG@5"
        ]
    )

    # Average metrics across users
    average_metrics = metrics_df.mean()

    # ==================================
    # 7. DISPLAY RESULTS
    # ==================================

    print("\nHybrid Model Evaluation")
    print("--------------------------------")

    print(
        f"Evaluated Users: {evaluated_users}"
    )

    print(
        f"Precision@5: {average_metrics['Precision@5']:.6f}"
    )

    print(
        f"Recall@5: {average_metrics['Recall@5']:.6f}"
    )

    print(
        f"HitRate@5: {average_metrics['HitRate@5']:.6f}"
    )

    print(
        f"NDCG@5: {average_metrics['NDCG@5']:.6f}"
    )

    # ==================================
    # 8. SAVE EVALUATION RESULTS
    # ==================================

    output = pd.DataFrame([{

        "Model": "Hybrid Recommendation",

        "Precision@5": average_metrics["Precision@5"],

        "Recall@5": average_metrics["Recall@5"],

        "HitRate@5": average_metrics["HitRate@5"],

        "NDCG@5": average_metrics["NDCG@5"],

        "Evaluated Users": evaluated_users

    }])

    output_path = (
        DATA_DIR / "hybrid_evaluation.csv"
    )

    output.to_csv(
        output_path,
        index=False
    )

    print("\nEvaluation saved successfully:")

    print(output_path)


# ==================================
# 9. RUN EVALUATION
# ==================================

if __name__ == "__main__":

    evaluate_hybrid()
