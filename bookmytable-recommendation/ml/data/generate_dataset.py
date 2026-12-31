
import pandas as pd
from pathlib import Path

# Project root directory
BASE_DIR = Path(__file__).resolve().parents[2]

# Dataset directories
RAW_DIR = BASE_DIR / "datasets" / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)


# -------------------------
# 1. USERS DATA
# -------------------------

users = [
    ["U001", "Kota", "Italian", 300, 800],
    ["U002", "Jaipur", "Indian", 200, 600],
    ["U003", "Kota", "Chinese", 400, 1000],
    ["U004", "Jaipur", "Italian", 500, 1200],
    ["U005", "Kota", "Indian", 200, 700],
    ["U006", "Kota", "Chinese", 300, 900],
]

users_df = pd.DataFrame(
    users,
    columns=[
        "user_id",
        "city",
        "preferred_cuisine",
        "min_budget",
        "max_budget"
    ]
)


# -------------------------
# 2. RESTAURANTS DATA
# -------------------------

restaurants = [
    ["R001", "Italian Cafe", "Kota", "Italian", 600, 4.5, True],
    ["R002", "Spice Garden", "Kota", "Indian", 400, 4.2, True],
    ["R003", "Dragon House", "Kota", "Chinese", 800, 4.7, True],
    ["R004", "Food Palace", "Jaipur", "Indian", 500, 4.3, True],
    ["R005", "Pizza Corner", "Jaipur", "Italian", 900, 4.6, True],
    ["R006", "Noodle Hub", "Kota", "Chinese", 500, 4.1, True],
]

restaurants_df = pd.DataFrame(
    restaurants,
    columns=[
        "restaurant_id",
        "name",
        "city",
        "cuisine",
        "avg_cost_for_two",
        "rating",
        "is_active"
    ]
)


# -------------------------
# 3. INTERACTIONS DATA
# -------------------------

interactions = [
    ["I001", "U001", "R001", "view", "2026-11-01 10:00:00", 2, None],
    ["I002", "U001", "R001", "favorite", "2026-11-01 10:05:00", 2, None],
    ["I003", "U001", "R002", "booking", "2026-11-01 11:00:00", 4, "confirmed"],
    ["I004", "U002", "R004", "view", "2026-11-01 12:00:00", 2, None],
    ["I005", "U002", "R004", "booking", "2026-11-01 12:30:00", 2, "confirmed"],
    ["I006", "U003", "R003", "click", "2026-11-02 14:00:00", 3, None],
    ["I007", "U003", "R006", "favorite", "2026-11-02 14:30:00", 3, None],
    ["I008", "U004", "R005", "booking", "2026-11-02 18:00:00", 2, "confirmed"],
    ["I009", "U005", "R002", "click", "2026-11-03 10:00:00", 2, None],
    ["I010", "U006", "R006", "booking", "2026-11-03 19:00:00", 4, "cancelled"],
]

interactions_df = pd.DataFrame(
    interactions,
    columns=[
        "interaction_id",
        "user_id",
        "restaurant_id",
        "action",
        "timestamp",
        "party_size",
        "booking_status"
    ]
)


# -------------------------
# 4. SAVE CSV FILES
# -------------------------

users_df.to_csv(RAW_DIR / "users.csv", index=False)

restaurants_df.to_csv(
    RAW_DIR / "restaurants.csv",
    index=False
)

interactions_df.to_csv(
    RAW_DIR / "interactions.csv",
    index=False
)

print("Dataset creation successful!")

print("\nUsers:", len(users_df))
print("Restaurants:", len(restaurants_df))
print("Interactions:", len(interactions_df))

print("\nUsers Dataset:")
print(users_df.head())

print("\nInteractions Dataset:")
print(interactions_df.head())
