"""Unit tests for the Phase 6 NCF implementation.

Run from the project root:

    .\\venv\\Scripts\\python.exe -m unittest tests.test_ncf -v

The tests use small hand-built fixtures. They do not read the project test
set and do not depend on a trained production checkpoint.
"""

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import torch

BASE_DIR = Path(__file__).resolve().parents[2]

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ml.deep_learning.config import NCFConfig  # noqa: E402
from ml.deep_learning.dataset import (  # noqa: E402
    IDMapper,
    NCFDataset,
    build_dataset_from_examples,
    split_train_validation,
)
from ml.deep_learning.inference import (  # noqa: E402
    CheckpointDataMismatchError,
    ColdStartUserError,
    InactiveRestaurantError,
    NCFRecommender,
    SeenItemError,
    UnknownRestaurantError,
    UnknownUserError,
)
from ml.deep_learning.ncf_model import (  # noqa: E402
    NCFModel,
    load_checkpoint,
    model_state_dict_equal,
    save_checkpoint,
)
from ml.deep_learning.negative_sampling import (  # noqa: E402
    build_negative_pools,
    build_validation_universes,
    sample_training_examples,
)


# ==================================
# FIXTURES
# ==================================

def make_users():
    return pd.DataFrame({
        "user_id": ["U1", "U2", "U3"],
        "city": ["Pune", "Pune", "Delhi"],
        "preferred_cuisine": ["Indian", "Italian", "Indian"],
        "min_budget": [200, 300, 400],
        "max_budget": [800, 900, 1000],
    })


def make_restaurants():
    return pd.DataFrame({
        "restaurant_id": [
            "R1", "R2", "R3", "R4", "R5", "R6",
        ],
        "name": [
            "One", "Two", "Three", "Four", "Five", "Six",
        ],
        "city": ["Pune"] * 3 + ["Delhi"] * 3,
        "cuisine": ["Indian"] * 6,
        "avg_cost_for_two": [400, 500, 600, 700, 800, 900],
        "rating": [4.0, 4.1, 4.2, 4.3, 4.4, 4.5],
        "is_active": [True, True, True, True, False, True],
    })


def make_train():
    return pd.DataFrame({
        "user_id": [
            "U1", "U1", "U1", "U2",
        ],
        "restaurant_id": ["R1", "R2", "R3", "R4"],
        "timestamp": pd.to_datetime([
            "2026-01-01",
            "2026-01-02",
            "2026-01-03",
            "2026-01-01",
        ]),
        "interaction_weight": [5, 0, 1, 4],
    })


def make_small_model(
    config=None,
    mapper=None,
):
    config = config or NCFConfig(
        config_id="TEST",
        gmf_dim=4,
        mlp_dim=4,
        mlp_layers=(8,),
        dropout=0.0,
    )
    mapper = mapper or IDMapper(
        user_ids=["U1", "U2", "U3"],
        restaurant_ids=[
            "R1", "R2", "R3", "R4", "R5", "R6",
        ],
    )

    torch.manual_seed(7)
    model = NCFModel(
        mapper.num_users,
        mapper.num_restaurants,
        config,
    )
    model.eval()

    return model, config, mapper


# ==================================
# ID MAPPING
# ==================================

class IDMapperTests(unittest.TestCase):

    def test_sorted_mapping_and_roundtrip(self):
        mapper = IDMapper.from_dataframes(
            make_users(),
            make_restaurants(),
        )

        self.assertEqual(mapper.user_ids, ["U1", "U2", "U3"])
        self.assertEqual(
            mapper.restaurant_ids,
            ["R1", "R2", "R3", "R4", "R5", "R6"],
        )
        self.assertEqual(mapper.user_index("U2"), 1)
        self.assertEqual(mapper.restaurant_index("R6"), 5)

        restored = IDMapper.from_metadata(
            mapper.to_metadata()
        )

        self.assertEqual(restored.user_ids, mapper.user_ids)
        self.assertEqual(
            restored.restaurant_ids,
            mapper.restaurant_ids,
        )

    def test_unknown_id_and_duplicates(self):
        mapper = IDMapper(
            user_ids=["U1"],
            restaurant_ids=["R1"],
        )

        with self.assertRaises(KeyError):
            mapper.user_index("U9")

        with self.assertRaises(KeyError):
            mapper.restaurant_index("R9")

        with self.assertRaises(ValueError):
            IDMapper(
                user_ids=["U1", "U1"],
                restaurant_ids=["R1"],
            )


