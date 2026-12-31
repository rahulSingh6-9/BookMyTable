"""Load a trained NCF checkpoint and generate recommendations.

The public interface is intentionally small so it can be wrapped by a future
FastAPI endpoint:

    recommender = NCFRecommender()
    recommender.recommend("U001", top_n=5)

Explicit failure modes (never random embeddings for unseen entities):

    UnknownUserError          user ID is not in the model vocabulary
    ColdStartUserError        user has no positive training history
    UnknownRestaurantError    restaurant ID is not in the model vocabulary
    InactiveRestaurantError   known restaurant is inactive
    SeenItemError             explicitly requested item is already in the
                              user's positive training history
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import torch

BASE_DIR = Path(__file__).resolve().parents[2]

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ml.deep_learning.config import (  # noqa: E402
    NCF_BEST_PATH,
    RESTAURANTS_PATH,
    TRAIN_PATH,
    USERS_PATH,
    sha256_file,
)
from ml.deep_learning.dataset import IDMapper  # noqa: E402
from ml.deep_learning.ncf_model import load_checkpoint  # noqa: E402


# ==================================
# 1. ERRORS
# ==================================

class NCFInferenceError(Exception):
    """Base class for expected inference failures."""


class UnknownUserError(NCFInferenceError):
    pass


class ColdStartUserError(NCFInferenceError):
    pass


class UnknownRestaurantError(NCFInferenceError):
    pass


class InactiveRestaurantError(NCFInferenceError):
    pass


class SeenItemError(NCFInferenceError):
    pass


class CheckpointDataMismatchError(NCFInferenceError):
    pass


# ==================================
# 2. RECOMMENDER
# ==================================

class NCFRecommender:
    """Checkpoint-backed NCF recommender for active restaurants."""

    def __init__(
        self,
        checkpoint_path: Path = NCF_BEST_PATH,
        users_path: Path = USERS_PATH,
        restaurants_path: Path = RESTAURANTS_PATH,
        train_path: Path = TRAIN_PATH,
        device: str = "cpu",
    ) -> None:
        self.device = torch.device(device)

        self.model, self.config, payload = load_checkpoint(
            checkpoint_path,
            device=self.device,
        )

        self.mapper = IDMapper.from_metadata(payload)
        self.metadata = payload.get("metadata", {})

        users = pd.read_csv(users_path)
        restaurants = pd.read_csv(restaurants_path)
        train = pd.read_csv(train_path)

        users["user_id"] = users["user_id"].astype(str)
        restaurants["restaurant_id"] = (
            restaurants["restaurant_id"].astype(str)
        )
        train["user_id"] = train["user_id"].astype(str)
        train["restaurant_id"] = (
            train["restaurant_id"].astype(str)
        )

        if "interaction_weight" not in train.columns:
            raise ValueError(
                "train_interactions.csv is missing interaction_weight"
            )

        train["interaction_weight"] = pd.to_numeric(
            train["interaction_weight"],
            errors="coerce",
        ).fillna(0)

        if sorted(users["user_id"].tolist()) != self.mapper.user_ids:
            raise CheckpointDataMismatchError(
                "Checkpoint user vocabulary does not match users.csv"
            )

        if (
            sorted(restaurants["restaurant_id"].tolist())
            != self.mapper.restaurant_ids
        ):
            raise CheckpointDataMismatchError(
                "Checkpoint restaurant vocabulary does not match "
                "restaurants.csv"
            )

        expected_hash = self.metadata.get("train_csv_sha256")

        if (
            expected_hash
            and sha256_file(train_path) != expected_hash
        ):
            raise CheckpointDataMismatchError(
                "train_interactions.csv has changed since this "
                "checkpoint was trained"
            )

        self.users = users.set_index("user_id")
        self.restaurants = restaurants.set_index(
            "restaurant_id"
        )

        self.active_ids = set(
            restaurants.loc[
                restaurants["is_active"] == True,
                "restaurant_id",
            ].astype(str)
        )

        positive = train[train["interaction_weight"] > 0]

        self.positive_history: dict[str, set[str]] = {}

        for user_id, group in positive.groupby(
            "user_id",
            sort=True,
        ):
            self.positive_history[str(user_id)] = set(
                group["restaurant_id"].astype(str)
            )

    # ----------------------------------
    # VALIDATION
    # ----------------------------------

    def _require_servable_user(self, user_id: str) -> str:
        user_id = str(user_id)

        if user_id not in self.mapper.user_id_to_index:
            raise UnknownUserError(
                f"Unknown user ID: {user_id}"
            )

        if not self.positive_history.get(user_id):
            raise ColdStartUserError(
                f"User {user_id} has no positive training history; "
                "NCF cannot produce a meaningful user embedding"
            )

        return user_id

    def _resolve_candidates(
        self,
        user_id: str,
        restaurant_ids: list[str] | None,
    ) -> list[str]:
        history = self.positive_history.get(user_id, set())

        if restaurant_ids is None:
            return sorted(self.active_ids - history)

        resolved: list[str] = []
        seen_requested: set[str] = set()

        for value in restaurant_ids:
            restaurant_id = str(value)

            if restaurant_id in seen_requested:
                continue

            seen_requested.add(restaurant_id)

            if (
                restaurant_id
                not in self.mapper.restaurant_id_to_index
            ):
                raise UnknownRestaurantError(
                    f"Unknown restaurant ID: {restaurant_id}"
                )

            if restaurant_id not in self.active_ids:
                raise InactiveRestaurantError(
                    f"Restaurant {restaurant_id} is inactive"
                )

            if restaurant_id in history:
                raise SeenItemError(
                    f"Restaurant {restaurant_id} is already in "
                    f"the positive training history of {user_id}"
                )

            resolved.append(restaurant_id)

        return resolved

    # ----------------------------------
    # SCORING
    # ----------------------------------

    @torch.no_grad()
    def _score_pairs(
        self,
        user_id: str,
        restaurant_ids: list[str],
    ) -> np.ndarray:
        user_index = self.mapper.user_index(user_id)
        item_indices = [
            self.mapper.restaurant_index(restaurant_id)
            for restaurant_id in restaurant_ids
        ]

        user_tensor = torch.full(
            (len(item_indices),),
            user_index,
            dtype=torch.long,
            device=self.device,
        )
        item_tensor = torch.as_tensor(
            item_indices,
            dtype=torch.long,
            device=self.device,
        )

        probabilities = self.model.predict_proba(
            user_tensor,
            item_tensor,
        )

        scores = probabilities.cpu().numpy().astype(float)

        if not np.isfinite(scores).all():
            raise NCFInferenceError(
                "Model produced NaN or infinite scores"
            )

        return scores

    def score(
        self,
        user_id: str,
        restaurant_ids: list[str] | None = None,
    ) -> pd.DataFrame:
        """Return scores for eligible candidates, highest first.

        With ``restaurant_ids=None`` the candidate set is every active
        restaurant minus the user's positive training history.
        """

        user_id = self._require_servable_user(user_id)
        candidates = self._resolve_candidates(
            user_id,
            restaurant_ids,
        )

        columns = [
            "restaurant_id",
            "name",
            "city",
            "cuisine",
            "avg_cost_for_two",
            "rating",
            "ncf_score",
        ]

        if not candidates:
            return pd.DataFrame(columns=columns)

        scores = self._score_pairs(user_id, candidates)

        rows = []

        for restaurant_id, score in zip(candidates, scores):
            info = self.restaurants.loc[restaurant_id]
            rows.append({
                "restaurant_id": restaurant_id,
                "name": str(info["name"]),
                "city": str(info["city"]),
                "cuisine": str(info["cuisine"]),
                "avg_cost_for_two": float(
                    info["avg_cost_for_two"]
                ),
                "rating": float(info["rating"]),
                "ncf_score": float(score),
            })

        result = pd.DataFrame(rows, columns=columns)

        return result.sort_values(
            by=["ncf_score", "restaurant_id"],
            ascending=[False, True],
            kind="mergesort",
        ).reset_index(drop=True)

    def recommend(
        self,
        user_id: str,
        top_n: int = 5,
        restaurant_ids: list[str] | None = None,
    ) -> pd.DataFrame:
        """Return the top-N recommendations with ranks 1..N.

        If fewer than ``top_n`` eligible restaurants exist, all of them are
        returned rather than padding with invalid items.
        """

        if top_n < 1:
            raise ValueError("top_n must be at least 1")

        scored = self.score(
            user_id,
            restaurant_ids=restaurant_ids,
        )

        result = scored.head(top_n).copy()
        result.insert(
            0,
            "rank",
            range(1, len(result) + 1),
        )

        return result.reset_index(drop=True)


# ==================================
# 3. CLI
# ==================================

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate NCF recommendations for one user."
    )
    parser.add_argument(
        "--user-id",
        required=True,
        help="User ID such as U001",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=5,
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=NCF_BEST_PATH,
    )
    parser.add_argument(
        "--restaurant-ids",
        nargs="*",
        default=None,
        help="Optional explicit candidate restaurant IDs",
    )
    parser.add_argument(
        "--device",
        choices=["cpu", "cuda"],
        default="cpu",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    try:
        recommender = NCFRecommender(
            checkpoint_path=args.checkpoint,
            device=args.device,
        )
        result = recommender.recommend(
            user_id=args.user_id,
            top_n=args.top_n,
            restaurant_ids=args.restaurant_ids,
        )
    except NCFInferenceError as error:
        print(f"{type(error).__name__}: {error}")
        raise SystemExit(2)

    print("\nNCF recommendations")
    print("User:", args.user_id)
    print("Checkpoint:", args.checkpoint)
    print("Top N:", args.top_n)

    if result.empty:
        print("No eligible candidates.")
        return

    print(
        result.to_string(
            index=False,
            float_format=lambda value: f"{value:.6f}",
        )
    )


if __name__ == "__main__":
    main()
