
import pandas as pd
from pathlib import Path


# ==================================
# 1. PROJECT PATHS
# ==================================

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"

users = pd.read_csv(
    DATA_DIR / "users.csv"
)

restaurants = pd.read_csv(
    DATA_DIR / "restaurants.csv"
)

interactions = pd.read_csv(
    DATA_DIR / "weighted_interactions.csv"
)


# ==================================
# 2. CREATE USER-ITEM MATRIX
# ==================================

user_item_matrix = interactions.pivot_table(
    index="user_id",
    columns="restaurant_id",
    values="weight",
    aggfunc="sum",
    fill_value=0
)


# ==================================
# 3. INCLUDE ALL USERS AND RESTAURANTS
# ==================================

user_item_matrix = user_item_matrix.reindex(
    index=users["user_id"],
    columns=restaurants.loc[
        restaurants["is_active"] == True,
        "restaurant_id"
    ],
    fill_value=0
)


# ==================================
# 4. SAVE MATRIX
# ==================================

output_path = DATA_DIR / "user_item_matrix.csv"

user_item_matrix.to_csv(output_path)


# ==================================
# 5. DISPLAY RESULTS
# ==================================

print("\nUSER-ITEM INTERACTION MATRIX\n")

print(user_item_matrix)

print("\nMatrix Shape:", user_item_matrix.shape)

print("\nTotal Users:", user_item_matrix.shape[0])

print("Total Restaurants:", user_item_matrix.shape[1])

print("\nMatrix saved at:", output_path)