# ==================================
# SPLIT
# ==================================

class SplitTests(unittest.TestCase):

    def test_leave_latest_out_only_for_users_with_two_rows(self):
        fit, validation = split_train_validation(make_train())

        self.assertEqual(len(fit), 3)
        self.assertEqual(len(validation), 1)

        self.assertEqual(
            set(zip(
                fit["user_id"],
                fit["restaurant_id"],
            )),
            {("U1", "R1"), ("U1", "R2"), ("U2", "R4")},
        )
        self.assertEqual(
            set(zip(
                validation["user_id"],
                validation["restaurant_id"],
            )),
            {("U1", "R3")},
        )

        # U2 has one row and stays in fit.
        self.assertIn("U2", set(fit["user_id"]))

    def test_split_is_deterministic_on_timestamp_ties(self):
        train = pd.DataFrame({
            "user_id": ["U1", "U1"],
            "restaurant_id": ["R2", "R1"],
            "timestamp": pd.to_datetime([
                "2026-01-01",
                "2026-01-01",
            ]),
            "interaction_weight": [1, 1],
        })

        fit, validation = split_train_validation(train)

        # Ties are broken by restaurant_id ascending, so R2 is latest.
        self.assertEqual(
            validation["restaurant_id"].tolist(),
            ["R2"],
        )
        self.assertEqual(
            fit["restaurant_id"].tolist(),
            ["R1"],
        )


# ==================================
# NEGATIVE SAMPLING
# ==================================

class NegativeSamplingTests(unittest.TestCase):

    def test_pool_excludes_all_history_and_inactive_items(self):
        train = make_train()
        active_ids = ["R1", "R2", "R3", "R4", "R6"]

        pools = build_negative_pools(train, active_ids)

        # U1 history includes R2 even though its weight is zero.
        self.assertEqual(pools["U1"], ["R4", "R6"])
        self.assertNotIn("R5", pools["U1"])

        # U2 history is R4.
        self.assertEqual(
            pools["U2"],
            ["R1", "R2", "R3", "R6"],
        )

    def test_sampling_counts_and_no_negative_from_history(self):
        train = make_train()
        active_ids = ["R1", "R2", "R3", "R4", "R6"]
        fit, _ = split_train_validation(train)

        examples = sample_training_examples(
            fit_df=fit,
            all_train_df=train,
            active_restaurant_ids=active_ids,
            num_negatives=1,
            seed=42,
        )

        # Fit positives: U1/R1, U2/R4.
        self.assertEqual(int(examples["label"].sum()), 2)
        self.assertEqual(len(examples), 4)

        negatives = examples[examples["label"] == 0]

        for row in negatives.itertuples(index=False):
            history = set(
                train.loc[
                    train["user_id"] == row.user_id,
                    "restaurant_id",
                ]
            )
            self.assertNotIn(row.restaurant_id, history)
            self.assertIn(row.restaurant_id, active_ids)

    def test_too_many_negatives_rejected(self):
        train = make_train()
        fit, _ = split_train_validation(train)

        with self.assertRaises(ValueError):
            sample_training_examples(
                fit_df=fit,
                all_train_df=train,
                active_restaurant_ids=[
                    "R1", "R2", "R3", "R4", "R6",
                ],
                num_negatives=3,
                seed=42,
            )

    def test_validation_universes_skip_inactive_and_zero(self):
        validation = pd.DataFrame({
            "user_id": ["U1", "U2", "U3"],
            "restaurant_id": ["R4", "R5", "R6"],
            "timestamp": pd.to_datetime([
                "2026-02-01",
                "2026-02-01",
                "2026-02-01",
            ]),
            "interaction_weight": [4, 5, 0],
        })
        fit = make_train()

        universes = build_validation_universes(
            validation,
            fit,
            ["R1", "R2", "R3", "R4", "R6"],
        )

        self.assertEqual(len(universes), 1)
        self.assertEqual(universes[0]["user_id"], "U1")
        self.assertEqual(universes[0]["restaurant_id"], "R4")
        self.assertTrue(universes[0]["strong"])
        self.assertNotIn("R1", universes[0]["candidates"])
        self.assertIn("R4", universes[0]["candidates"])

    def test_weak_validation_label_is_not_strong(self):
        validation = pd.DataFrame({
            "user_id": ["U1"],
            "restaurant_id": ["R4"],
            "timestamp": pd.to_datetime(["2026-02-01"]),
            "interaction_weight": [2],
        })

        universes = build_validation_universes(
            validation,
            make_train(),
            ["R1", "R2", "R3", "R4", "R6"],
        )

        self.assertEqual(len(universes), 1)
        self.assertFalse(universes[0]["strong"])


