
import pandas as pd
from pathlib import Path
from sklearn.metrics.pairwise import cosine_similarity


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "datasets" / "processed"


# ==================================
# 2. LOAD DATA
# ==================================

user_item_matrix = pd.read_csv(
    DATA_DIR / "user_item_matrix.csv",
    index_col=0
)

restaurants = pd.read_csv(
    DATA_DIR / "restaurants.csv"
)

user_item_matrix.index = user_item_matrix.index.astype(str)
user_item_matrix.columns = user_item_matrix.columns.astype(str)

print("User-Item Matrix Shape:")
print(user_item_matrix.shape)


# ==================================
# 3. TRANSPOSE MATRIX
# ==================================

item_user_matrix = user_item_matrix.T

print("\nItem-User Matrix Shape:")
print(item_user_matrix.shape)


# ==================================
# 4. CALCULATE ITEM SIMILARITY
# ==================================

item_similarity = cosine_similarity(item_user_matrix)

item_similarity_df = pd.DataFrame(
    item_similarity,
    index=item_user_matrix.index,
    columns=item_user_matrix.index
)

print("\nItem Similarity Matrix:")
print(item_similarity_df.round(2))


# ==================================
# 5. RECOMMENDATION FUNCTION
# ==================================

def recommend_restaurants(user_id, top_n=5):

    if user_id not in user_item_matrix.index:
        print(f"User {user_id} not found.")
        return

    user_interactions = user_item_matrix.loc[user_id]

    # Restaurants already interacted with
    interacted_restaurants = user_interactions[
        user_interactions > 0
    ].index.tolist()

    if not interacted_restaurants:
        print(f"No interaction history found for {user_id}.")
        return

    # Weighted similarity score for each candidate
    scores = item_similarity_df.dot(user_interactions)

    # Normalize by total interaction weight
    scores = scores / user_interactions.sum()

    # Remove previously interacted restaurants
    scores = scores.drop(
        labels=interacted_restaurants,
        errors="ignore"
    )

    # Sort by highest score
    recommendations = scores.sort_values(
        ascending=False
    ).head(top_n)

    # Attach restaurant details
    result = recommendations.rename(
        "recommendation_score"
    ).reset_index()

    result.columns = [
        "restaurant_id",
        "recommendation_score"
    ]

    result = result.merge(
        restaurants[
            ["restaurant_id", "name", "cuisine", "rating"]
        ],
        on="restaurant_id",
        how="left"
    )

    print(f"\nRecommendations for {user_id}:\n")
    print(result.to_string(index=False))


# ==================================
# 6. TEST MODEL
# ==================================

recommend_restaurants("U001", top_n=5)
