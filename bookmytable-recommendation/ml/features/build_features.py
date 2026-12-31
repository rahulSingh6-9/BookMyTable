
import pandas as pd
from pathlib import Path
from sklearn.preprocessing import StandardScaler

# Project paths
BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"
OUTPUT_DIR = BASE_DIR / "datasets" / "processed"

# Load cleaned restaurant data
restaurants = pd.read_csv(
    DATA_DIR / "restaurants.csv"
)

# -------------------------
# 1. SELECT FEATURES
# -------------------------

features = restaurants[
    [
        "restaurant_id",
        "city",
        "cuisine",
        "avg_cost_for_two",
        "rating",
        "is_active"
    ]
].copy()


# -------------------------
# 2. ONE-HOT ENCODING
# -------------------------

features = pd.get_dummies(
    features,
    columns=["city", "cuisine"],
    dtype=int
)


# -------------------------
# 3. FEATURE SCALING
# -------------------------

numeric_columns = [
    "avg_cost_for_two",
    "rating"
]

scaler = StandardScaler()

features[numeric_columns] = scaler.fit_transform(
    features[numeric_columns]
)


# -------------------------
# 4. BOOLEAN CONVERSION
# -------------------------

features["is_active"] = (
    features["is_active"].astype(int)
)


# -------------------------
# 5. SAVE FEATURES
# -------------------------

features.to_csv(
    OUTPUT_DIR / "restaurant_features.csv",
    index=False
)

print("Feature engineering completed!")

print("\nFinal Features:")
print(features)

print("\nFeature Shape:", features.shape)
