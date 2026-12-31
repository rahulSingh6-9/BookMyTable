
import pandas as pd
from pathlib import Path
from sklearn.metrics.pairwise import cosine_similarity


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"

MATRIX_PATH = DATA_DIR / "user_item_matrix.csv"


# ==================================
# 2. LOAD USER-ITEM MATRIX
# ==================================

user_item_matrix = pd.read_csv(
    MATRIX_PATH,
    index_col=0
)

print("\nUser-Item Matrix Shape:")
print(user_item_matrix.shape)


# ==================================
# 3. CALCULATE USER SIMILARITY
# ==================================

similarity_array = cosine_similarity(user_item_matrix)

user_similarity = pd.DataFrame(
    similarity_array,
    index=user_item_matrix.index,
    columns=user_item_matrix.index
)

print("\nUser Similarity Matrix:")
print(user_similarity.round(2))


# ==================================
# 4. FIND SIMILAR USERS
# ==================================

def find_similar_users(user_id, top_n=5):

    if user_id not in user_similarity.index:
        raise ValueError(f"User {user_id} not found")

    similarities = user_similarity[user_id].drop(user_id)

    # Ignore users having zero similarity
    similarities = similarities[similarities > 0]

    similar_users = similarities.sort_values(
        ascending=False
    ).head(top_n)

    return similar_users


# ==================================
# 5. GENERATE RECOMMENDATIONS
# ==================================

def recommend_restaurants(user_id, top_n=5):

    similar_users = find_similar_users(user_id)

    if similar_users.empty:
        print(f"\nNo similar users found for {user_id}")
        return pd.DataFrame()

    # Restaurants already interacted with by target user
    user_history = user_item_matrix.loc[user_id]

    interacted_restaurants = user_history[
        user_history > 0
    ].index

    # Get similar users' interaction data
    neighbor_interactions = user_item_matrix.loc[
        similar_users.index
    ]

    # Calculate similarity-weighted restaurant scores
    scores = neighbor_interactions.T.dot(similar_users)

    # Normalize scores by total similarity
    scores = scores / similar_users.sum()

    # Exclude restaurants already interacted with
    scores = scores.drop(
        interacted_restaurants,
        errors="ignore"
    )

    # Sort recommendations
    recommendations = scores.sort_values(
        ascending=False
    ).head(top_n)

    result = recommendations.reset_index()

    result.columns = [
        "restaurant_id",
        "recommendation_score"
    ]

    return result


# ==================================
# 6. TEST THE MODEL
# ==================================

target_user = "U001"

print(f"\nSimilar users for {target_user}:")

print(
    find_similar_users(target_user).round(3)
)

print(f"\nRecommendations for {target_user}:")

print(
    recommend_restaurants(target_user)
)
