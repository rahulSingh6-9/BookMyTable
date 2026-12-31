"""Data loading, ID mapping, validation split, and Dataset construction.

Only ``train_interactions.csv`` is read here. The test set is intentionally
absent from this module and from the whole training path.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import torch
from torch.utils.data import Dataset

from ml.deep_learning.config import (
    DATA_DIR,
    RESTAURANTS_PATH,
    TRAIN_PATH,
    USERS_PATH,
)


REQUIRED_COLUMNS = {
    "users.csv": {
        "user_id",
        "city",
        "preferred_cuisine",
        "min_budget",
        "max_budget",
    },
    "restaurants.csv": {
        "restaurant_id",
        "name",
        "city",
        "cuisine",
        "avg_cost_for_two",
        "rating",
        "is_active",
    },
    "train_interactions.csv": {
        "user_id",
        "restaurant_id",
        "timestamp",
        "interaction_weight",
    },
}


# ==================================
# 1. ID MAPPING
# ==================================

@dataclass
class IDMapper:
    """Stable mapping between string IDs and contiguous integer indices.

    Every user in ``users.csv`` and every restaurant in ``restaurants.csv``
    receives an index. Inactive restaurants are kept in the vocabulary so
    their training interactions still teach the model, but they are masked
    out at recommendation time.
    """

    user_ids: list[str]
    restaurant_ids: list[str]

    def __post_init__(self) -> None:
        self.user_ids = [str(value) for value in self.user_ids]
        self.restaurant_ids = [
            str(value) for value in self.restaurant_ids
        ]

        if len(set(self.user_ids)) != len(self.user_ids):
            raise ValueError("Duplicate user IDs in mapping")

        if len(set(self.restaurant_ids)) != len(self.restaurant_ids):
            raise ValueError("Duplicate restaurant IDs in mapping")

        self.user_id_to_index = {
            user_id: index
            for index, user_id in enumerate(self.user_ids)
        }

        self.restaurant_id_to_index = {
            restaurant_id: index
            for index, restaurant_id in enumerate(
                self.restaurant_ids
            )
        }

    @property
    def num_users(self) -> int:
        return len(self.user_ids)

    @property
    def num_restaurants(self) -> int:
        return len(self.restaurant_ids)

    @classmethod
    def from_dataframes(
        cls,
        users: pd.DataFrame,
        restaurants: pd.DataFrame,
    ) -> "IDMapper":
        return cls(
            user_ids=sorted(
                users["user_id"].astype(str).tolist()
            ),
            restaurant_ids=sorted(
                restaurants["restaurant_id"].astype(str).tolist()
            ),
        )

    @classmethod
    def from_metadata(cls, values: dict[str, Any]) -> "IDMapper":
        return cls(
            user_ids=[str(value) for value in values["user_ids"]],
            restaurant_ids=[
                str(value) for value in values["restaurant_ids"]
            ],
        )

    def user_index(self, user_id: str) -> int:
        try:
            return self.user_id_to_index[str(user_id)]
        except KeyError as error:
            raise KeyError(str(user_id)) from error

    def restaurant_index(self, restaurant_id: str) -> int:
        try:
            return self.restaurant_id_to_index[str(restaurant_id)]
        except KeyError as error:
            raise KeyError(str(restaurant_id)) from error

    def to_metadata(self) -> dict[str, Any]:
        return {
            "user_ids": list(self.user_ids),
            "restaurant_ids": list(self.restaurant_ids),
        }


# ==================================
# 2. TRAINING-ONLY DATA LOADING
# ==================================

def _validate_columns(
    frame: pd.DataFrame,
    file_name: str,
) -> None:
    missing = REQUIRED_COLUMNS[file_name] - set(frame.columns)

    if missing:
        raise ValueError(
            f"{file_name} is missing required columns: "
            f"{sorted(missing)}"
        )


def _to_bool(series: pd.Series) -> pd.Series:
    if series.dtype == bool:
        return series

    return (
        series.astype(str)
        .str.strip()
        .str.casefold()
        .isin(["true", "1", "yes"])
    )


def load_training_only_data(
    users_path: Path = USERS_PATH,
    restaurants_path: Path = RESTAURANTS_PATH,
    train_path: Path = TRAIN_PATH,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Load users, restaurants, and training interactions only.

    ``test_interactions.csv`` is not referenced anywhere in this function.
    """

    users = pd.read_csv(users_path)
    restaurants = pd.read_csv(restaurants_path)
    train = pd.read_csv(train_path)

    for file_name, frame in [
        ("users.csv", users),
        ("restaurants.csv", restaurants),
        ("train_interactions.csv", train),
    ]:
        _validate_columns(frame, file_name)

    users["user_id"] = users["user_id"].astype(str)
    restaurants["restaurant_id"] = (
        restaurants["restaurant_id"].astype(str)
    )
    train["user_id"] = train["user_id"].astype(str)
    train["restaurant_id"] = (
        train["restaurant_id"].astype(str)
    )

    train["timestamp"] = pd.to_datetime(
        train["timestamp"],
        errors="coerce",
    )
    train["interaction_weight"] = pd.to_numeric(
        train["interaction_weight"],
        errors="coerce",
    ).fillna(0)

    restaurants["is_active"] = _to_bool(
        restaurants["is_active"]
    )

    for column in ["avg_cost_for_two", "rating"]:
        restaurants[column] = pd.to_numeric(
            restaurants[column],
            errors="coerce",
        )

    for column in ["min_budget", "max_budget"]:
        users[column] = pd.to_numeric(
            users[column],
            errors="coerce",
        )

    unknown_users = set(train["user_id"]) - set(users["user_id"])
    unknown_restaurants = (
        set(train["restaurant_id"])
        - set(restaurants["restaurant_id"])
    )

    if unknown_users:
        raise ValueError(
            "Training users missing from users.csv: "
            f"{sorted(unknown_users)}"
        )

    if unknown_restaurants:
        raise ValueError(
            "Training restaurants missing from restaurants.csv: "
            f"{sorted(unknown_restaurants)}"
        )

    return users, restaurants, train