# ==================================
# DATASET
# ==================================

class DatasetTests(unittest.TestCase):

    def test_dataset_shapes_and_types(self):
        dataset = NCFDataset(
            user_indices=[0, 1],
            item_indices=[2, 3],
            labels=[1, 0],
        )

        self.assertEqual(len(dataset), 2)

        user, item, label = dataset[0]

        self.assertEqual(user.dtype, torch.long)
        self.assertEqual(item.dtype, torch.long)
        self.assertEqual(label.dtype, torch.float32)
        self.assertEqual(float(label), 1.0)

    def test_invalid_dataset_rejected(self):
        with self.assertRaises(ValueError):
            NCFDataset([0], [0], [2])

        with self.assertRaises(ValueError):
            NCFDataset([], [], [])

        with self.assertRaises(ValueError):
            NCFDataset([0, 1], [0], [1, 0])

    def test_examples_map_to_indices(self):
        mapper = IDMapper.from_dataframes(
            make_users(),
            make_restaurants(),
        )
        examples = pd.DataFrame({
            "user_id": ["U1", "U2"],
            "restaurant_id": ["R1", "R6"],
            "label": [1, 0],
        })

        dataset = build_dataset_from_examples(
            examples,
            mapper,
        )

        self.assertEqual(int(dataset[0][0]), 0)
        self.assertEqual(int(dataset[0][1]), 0)
        self.assertEqual(int(dataset[1][0]), 1)
        self.assertEqual(int(dataset[1][1]), 5)


# ==================================
# MODEL + CHECKPOINT
# ==================================

class ModelTests(unittest.TestCase):

    def test_forward_shapes_and_probabilities(self):
        model, config, mapper = make_small_model()

        users = torch.tensor([0, 1, 2])
        items = torch.tensor([2, 3, 4])

        logits = model(users, items)
        probabilities = model.predict_proba(users, items)

        self.assertEqual(tuple(logits.shape), (3,))
        self.assertEqual(tuple(probabilities.shape), (3,))
        self.assertTrue(torch.isfinite(logits).all())
        self.assertTrue(
            ((probabilities > 0) & (probabilities < 1)).all()
        )
        self.assertGreater(model.count_parameters(), 0)

    def test_mismatched_shapes_rejected(self):
        model, _, _ = make_small_model()

        with self.assertRaises(ValueError):
            model(
                torch.tensor([0, 1]),
                torch.tensor([0]),
            )

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            NCFConfig(dropout=1.0)

        with self.assertRaises(ValueError):
            NCFConfig(num_negatives=0)

        config = NCFConfig(mlp_layers=[8, 4])
        self.assertEqual(config.mlp_layers, (8, 4))

    def test_checkpoint_roundtrip(self):
        model, config, mapper = make_small_model()

        users = torch.tensor([0, 1, 2])
        items = torch.tensor([1, 2, 3])
        expected = model.predict_proba(users, items)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.pt"

            save_checkpoint(
                path,
                model,
                config,
                mapper.user_ids,
                mapper.restaurant_ids,
                {"note": "test"},
            )

            loaded, loaded_config, payload = load_checkpoint(path)

        self.assertTrue(model_state_dict_equal(
            model.state_dict(),
            loaded.state_dict(),
        ))
        self.assertEqual(
            loaded_config.config_id,
            config.config_id,
        )
        self.assertEqual(
            payload["metadata"],
            {"note": "test"},
        )
        torch.testing.assert_close(
            expected,
            loaded.predict_proba(users, items),
        )

    def test_bad_checkpoint_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.pt"
            torch.save({"unexpected": 1}, path)

            with self.assertRaises(ValueError):
                load_checkpoint(path)


# ==================================
# INFERENCE
# ==================================

