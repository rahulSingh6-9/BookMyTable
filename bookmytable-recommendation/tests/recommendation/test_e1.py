"""Unit tests for Phase 6.1 E1 (weighted positive labels).

Run from the project root:

    .\\venv\\Scripts\\python.exe -m unittest tests.test_e1 -v

The tests use tiny hand-built fixtures. They do not read the project test set
and they do not modify any protected baseline artifact.
"""

import inspect
import json
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F

BASE_DIR = Path(__file__).resolve().parents[2]

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ml.deep_learning.config import NCFConfig  # noqa: E402
from ml.deep_learning.dataset import (  # noqa: E402
    IDMapper,
    NCFDataset,
)
from ml.deep_learning.e1_experiment import (  # noqa: E402
    BEFORE_HASH_PATH,
    E1_SPECS,
    PROTECTED_RELATIVE_PATHS,
    WeightedNCFDataset,
    build_dataset_for_spec,
    build_e1_examples,
    build_sample_weights,
    build_weighted_dataset,
    c6_config,
    example_diagnostics,
    main_train,
    retrain_selected,
    run_e1_configuration,
    sha256_relative,
    train_one_epoch_weighted,
    weighted_bce_with_logits,
)
from ml.deep_learning.ncf_model import NCFModel  # noqa: E402
from ml.deep_learning.train_ncf import train_one_epoch  # noqa: E402

from torch import nn  # noqa: E402
from torch.utils.data import DataLoader  # noqa: E402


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
        "restaurant_id": ["R1", "R2", "R3", "R4", "R5", "R6"],
        "name": ["One", "Two", "Three", "Four", "Five", "Six"],
        "city": ["Pune"] * 3 + ["Delhi"] * 3,
        "cuisine": ["Indian"] * 6,
        "avg_cost_for_two": [400, 500, 600, 700, 800, 900],
        "rating": [4.0, 4.1, 4.2, 4.3, 4.4, 4.5],
        "is_active": [True, True, True, True, False, True],
    })


def make_train():
    return pd.DataFrame({
        "user_id": ["U1", "U1", "U2", "U3"],
        "restaurant_id": ["R1", "R2", "R3", "R4"],
        "timestamp": pd.to_datetime([
            "2026-01-01",
            "2026-01-02",
            "2026-01-01",
            "2026-01-01",
        ]),
        "interaction_weight": [5, 0, 1, 4],
    })


def tiny_config():
    return NCFConfig(
        config_id="TEST",
        gmf_dim=4,
        mlp_dim=4,
        mlp_layers=(8,),
        dropout=0.0,
        batch_size=4,
    )


# ==================================
# WEIGHTED BCE
# ==================================

class WeightedBCETests(unittest.TestCase):

    def test_all_ones_matches_plain_bce_mean(self):
        torch.manual_seed(11)
        logits = torch.randn(12)
        targets = torch.randint(0, 2, (12,)).float()
        ones = torch.ones(12)

        weighted = weighted_bce_with_logits(logits, targets, ones)
        plain = F.binary_cross_entropy_with_logits(logits, targets)

        torch.testing.assert_close(weighted, plain, rtol=1e-6, atol=1e-6)

    def test_manual_weighted_mean(self):
        logits = torch.tensor([1.0, -2.0, 0.5, 0.0])
        targets = torch.tensor([1.0, 0.0, 1.0, 0.0])
        weights = np.asarray([1.0, 1.0, 3.0, 1.0], dtype=float)

        per_example = F.binary_cross_entropy_with_logits(
            logits,
            targets,
            reduction="none",
        )
        weight_tensor = torch.as_tensor(weights, dtype=torch.float32)
        expected = (per_example * weight_tensor).sum() / (
            weight_tensor.sum()
        )

        actual = weighted_bce_with_logits(logits, targets, weights)

        torch.testing.assert_close(actual, expected)

    def test_targets_are_not_modified(self):
        targets = torch.tensor([1.0, 0.0])
        before = targets.clone()
        weighted_bce_with_logits(
            torch.tensor([0.2, -0.4]),
            targets,
            np.asarray([5.0, 1.0]),
        )
        torch.testing.assert_close(targets, before)

    def test_invalid_weights_rejected(self):
        logits = torch.zeros(3)
        targets = torch.zeros(3)
        with self.assertRaises(ValueError):
            weighted_bce_with_logits(
                logits,
                targets,
                np.asarray([1.0, 2.0]),
            )
        with self.assertRaises(ValueError):
            weighted_bce_with_logits(
                logits,
                targets,
                np.asarray([0.0, 0.0, 0.0]),
            )


# ==================================
# SAMPLE WEIGHTS
# ==================================

