# ml/evaluation/split_data.py

import pandas as pd
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_PATH = BASE_DIR / "datasets" / "processed" / "weighted_interactions.csv"
OUTPUT_DIR = BASE_DIR / "datasets" / "processed"

interactions = pd.read_csv(DATA_PATH)
print("Available columns:", interactions.columns.tolist())
print(interactions.head())

interactions["timestamp"] = pd.to_datetime(
    interactions["timestamp"]
)

# Same user + restaurant ke interactions combine karo
grouped = (
    interactions
    .groupby(["user_id", "restaurant_id"], as_index=False)
    .agg(
        timestamp=("timestamp", "max"),
        interaction_weight=("weight", "sum")
    )
)

train_rows = []
test_rows = []

for user_id, user_data in grouped.groupby("user_id"):

    user_data = user_data.sort_values("timestamp")

    # Kam se kam 2 different restaurants hone chahiye
    if len(user_data) < 2:
        continue

    # Latest restaurant = test
    test_rows.append(user_data.iloc[-1])

    # Previous restaurants = train
    train_rows.extend(
        user_data.iloc[:-1].to_dict("records")
    )

train = pd.DataFrame(train_rows)
test = pd.DataFrame(test_rows)

train.to_csv(
    OUTPUT_DIR / "train_interactions.csv",
    index=False
)

test.to_csv(
    OUTPUT_DIR / "test_interactions.csv",
    index=False
)

print("Train data:")
print(train[["user_id", "restaurant_id"]])

print("\nTest data:")
print(test[["user_id", "restaurant_id"]])

print("\nTrain size:", len(train))
print("Test size:", len(test))