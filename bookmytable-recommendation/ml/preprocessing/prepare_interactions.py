
import pandas as pd
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "datasets" / "processed"

interactions = pd.read_csv(
    DATA_DIR / "interactions.csv"
)

# Assign weights to actions
action_weights = {
    "view": 1,
    "click": 2,
    "favorite": 4,
    "booking": 5
}

# Convert action into numerical weight
interactions["weight"] = (
    interactions["action"].map(action_weights).fillna(0)
)

# Cancelled bookings should not count as positive signals
interactions.loc[
    interactions["booking_status"] == "cancelled",
    "weight"
] = 0

# Save weighted interactions
interactions.to_csv(
    DATA_DIR / "weighted_interactions.csv",
    index=False
)

print("Interaction weights generated!")

print(
    interactions[
        ["user_id", "restaurant_id", "action", "weight"]
    ]
)