class SampleWeightTests(unittest.TestCase):

    def setUp(self):
        self.train = make_train()
        self.active = ["R1", "R2", "R3", "R4", "R6"]

    def test_k_values(self):
        for k, expected_strong in [(0, 1), (1, 2), (2, 3), (4, 5)]:
            examples, weights, strong_pairs = build_e1_examples(
                fit_source=self.train,
                all_train_df=self.train,
                active_ids=self.active,
                k=k,
                seed=42,
                num_negatives=1,
            )
            self.assertEqual(
                strong_pairs,
                {("U1", "R1"), ("U3", "R4")},
            )
            self.assertEqual(
                set(np.unique(weights)),
                {1.0} if k == 0 else {1.0, float(expected_strong)},
            )
            if k > 0:
                self.assertEqual(
                    int((weights == float(expected_strong)).sum()),
                    2,
                )
            else:
                self.assertTrue((weights == 1.0).all())

            for row, weight in zip(
                examples.itertuples(index=False),
                weights,
            ):
                if row.label == 0:
                    self.assertEqual(float(weight), 1.0)

    def test_identical_examples_across_k_with_fixed_seed(self):
        examples_a, weights_a, _ = build_e1_examples(
            self.train, self.train, self.active, 0, 42, 1,
        )
        examples_b, weights_b, _ = build_e1_examples(
            self.train, self.train, self.active, 4, 42, 1,
        )
        pd.testing.assert_frame_equal(examples_a, examples_b)
        self.assertFalse(np.array_equal(weights_a, weights_b))

    def test_strong_only_excludes_weak_and_warm_users(self):
        examples, weights, strong_pairs = build_e1_examples(
            fit_source=self.train,
            all_train_df=self.train,
            active_ids=self.active,
            k=0,
            seed=42,
            num_negatives=1,
            strong_only=True,
        )
        positives = examples[examples["label"] == 1]
        self.assertEqual(
            set(zip(positives["user_id"], positives["restaurant_id"])),
            {("U1", "R1"), ("U3", "R4")},
        )
        self.assertTrue((weights == 1.0).all())

        mapper = IDMapper.from_dataframes(
            make_users(),
            make_restaurants(),
        )
        diagnostics = example_diagnostics(
            examples,
            mapper,
            self.train,
            self.train,
            strong_pairs,
        )
        self.assertIn("U2", diagnostics["warm_users_without_any_example"])
        self.assertNotIn("U1", diagnostics["warm_users_without_any_example"])
        self.assertEqual(diagnostics["strong_positive_examples"], 2)

    def test_cold_users_are_never_in_examples(self):
        examples, _, _ = build_e1_examples(
            self.train, self.train, self.active, 1, 42, 1,
        )
        self.assertFalse(
            set(examples["user_id"].astype(str)) & {"U999"}
        )
        self.assertIn("U1", set(examples["user_id"].astype(str)))


# ==================================
# DATASET / EQUIVALENCE
# ==================================

