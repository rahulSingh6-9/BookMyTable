
import pandas as pd
from pathlib import Path

# Project paths
BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "datasets" / "raw"
PROCESSED_DIR = BASE_DIR / "datasets" / "processed"

PROCESSED_DIR.mkdir(parents=True, exist_ok=True)


# Load datasets
users = pd.read_csv(RAW_DIR / "users.csv")

restaurants = pd.read_csv(
    RAW_DIR / "restaurants.csv"
)

interactions = pd.read_csv(
    RAW_DIR / "interactions.csv"
)


# -------------------------
# 1. USERS CLEANING
# -------------------------

users = users.drop_duplicates(subset=["user_id"])

users["city"] = (
    users["city"].str.strip().str.title()
)

users["preferred_cuisine"] = (
    users["preferred_cuisine"].str.strip().str.title()
)

users["min_budget"] = pd.to_numeric(
    users["min_budget"], errors="coerce"
)

users["max_budget"] = pd.to_numeric(
    users["max_budget"], errors="coerce"
)


# -------------------------
# 2. RESTAURANT CLEANING
# -------------------------

restaurants = restaurants.drop_duplicates(
    subset=["restaurant_id"]
)

restaurants["city"] = (
    restaurants["city"].str.strip().str.title()
)

restaurants["cuisine"] = (
    restaurants["cuisine"].str.strip().str.title()
)

restaurants["rating"] = pd.to_numeric(
    restaurants["rating"], errors="coerce"
)

restaurants["avg_cost_for_two"] = pd.to_numeric(
    restaurants["avg_cost_for_two"], errors="coerce"
)


# -------------------------
# 3. INTERACTION CLEANING
# -------------------------

interactions = interactions.drop_duplicates(
    subset=["interaction_id"]
)

interactions["timestamp"] = pd.to_datetime(
    interactions["timestamp"], errors="coerce"
)

interactions["action"] = (
    interactions["action"].str.strip().str.lower()
)

interactions["party_size"] = pd.to_numeric(
    interactions["party_size"], errors="coerce"
)


# -------------------------
# 4. VALIDATE REFERENCES
# -------------------------

# Remove interactions with unknown users/restaurants
interactions = interactions[
    interactions["user_id"].isin(users["user_id"])
    & interactions["restaurant_id"].isin(
        restaurants["restaurant_id"]
    )
]


# -------------------------
# 5. SAVE PROCESSED DATA
# -------------------------

users.to_csv(PROCESSED_DIR / "users.csv", index=False)

restaurants.to_csv(
    PROCESSED_DIR / "restaurants.csv",
    index=False
)

interactions.to_csv(
    PROCESSED_DIR / "interactions.csv",
    index=False
)


# -------------------------
# 6. FINAL REPORT
# -------------------------

print("Data preprocessing completed!")

print("\nUsers:", len(users))
print("Restaurants:", len(restaurants))
print("Interactions:", len(interactions))

print("\nProcessed files saved at:", PROCESSED_DIR)
