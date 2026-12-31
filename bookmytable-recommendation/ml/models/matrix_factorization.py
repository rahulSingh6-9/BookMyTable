
import pandas as pd
from pathlib import Path
from sklearn.decomposition import TruncatedSVD


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "datasets" / "processed"


# ==================================
# 2. LOAD DATA
# ==================================

users = pd.read_csv(DATA_DIR / "users.csv")
restaurants = pd.read_csv(DATA_DIR / "restaurants.csv")
train_interactions = pd.read_csv(DATA_DIR / "train_interactions.csv")

# train_interactions uses interaction_weight
# weighted_interactions.csv uses weight


# ==================================
# 3. BUILD TRAINING MATRIX
# ==================================

train_matrix = train_interactions.pivot_table(
    index="user_id",
    columns="restaurant_id",
    values="interaction_weight",
    aggfunc="sum",
    fill_value=0
)

# Include all users and active restaurants
active_restaurants = restaurants.loc[
    restaurants["is_active"] == True,
    "restaurant_id"
].astype(str)

train_matrix = train_matrix.reindex(
    index=users["user_id"].astype(str),
    columns=active_restaurants,
    fill_value=0
)

print("Training Matrix Shape:")
print(train_matrix.shape)


# ==================================
# 4. APPLY TRUNCATED SVD
# ==================================

n_components = 10

svd = TruncatedSVD(
    n_components=n_components,
    random_state=42
)

user_factors = svd.fit_transform(train_matrix)

item_factors = svd.components_

print("\nUser Factors Shape:")
print(user_factors.shape)

print("\nItem Factors Shape:")
print(item_factors.shape)

print("\nExplained Variance Ratio:")
print(round(svd.explained_variance_ratio_.sum(), 4))


# ==================================
# 5. RECONSTRUCT PREDICTION SCORES
# ==================================

predicted_matrix = user_factors @ item_factors

predicted_df = pd.DataFrame(
    predicted_matrix,
    index=train_matrix.index,
    columns=train_matrix.columns
)


# ==================================
# 6. RECOMMENDATION FUNCTION
# ==================================

def recommend_restaurants(user_id, top_n=5):

    if user_id not in predicted_df.index:
        print(f"User {user_id} not found.")
        return

    # Predicted interaction scores for this user
    scores = predicted_df.loc[user_id].copy()

    # Exclude restaurants already interacted with
    interacted = train_matrix.loc[user_id]

    scores = scores[interacted == 0]

    # Select highest-scoring restaurants
    recommendations = scores.sort_values(
        ascending=False
    ).head(top_n)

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

    print(f"\nMatrix Factorization Recommendations for {user_id}:\n")
    print(result.to_string(index=False))


# ==================================
# 7. TEST MODEL
# ==================================

recommend_restaurants("U001", top_n=5)
