
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "datasets" / "processed"

files = [
    "train_interactions.csv",
    "test_interactions.csv",
    "users.csv",
    "restaurants.csv"
]

for file_name in files:
    file_path = DATA_DIR / file_name

    print("\n" + "=" * 65)
    print(f"FILE: {file_name}")
    print("=" * 65)

    if not file_path.exists():
        print("File not found:", file_path)
        continue

    df = pd.read_csv(file_path)

    print("\nShape:", df.shape)
    print("\nColumns:")
    print(df.columns.tolist())

    print("\nData types:")
    print(df.dtypes)

    print("\nFirst 5 rows:")
    print(df.head().to_string(index=False))

    print("\nMissing values:")
    print(df.isnull().sum().to_string())

    if "user_id" in df.columns:
        print("\nUnique users:", df["user_id"].nunique())

    if "restaurant_id" in df.columns:
        print("Unique restaurants:", df["restaurant_id"].nunique())

    if "interaction_weight" in df.columns:
        print("\nInteraction weight distribution:")
        print(df["interaction_weight"].value_counts().sort_index())

    if "weight" in df.columns:
        print("\nWeight distribution:")
        print(df["weight"].value_counts().sort_index())

    if "action" in df.columns:
        print("\nAction distribution:")
        print(df["action"].value_counts())

    print()
