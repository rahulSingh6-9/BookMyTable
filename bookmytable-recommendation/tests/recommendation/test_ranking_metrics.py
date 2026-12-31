"""
Unit tests for the shared ranking-evaluation utilities.

These tests use small hand-checkable examples. Run with:

    .\\venv\\Scripts\\python.exe tests\\test_ranking_metrics.py

or, if pytest is installed:

    .\\venv\\Scripts\\python.exe -m pytest tests -q
"""

import math
import sys
import unittest
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR / "ml" / "evaluation"))

from ranking_utils import (  # noqa: E402
    bootstrap_ci,
    bootstrap_paired_difference_ci,
    build_candidate_universe,
    build_ground_truth,
    build_strict_context_universe,
    calculate_metrics,
    get_positive_seen_ids,
    metric_self_test,
    recommendation_coverage,
    top_k_recommendations,
    validate_recommendation_list,
    verify_no_train_test_overlap,
    verify_temporal_order
)


def make_restaurants():
    return pd.DataFrame({
        "restaurant_id": ["R1", "R2", "R3", "R4", "R5", "R6"],
        "name": ["One", "Two", "Three", "Four", "Five", "Six"],
        "city": ["Pune", "Pune", "Pune", "Delhi", "Delhi", "Pune"],
        "cuisine": ["Indian"] * 6,
        "avg_cost_for_two": [500, 700, 900, 500, 700, 1500],
        "rating": [4.0, 4.2, 4.4, 4.1, 4.3, 3.9],
        "is_active": [True, True, True, True, True, False]
    })


def make_train():
    return pd.DataFrame({
        "user_id": ["U1", "U1", "U1", "U2"],
        "restaurant_id": ["R1", "R2", "R3", "R4"],
        "timestamp": pd.to_datetime([
            "2026-01-01",
            "2026-01-02",
            "2026-01-03",
            "2026-01-01"
        ]),
        "interaction_weight": [5, 3, 0, 4]
    })


def make_test():
    return pd.DataFrame({
        "user_id": ["U1", "U1", "U2", "U3"],
        "restaurant_id": ["R4", "R4", "R5", "R6"],
        "timestamp": pd.to_datetime([
            "2026-02-01",
            "2026-02-01",
            "2026-02-01",
            "2026-02-01"
        ]),
        "interaction_weight": [4, 5, 4, 5]
    })


class MetricTests(unittest.TestCase):

    def test_hand_checked_metrics(self):
        metrics = calculate_metrics(
            ["B", "A", "D", "C", "E"],
            {"A", "C"},
            k=5
        )

        expected_dcg = (
            1 / math.log2(3) +
            1 / math.log2(5)
        )
        expected_idcg = (
            1 / math.log2(2) +
            1 / math.log2(3)
        )

        self.assertTrue(math.isclose(metrics["precision"], 0.4))
        self.assertTrue(math.isclose(metrics["recall"], 1.0))
        self.assertTrue(math.isclose(metrics["hit_rate"], 1.0))
        self.assertTrue(math.isclose(
            metrics["ndcg"],
            expected_dcg / expected_idcg
        ))
        self.assertEqual(metrics["hits"], 2)

    def test_perfect_and_zero_hit(self):
        perfect = calculate_metrics(
            ["A", "B", "C", "D", "E"],
            {"A"},
            k=5
        )
        self.assertTrue(math.isclose(perfect["precision"], 0.2))
        self.assertTrue(math.isclose(perfect["recall"], 1.0))
        self.assertTrue(math.isclose(perfect["ndcg"], 1.0))

        no_hits = calculate_metrics(
            ["B", "C", "D", "E", "F"],
            {"A"},
            k=5
        )
        self.assertTrue(math.isclose(no_hits["precision"], 0.0))
        self.assertTrue(math.isclose(no_hits["recall"], 0.0))
        self.assertTrue(math.isclose(no_hits["hit_rate"], 0.0))
        self.assertTrue(math.isclose(no_hits["ndcg"], 0.0))

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(ValueError):
            calculate_metrics(
                ["A", "A", "B", "C", "D"],
                {"A"},
                k=5
            )

        with self.assertRaises(ValueError):
            calculate_metrics(
                ["A", "B"],
                {"A"},
                k=5
            )

        with self.assertRaises(ValueError):
            calculate_metrics(
                ["A", "B", "C", "D", "E"],
                set(),
                k=5
            )

    def test_metric_self_test(self):
        self.assertTrue(metric_self_test())


class GroundTruthTests(unittest.TestCase):

    def test_duplicates_collapse_to_max_weight(self):
        ground_truth, diagnostics = build_ground_truth(
            make_test(),
            make_restaurants(),
            relevance_threshold=4
        )

        self.assertEqual(ground_truth["U1"], {"R4"})
        self.assertEqual(ground_truth["U2"], {"R5"})
        self.assertNotIn("U3", ground_truth)

        self.assertEqual(diagnostics["unique_test_pairs"], 3)
        self.assertEqual(diagnostics["strong_pairs"], 3)
        self.assertEqual(diagnostics["active_strong_pairs"], 2)
        self.assertEqual(diagnostics["inactive_strong_pairs"], 1)
        self.assertEqual(diagnostics["active_strong_users"], 2)
        self.assertEqual(diagnostics["inactive_strong_users"], 1)

    def test_threshold_is_inclusive(self):
        ground_truth, _ = build_ground_truth(
            make_test(),
            make_restaurants(),
            relevance_threshold=5
        )

        self.assertEqual(ground_truth["U1"], {"R4"})
        self.assertNotIn("U2", ground_truth)