class TrainingEquivalenceTests(unittest.TestCase):

    def test_dataset_validation(self):
        with self.assertRaises(ValueError):
            WeightedNCFDataset([0, 1], [0, 1], [1, 0], [1.0])
        with self.assertRaises(ValueError):
            WeightedNCFDataset([0], [0], [1], [-1.0])
        with self.assertRaises(ValueError):
            WeightedNCFDataset([], [], [], [])

        dataset = WeightedNCFDataset([0], [1], [1], [5.0])
        user, item, label, weight = dataset[0]
        self.assertEqual(int(user), 0)
        self.assertEqual(int(item), 1)
        self.assertEqual(float(label), 1.0)
        self.assertEqual(float(weight), 5.0)

    def test_dataset_factory_batch_arity(self):
        mapper = IDMapper.from_dataframes(
            make_users(),
            make_restaurants(),
        )
        examples = pd.DataFrame({
            "user_id": ["U1", "U2"],
            "restaurant_id": ["R1", "R3"],
            "label": [1, 0],
        })
        weights = np.asarray([3.0, 1.0])

        plain = build_dataset_for_spec(examples, weights, mapper, False)
        weighted = build_dataset_for_spec(examples, weights, mapper, True)

        self.assertIsInstance(plain, NCFDataset)
        self.assertIsInstance(weighted, WeightedNCFDataset)
        self.assertEqual(len(plain[0]), 3)
        self.assertEqual(len(weighted[0]), 4)
        self.assertEqual(float(weighted[0][3]), 3.0)

    def test_k0_matches_binary_control_loss_and_update(self):
        config = tiny_config()
        mapper = IDMapper.from_dataframes(
            make_users(),
            make_restaurants(),
        )
        examples = pd.DataFrame({
            "user_id": ["U1", "U2", "U3", "U1"],
            "restaurant_id": ["R1", "R3", "R4", "R2"],
            "label": [1, 0, 1, 0],
        })
        weights = np.ones(len(examples), dtype=float)

        plain_dataset = NCFDataset(
            [
                mapper.user_index(value)
                for value in examples["user_id"]
            ],
            [
                mapper.restaurant_index(value)
                for value in examples["restaurant_id"]
            ],
            examples["label"].tolist(),
        )
        weighted_dataset = build_weighted_dataset(
            examples,
            weights,
            mapper,
        )

        torch.manual_seed(7)
        model_plain = NCFModel(
            mapper.num_users,
            mapper.num_restaurants,
            config,
        )
        torch.manual_seed(7)
        model_weighted = NCFModel(
            mapper.num_users,
            mapper.num_restaurants,
            config,
        )

        generator = torch.Generator()
        generator.manual_seed(42)
        plain_loader = DataLoader(
            plain_dataset,
            batch_size=config.batch_size,
            shuffle=True,
            generator=generator,
        )
        generator = torch.Generator()
        generator.manual_seed(42)
        weighted_loader = DataLoader(
            weighted_dataset,
            batch_size=config.batch_size,
            shuffle=True,
            generator=generator,
        )

        optimizer_plain = torch.optim.Adam(
            model_plain.parameters(),
            lr=config.learning_rate,
        )
        optimizer_weighted = torch.optim.Adam(
            model_weighted.parameters(),
            lr=config.learning_rate,
        )

        loss_plain = train_one_epoch(
            model_plain,
            plain_loader,
            optimizer_plain,
            nn.BCEWithLogitsLoss(),
            torch.device("cpu"),
        )
        loss_weighted = train_one_epoch_weighted(
            model_weighted,
            weighted_loader,
            optimizer_weighted,
            torch.device("cpu"),
        )

        self.assertAlmostEqual(
            loss_plain,
            loss_weighted,
            places=6,
        )
        for key in model_plain.state_dict():
            torch.testing.assert_close(
                model_plain.state_dict()[key],
                model_weighted.state_dict()[key],
            )

    def test_weighted_training_reproducible_with_fixed_seed(self):
        config = tiny_config()
        mapper = IDMapper.from_dataframes(
            make_users(),
            make_restaurants(),
        )
        examples = pd.DataFrame({
            "user_id": ["U1", "U2", "U3", "U1"],
            "restaurant_id": ["R1", "R3", "R4", "R2"],
            "label": [1, 0, 1, 0],
        })
        weights = np.asarray([3.0, 1.0, 5.0, 1.0])

        losses = []
        final_states = []

        for _ in range(2):
            torch.manual_seed(7)
            dataset = build_weighted_dataset(examples, weights, mapper)
            model = NCFModel(
                mapper.num_users,
                mapper.num_restaurants,
                config,
            )
            generator = torch.Generator()
            generator.manual_seed(42)
            loader = DataLoader(
                dataset,
                batch_size=config.batch_size,
                shuffle=True,
                generator=generator,
            )
            optimizer = torch.optim.Adam(
                model.parameters(),
                lr=config.learning_rate,
            )
            losses.append(
                train_one_epoch_weighted(
                    model,
                    loader,
                    optimizer,
                    torch.device("cpu"),
                )
            )
            final_states.append({
                key: value.clone()
                for key, value in model.state_dict().items()
            })

        self.assertEqual(losses[0], losses[1])
        for key in final_states[0]:
            torch.testing.assert_close(
                final_states[0][key],
                final_states[1][key],
            )


# ==================================
# PROTOCOL / ARTIFACT GUARDS
# ==================================

class ProtocolTests(unittest.TestCase):

    def test_e1_specs_and_c6_architecture(self):
        ids = [spec["experiment_id"] for spec in E1_SPECS]
        self.assertEqual(
            ids,
            [
                "E1a_binary",
                "E1b_k0",
                "E1b_k1",
                "E1b_k2",
                "E1b_k4",
                "E1c_strong_only",
            ],
        )
        strong_only = next(
            spec for spec in E1_SPECS
            if spec["experiment_id"] == "E1c_strong_only"
        )
        self.assertFalse(strong_only["eligible_for_selection"])

        config = c6_config(42)
        self.assertEqual(config.config_id, "C6")
        self.assertEqual(config.gmf_dim, 8)
        self.assertEqual(config.mlp_dim, 16)
        self.assertEqual(config.mlp_layers, (32, 16))
        self.assertEqual(config.num_negatives, 8)
        self.assertEqual(config.seed, 42)

    def test_training_code_does_not_reference_test_file(self):
        for function in [
            build_e1_examples,
            run_e1_configuration,
            retrain_selected,
            main_train,
        ]:
            source = inspect.getsource(function)
            self.assertNotIn(
                "test_interactions",
                source,
                f"{function.__name__} references the test file",
            )
            self.assertNotIn("TEST_PATH", source)

    def test_baseline_artifacts_unchanged(self):
        with BEFORE_HASH_PATH.open("r", encoding="utf-8") as handle:
            before = json.load(handle)
        self.assertEqual(
            set(before),
            set(PROTECTED_RELATIVE_PATHS),
        )
        for relative_path in PROTECTED_RELATIVE_PATHS:
            self.assertEqual(
                sha256_relative(relative_path),
                before[relative_path],
                f"Protected artifact changed: {relative_path}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