class InferenceTests(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

        make_users().to_csv(
            self.root / "users.csv",
            index=False,
        )
        make_restaurants().to_csv(
            self.root / "restaurants.csv",
            index=False,
        )
        make_train().to_csv(
            self.root / "train_interactions.csv",
            index=False,
        )

        self.checkpoint_path = self.root / "ncf_best.pt"

        model, config, mapper = make_small_model()

        save_checkpoint(
            self.checkpoint_path,
            model,
            config,
            mapper.user_ids,
            mapper.restaurant_ids,
            {},
        )

        self.recommender = NCFRecommender(
            checkpoint_path=self.checkpoint_path,
            users_path=self.root / "users.csv",
            restaurants_path=self.root / "restaurants.csv",
            train_path=self.root / "train_interactions.csv",
            device="cpu",
        )

    def tearDown(self):
        self.directory.cleanup()

    def test_recommendation_excludes_seen_and_inactive(self):
        result = self.recommender.recommend("U1", top_n=2)

        self.assertEqual(len(result), 2)
        self.assertEqual(result["rank"].tolist(), [1, 2])
        self.assertNotIn("R1", result["restaurant_id"].tolist())
        self.assertNotIn("R5", result["restaurant_id"].tolist())
        self.assertTrue(result["ncf_score"].between(0, 1).all())
        self.assertEqual(len(set(result["restaurant_id"])), 2)

    def test_score_returns_all_eligible(self):
        scored = self.recommender.score("U1")

        self.assertEqual(
            set(scored["restaurant_id"]),
            {"R2", "R4", "R6"},
        )
        self.assertTrue(
            scored["ncf_score"].is_monotonic_decreasing
        )

    def test_explicit_candidates(self):
        result = self.recommender.recommend(
            "U1",
            top_n=5,
            restaurant_ids=["R4"],
        )

        self.assertEqual(
            result["restaurant_id"].tolist(),
            ["R4"],
        )

    def test_unknown_user(self):
        with self.assertRaises(UnknownUserError):
            self.recommender.recommend("U999")

    def test_cold_start_user(self):
        with self.assertRaises(ColdStartUserError):
            self.recommender.recommend("U3")

    def test_unknown_restaurant(self):
        with self.assertRaises(UnknownRestaurantError):
            self.recommender.recommend(
                "U1",
                restaurant_ids=["R999"],
            )

    def test_inactive_restaurant(self):
        with self.assertRaises(InactiveRestaurantError):
            self.recommender.recommend(
                "U1",
                restaurant_ids=["R5"],
            )

    def test_seen_restaurant(self):
        with self.assertRaises(SeenItemError):
            self.recommender.recommend(
                "U1",
                restaurant_ids=["R1"],
            )

    def test_zero_weight_item_is_not_treated_as_seen(self):
        # R2 is in U1's training history with weight 0. Weight 0 is not a
        # positive interaction, so it may still be recommended.
        result = self.recommender.recommend(
            "U1",
            restaurant_ids=["R2"],
        )

        self.assertEqual(
            result["restaurant_id"].tolist(),
            ["R2"],
        )

    def test_invalid_top_n(self):
        with self.assertRaises(ValueError):
            self.recommender.recommend("U1", top_n=0)

    def test_vocabulary_mismatch(self):
        users = make_users()
        users.loc[len(users)] = [
            "U4", "Pune", "Indian", 200, 800,
        ]
        users.to_csv(
            self.root / "extra_users.csv",
            index=False,
        )

        with self.assertRaises(CheckpointDataMismatchError):
            NCFRecommender(
                checkpoint_path=self.checkpoint_path,
                users_path=self.root / "extra_users.csv",
                restaurants_path=self.root / "restaurants.csv",
                train_path=self.root / "train_interactions.csv",
                device="cpu",
            )

    def test_train_hash_mismatch(self):
        # Rebuild a checkpoint with a deliberately wrong fingerprint.
        model, config, mapper = make_small_model()
        save_checkpoint(
            self.checkpoint_path,
            model,
            config,
            mapper.user_ids,
            mapper.restaurant_ids,
            {"train_csv_sha256": "not-the-real-hash"},
        )

        with self.assertRaises(CheckpointDataMismatchError):
            NCFRecommender(
                checkpoint_path=self.checkpoint_path,
                users_path=self.root / "users.csv",
                restaurants_path=self.root / "restaurants.csv",
                train_path=self.root / "train_interactions.csv",
                device="cpu",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
