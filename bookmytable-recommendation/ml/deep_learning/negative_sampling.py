"""Controlled negative sampling for implicit-feedback NCF training.

Design choices (documented in PHASE_6_GUIDE.md):

* Only active restaurants are sampled as negatives.
* A user's entire training history (fit and validation rows, including
  low-weight and zero-weight rows) is excluded from that user's negative
  pool. A previously interacted restaurant is never labelled negative just
  because its aggregated weight is low.
* The test file is not read. Test restaurants can therefore appear as
  training negatives, which is a realistic false-negative risk rather than
  test-label leakage.
* Negatives are sampled uniformly without replacement per positive row and
  are fixed for a training run, which keeps runs reproducible.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ml.deep_learning.config import RELEVANCE_THRESHOLD


def build_negative_pools(
    all_train_df: pd.DataFrame,
    active_restaurant_ids: list[str],
) -> dict[str, list[str]]:
    """Return ``user_id -> sorted eligible negative items``.

    The exclusion set contains every restaurant in the user's training
    history, regardless of interaction weight.
    """

    active = sorted(
        {str(value) for value in active_restaurant_ids}
    )

    history: dict[str, set[str]] = {}

    for user_id, group in all_train_df.groupby(
        "user_id",
        sort=True,
    ):
        history[str(user_id)] = set(
            group["restaurant_id"].astype(str)
        )

    return {
        user_id: [
            restaurant_id
            for restaurant_id in active
            if restaurant_id not in seen
        ]
        for user_id, seen in history.items()
    }


def negative_pool_for_user(
    user_id: str,
    all_train_df: pd.DataFrame,
    active_restaurant_ids: list[str],
) -> list[str]:
    pools = build_negative_pools(
        all_train_df,
        active_restaurant_ids,
    )

    return pools.get(str(user_id), [])


def sample_training_examples(
    fit_df: pd.DataFrame,
    all_train_df: pd.DataFrame,
    active_restaurant_ids: list[str],
    num_negatives: int,
    seed: int,
) -> pd.DataFrame:
    """Build positive + negative rows for one training run.

    Every fit row with ``interaction_weight > 0`` contributes one positive
    example and ``num_negatives`` negative examples. Rows with weight 0 are
    neither positive nor negative; their restaurants are still excluded from
    the user's negative pool.
    """

    if num_negatives < 1:
        raise ValueError("num_negatives must be at least 1")

    positives = fit_df[
        fit_df["interaction_weight"] > 0
    ].copy()

    if positives.empty:
        raise ValueError(
            "No positive fit interactions are available for training"
        )

    positives["user_id"] = positives["user_id"].astype(str)
    positives["restaurant_id"] = (
        positives["restaurant_id"].astype(str)
    )

    positives = positives.sort_values(
        by=["user_id", "timestamp", "restaurant_id"],
        ascending=[True, True, True],
        kind="mergesort",
    ).reset_index(drop=True)

    pools = build_negative_pools(
        all_train_df,
        active_restaurant_ids,
    )

    rng = np.random.default_rng(seed)

    rows: list[dict[str, object]] = []

    for row in positives.itertuples(index=False):
        user_id = str(row.user_id)
        restaurant_id = str(row.restaurant_id)
        pool = pools.get(user_id, [])

        if len(pool) < num_negatives:
            raise ValueError(
                f"User {user_id} has only {len(pool)} eligible "
                f"negatives, but {num_negatives} were requested"
            )

        sampled = rng.choice(
            np.asarray(pool, dtype=object),
            size=num_negatives,
            replace=False,
        )

        rows.append({
            "user_id": user_id,
            "restaurant_id": restaurant_id,
            "label": 1,
            "source": "positive",
        })

        for negative_id in sampled:
            rows.append({
                "user_id": user_id,
                "restaurant_id": str(negative_id),
                "label": 0,
                "source": "sampled_negative",
            })

    examples = pd.DataFrame(rows)

    # Guard against a positive item accidentally entering the negative set.
    positive_pairs = set(zip(
        examples.loc[
            examples["label"] == 1,
            "user_id",
        ],
        examples.loc[
            examples["label"] == 1,
            "restaurant_id",
        ],
    ))
    negative_pairs = set(zip(
        examples.loc[
            examples["label"] == 0,
            "user_id",
        ],
        examples.loc[
            examples["label"] == 0,
            "restaurant_id",
        ],
    ))

    overlap = positive_pairs & negative_pairs

    if overlap:
        raise ValueError(
            "A restaurant was sampled as a negative for a user who "
            f"also has a positive example: {sorted(overlap)[:5]}"
        )

    return examples


def build_validation_universes(
    validation_df: pd.DataFrame,
    fit_df: pd.DataFrame,
    active_restaurant_ids: list[str],
) -> list[dict[str, object]]:
    """Build per-user validation candidate lists and labels.

    A validation row is used only when it is positive (weight > 0) and the
    restaurant is active. Candidates are all active restaurants minus the
    user's positive fit history, matching the Phase 5 evaluation universe.
    """

    active = sorted(
        {str(value) for value in active_restaurant_ids}
    )
    active_set = set(active)

    positive_fit = fit_df[
        fit_df["interaction_weight"] > 0
    ]

    fit_positive_history: dict[str, set[str]] = {}

    for user_id, group in positive_fit.groupby(
        "user_id",
        sort=True,
    ):
        fit_positive_history[str(user_id)] = set(
            group["restaurant_id"].astype(str)
        )

    universes: list[dict[str, object]] = []

    ordered = validation_df.sort_values(
        by=["user_id", "timestamp", "restaurant_id"],
        ascending=[True, True, True],
        kind="mergesort",
    )

    for row in ordered.itertuples(index=False):
        user_id = str(row.user_id)
        restaurant_id = str(row.restaurant_id)
        weight = float(row.interaction_weight)

        if weight <= 0:
            continue

        if restaurant_id not in active_set:
            continue

        seen = fit_positive_history.get(user_id, set())
        candidates = [
            candidate
            for candidate in active
            if candidate not in seen
        ]

        if restaurant_id not in candidates:
            raise ValueError(
                f"Validation item {restaurant_id} is missing from "
                f"the candidate universe for {user_id}"
            )

        universes.append({
            "user_id": user_id,
            "restaurant_id": restaurant_id,
            "candidates": candidates,
            "strong": weight >= RELEVANCE_THRESHOLD,
            "weight": weight,
        })

    return universes
