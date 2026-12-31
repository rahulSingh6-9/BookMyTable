
import pandas as pd
import numpy as np

from pathlib import Path
from sklearn.metrics.pairwise import cosine_similarity
from sklearn.decomposition import TruncatedSVD


# ==========================================
# 1. PROJECT PATHS
# ==========================================

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "datasets" / "processed"

K = 5
N_COMPONENTS = 10


# ==========================================
# 2. LOAD DATA
# ==========================================

users = pd.read_csv(DATA_DIR / "users.csv")
restaurants = pd.read_csv(DATA_DIR / "restaurants.csv")

train_df = pd.read_csv(
    DATA_DIR / "train_interactions.csv"
)

test_df = pd.read_csv(
    DATA_DIR / "test_interactions.csv"
)

# Ensure IDs are strings
for df in [users, restaurants, train_df, test_df]:
    if "user_id" in df.columns:
        df["user_id"] = df["user_id"].astype(str)

    if "restaurant_id" in df.columns:
        df["restaurant_id"] = df["restaurant_id"].astype(str)


# ==========================================
# 3. BUILD TRAINING MATRIX
# ==========================================

active_restaurants = restaurants.loc[
    restaurants["is_active"] == True,
    "restaurant_id"
].astype(str)

train_matrix = train_df.pivot_table(
    index="user_id",
    columns="restaurant_id",
    values="interaction_weight",
    aggfunc="sum",
    fill_value=0
)

train_matrix = train_matrix.reindex(
    index=users["user_id"],
    columns=active_restaurants,
    fill_value=0
)

print("Training Matrix:", train_matrix.shape)
print("Test Interactions:", len(test_df))


# ==========================================
# 4. USER-BASED CF
# ==========================================

user_similarity = cosine_similarity(train_matrix)

user_similarity_df = pd.DataFrame(
    user_similarity,
    index=train_matrix.index,
    columns=train_matrix.index
)


def user_based_recommend(user_id):

    similarities = user_similarity_df.loc[user_id].copy()

    # Exclude target user
    similarities = similarities.drop(user_id)

    # Keep only positive similarities
    similarities = similarities[similarities > 0]

    if similarities.empty:
        scores = pd.Series(
            0.0,
            index=train_matrix.columns
        )
    else:
        neighbor_matrix = train_matrix.loc[
            similarities.index
        ]

        scores = similarities @ neighbor_matrix

        scores = scores / similarities.sum()

    # Exclude previously interacted restaurants
    seen = train_matrix.loc[user_id] > 0
    scores = scores[~seen]

    return scores.sort_values(ascending=False).head(K)


# ==========================================
# 5. ITEM-BASED CF
# ==========================================

item_similarity = cosine_similarity(train_matrix.T)

item_similarity_df = pd.DataFrame(
    item_similarity,
    index=train_matrix.columns,
    columns=train_matrix.columns
)


def item_based_recommend(user_id):

    user_vector = train_matrix.loc[user_id]

    scores = item_similarity_df.dot(user_vector)

    total_weight = user_vector.sum()

    if total_weight > 0:
        scores = scores / total_weight

    # Exclude previously interacted restaurants
    scores = scores[user_vector == 0]

    return scores.sort_values(ascending=False).head(K)


# ==========================================
# 6. MATRIX FACTORIZATION (SVD)
# ==========================================

svd = TruncatedSVD(
    n_components=N_COMPONENTS,
    random_state=42
)

user_factors = svd.fit_transform(train_matrix)

item_factors = svd.components_

predicted_matrix = user_factors @ item_factors

predicted_df = pd.DataFrame(
    predicted_matrix,
    index=train_matrix.index,
    columns=train_matrix.columns
)


def svd_recommend(user_id):

    scores = predicted_df.loc[user_id].copy()

    # Exclude previously interacted restaurants
    seen = train_matrix.loc[user_id] > 0
    scores = scores[~seen]

    return scores.sort_values(ascending=False).head(K)


# ==========================================
# 7. EVALUATION METRICS
# ==========================================

def calculate_metrics(recommendations, relevant_items):

    recommended_items = list(recommendations.index)

    hits = len(
        set(recommended_items) & set(relevant_items)
    )

    precision = hits / K

    recall = (
        hits / len(relevant_items)
        if relevant_items else 0
    )

    hit_rate = 1 if hits > 0 else 0

    # Binary NDCG
    dcg = sum(
        1 / np.log2(rank + 2)
        for rank, item in enumerate(recommended_items)
        if item in relevant_items
    )

    ideal_hits = min(len(relevant_items), K)

    idcg = sum(
        1 / np.log2(rank + 2)
        for rank in range(ideal_hits)
    )

    ndcg = dcg / idcg if idcg > 0 else 0

    return precision, recall, hit_rate, ndcg


# ==========================================
# 8. EVALUATE ALL MODELS
# ==========================================

model_functions = {
    "User-Based CF": user_based_recommend,
    "Item-Based CF": item_based_recommend,
    "Matrix Factorization": svd_recommend
}

results = []

# Only evaluate users with training history
test_users = test_df[
    test_df["user_id"].isin(train_matrix.index)
]["user_id"].unique()

for model_name, recommend_function in model_functions.items():

    all_precision = []
    all_recall = []
    all_hit_rate = []
    all_ndcg = []

    for user_id in test_users:

        if train_matrix.loc[user_id].sum() == 0:
            continue

        relevant_items = set(
            test_df.loc[
                test_df["user_id"] == user_id,
                "restaurant_id"
            ]
        )

        recommendations = recommend_function(user_id)

        precision, recall, hit_rate, ndcg = calculate_metrics(
            recommendations,
            relevant_items
        )

        all_precision.append(precision)
        all_recall.append(recall)
        all_hit_rate.append(hit_rate)
        all_ndcg.append(ndcg)

    results.append({
        "Model": model_name,
        "Precision@5": np.mean(all_precision),
        "Recall@5": np.mean(all_recall),
        "HitRate@5": np.mean(all_hit_rate),
        "NDCG@5": np.mean(all_ndcg),
        "Evaluated Users": len(all_precision)
    })


# ==========================================
# 9. DISPLAY COMPARISON
# ==========================================

comparison = pd.DataFrame(results)

print("\nCOLLABORATIVE FILTERING MODEL COMPARISON\n")

print(
    comparison.to_string(
        index=False,
        float_format=lambda x: f"{x:.4f}"
    )
)

# Save results
output_path = DATA_DIR / "cf_model_comparison.csv"

comparison.to_csv(output_path, index=False)

print("\nComparison saved at:", output_path)