class CandidateUniverseTests(unittest.TestCase):

    def test_positive_seen_only(self):
        seen = get_positive_seen_ids(make_train(), "U1")

        self.assertEqual(seen, {"R1", "R2"})
        self.assertNotIn("R3", seen)

    def test_universe_excludes_positive_history_only(self):
        active_ids = {"R1", "R2", "R3", "R4", "R5"}

        universe = build_candidate_universe(
            "U1",
            active_ids,
            make_train()
        )

        self.assertEqual(universe, ["R3", "R4", "R5"])

    def test_strict_context_universe(self):
        restaurants = make_restaurants()

        universe = build_strict_context_universe(
            "U1",
            {
                "city": "Pune",
                "min_budget": 400,
                "max_budget": 1000
            },
            restaurants[restaurants["is_active"] == True],
            make_train()
        )

        # Pune active + budget 400-1000 minus positive history R1, R2
        self.assertEqual(universe, ["R3"])


class RankingTests(unittest.TestCase):

    def test_top_k_is_deterministic(self):
        scored = pd.DataFrame({
            "restaurant_id": ["R5", "R2", "R4", "R1", "R3"],
            "score": [0.5, 0.9, 0.5, 0.1, 0.5]
        })

        result = top_k_recommendations(scored, "score", 5)

        self.assertEqual(result, ["R2", "R3", "R4", "R5", "R1"])

    def test_top_k_rejects_non_finite_scores(self):
        scored = pd.DataFrame({
            "restaurant_id": ["R1", "R2"],
            "score": [0.5, float("nan")]
        })

        with self.assertRaises(ValueError):
            top_k_recommendations(scored, "score", 2)

    def test_recommendation_validation(self):
        active_ids = {"R1", "R2", "R3", "R4", "R5"}
        seen_ids = {"R1"}

        self.assertTrue(
            validate_recommendation_list(
                ["R2", "R3", "R4", "R5"],
                active_ids,
                seen_ids,
                k=4
            )
        )

        with self.assertRaises(ValueError):
            validate_recommendation_list(
                ["R2", "R2", "R3", "R4", "R5"],
                active_ids,
                seen_ids,
                k=5
            )

        with self.assertRaises(ValueError):
            validate_recommendation_list(
                ["R2", "R3", "R4", "R5", "R6"],
                active_ids,
                seen_ids,
                k=5
            )

        with self.assertRaises(ValueError):
            validate_recommendation_list(
                ["R1", "R2", "R3", "R4", "R5"],
                active_ids,
                seen_ids,
                k=5
            )

        with self.assertRaises(ValueError):
            validate_recommendation_list(
                ["R2", "R3"],
                active_ids,
                seen_ids,
                k=5
            )

    def test_recommendation_coverage(self):
        coverage = recommendation_coverage(
            [["R1", "R2"], ["R2", "R3"]],
            {"R1", "R2", "R3", "R4"}
        )

        self.assertTrue(math.isclose(coverage, 0.75))

        self.assertEqual(
            recommendation_coverage([], {"R1"}),
            0.0
        )


class LeakageTests(unittest.TestCase):

    def test_overlap_detected(self):
        train = make_train()
        test = make_test()
        test.loc[0, "restaurant_id"] = "R1"

        with self.assertRaises(ValueError):
            verify_no_train_test_overlap(train, test)

    def test_temporal_order_detected(self):
        train = make_train()
        test = make_test()
        test.loc[0, "timestamp"] = pd.Timestamp("2025-12-31")

        with self.assertRaises(ValueError):
            verify_temporal_order(train, test)

    def test_clean_split_passes(self):
        self.assertEqual(
            verify_no_train_test_overlap(
                make_train(),
                make_test()
            ),
            0
        )

        # Test timestamps must not be older than each user's train max.
        test = make_test()
        test.loc[test["user_id"] == "U2", "timestamp"] = (
            pd.Timestamp("2026-01-02")
        )

        self.assertEqual(
            verify_temporal_order(make_train(), test),
            0
        )


class BootstrapTests(unittest.TestCase):

    def test_ci_contains_mean(self):
        values = [0.0, 0.2, 0.4, 0.6, 1.0]

        low, high = bootstrap_ci(values, n_boot=500, seed=7)

        self.assertLessEqual(low, sum(values) / len(values))
        self.assertGreaterEqual(high, sum(values) / len(values))

    def test_paired_difference_ci(self):
        a = [1.0, 0.5, 0.25]
        b = [0.0, 0.5, 0.25]

        low, high = bootstrap_paired_difference_ci(
            a,
            b,
            n_boot=500,
            seed=7
        )

        self.assertLessEqual(low, 1.0 / 3.0)
        self.assertGreaterEqual(high, 1.0 / 3.0)

        with self.assertRaises(ValueError):
            bootstrap_paired_difference_ci(
                [1.0, 2.0],
                [1.0],
                n_boot=10
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