def get_active_restaurant_ids(
    restaurants: pd.DataFrame,
) -> list[str]:
    return sorted(
        restaurants.loc[
            restaurants["is_active"] == True,
            "restaurant_id",
        ]
        .astype(str)
        .tolist()
    )


# ==================================
# 3. TRAIN / VALIDATION SPLIT
# ==================================

def split_train_validation(
    train_df: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Leave the latest row out for every user with at least two rows.

    Users with one training row stay entirely in the fit partition. This
    keeps all users trainable while never touching the test set. Ties on
    timestamp are broken deterministically by restaurant ID.
    """

    data = train_df.copy()

    data["user_id"] = data["user_id"].astype(str)
    data["restaurant_id"] = (
        data["restaurant_id"].astype(str)
    )

    data = data.sort_values(
        by=["user_id", "timestamp", "restaurant_id"],
        ascending=[True, True, True],
        kind="mergesort",
    )

    validation_indices: list[int] = []

    for _, group in data.groupby("user_id", sort=True):
        if len(group) >= 2:
            validation_indices.append(group.index[-1])

    validation = data.loc[validation_indices].copy()
    fit = data.drop(index=validation_indices).copy()

    validation_pairs = set(
        zip(validation["user_id"], validation["restaurant_id"])
    )
    fit_pairs = set(zip(fit["user_id"], fit["restaurant_id"]))

    if validation_pairs & fit_pairs:
        raise ValueError(
            "Validation split overlaps the fit partition"
        )

    return (
        fit.sort_values(
            by=["user_id", "timestamp", "restaurant_id"],
            kind="mergesort",
        ).reset_index(drop=True),
        validation.sort_values(
            by=["user_id", "timestamp", "restaurant_id"],
            kind="mergesort",
        ).reset_index(drop=True),
    )


# ==================================
# 4. TORCH DATASET
# ==================================

class NCFDataset(Dataset):
    """Pointwise NCF examples: (user index, item index, binary label)."""

    def __init__(
        self,
        user_indices: list[int] | np.ndarray,
        item_indices: list[int] | np.ndarray,
        labels: list[int] | np.ndarray,
    ) -> None:
        user_indices = np.asarray(user_indices, dtype=np.int64)
        item_indices = np.asarray(item_indices, dtype=np.int64)
        labels = np.asarray(labels, dtype=np.float32)

        if not (
            user_indices.shape
            == item_indices.shape
            == labels.shape
        ):
            raise ValueError(
                "User indices, item indices, and labels must have "
                "the same shape"
            )

        if user_indices.size == 0:
            raise ValueError("Cannot create an empty NCFDataset")

        if np.any(user_indices < 0) or np.any(item_indices < 0):
            raise ValueError("Indices must be non-negative")

        if not np.isin(labels, [0.0, 1.0]).all():
            raise ValueError("Labels must be binary (0 or 1)")

        self.user_indices = torch.as_tensor(
            user_indices,
            dtype=torch.long,
        )
        self.item_indices = torch.as_tensor(
            item_indices,
            dtype=torch.long,
        )
        self.labels = torch.as_tensor(
            labels,
            dtype=torch.float32,
        )

    def __len__(self) -> int:
        return int(self.user_indices.shape[0])

    def __getitem__(
        self,
        index: int,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        return (
            self.user_indices[index],
            self.item_indices[index],
            self.labels[index],
        )


def build_dataset_from_examples(
    examples: pd.DataFrame,
    mapper: IDMapper,
) -> NCFDataset:
    """Map a user/restaurant/label table to integer-index tensors."""

    required = {"user_id", "restaurant_id", "label"}

    if not required.issubset(set(examples.columns)):
        raise ValueError(
            "Examples are missing columns: "
            f"{sorted(required - set(examples.columns))}"
        )

    user_indices = [
        mapper.user_index(user_id)
        for user_id in examples["user_id"].astype(str)
    ]
    item_indices = [
        mapper.restaurant_index(restaurant_id)
        for restaurant_id in examples["restaurant_id"].astype(str)
    ]

    return NCFDataset(
        user_indices=user_indices,
        item_indices=item_indices,
        labels=examples["label"].astype(int).tolist(),
    )
