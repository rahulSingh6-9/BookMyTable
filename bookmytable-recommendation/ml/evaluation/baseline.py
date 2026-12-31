import pandas as pd
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "datasets" / "processed"

restaurants = pd.read_csv(
    DATA_DIR / "restaurants.csv"
)

users = pd.read_csv(
    DATA_DIR / "users.csv"
)

train = pd.read_csv(
    DATA_DIR / "train_interactions.csv"
)

test = pd.read_csv(
    DATA_DIR / "test_interactions.csv"
)


def popularity_recommendations(user_id, top_n=3):

    user = users[
        users["user_id"] == user_id
    ].iloc[0]

    candidates = restaurants[
        (restaurants["is_active"] == True) &
        (restaurants["city"] == user["city"]) &
        (restaurants["avg_cost_for_two"] >= user["min_budget"]) &
        (restaurants["avg_cost_for_two"] <= user["max_budget"])
    ].copy()

    # Training history se interacted restaurants exclude karo
    seen = set(
        train.loc[
            train["user_id"] == user_id,
            "restaurant_id"
        ]
    )

    candidates = candidates[
        ~candidates["restaurant_id"].isin(seen)
    ]

    return candidates.sort_values(
        "rating",
        ascending=False
    ).head(top_n)


for user_id in test["user_id"].unique():

    print(f"\nBaseline recommendations for {user_id}")

    result = popularity_recommendations(
        user_id,
        top_n=3
    )

    print(
        result[
            ["restaurant_id", "name", "rating"]
        ].to_string(index=False)
    )