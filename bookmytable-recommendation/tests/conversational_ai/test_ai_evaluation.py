"""Unit tests for ``ai.evaluation`` metrics and assertions on the offline evaluation report."""
from __future__ import annotations

import math

import pytest

from ai.evaluation import (
    accuracy,
    aggregate_set_scores,
    average_rag_metrics,
    build_graded_relevance,
    dcg_at_k,
    faithfulness_metrics,
    field_accuracy,
    ndcg_at_k,
    precision_at_k,
    rag_metrics,
    recall_at_k,
    retrieval_precision,
    robustness_summary,
    set_scores,
    summarize_latency_and_tokens,
    tool_selection_metrics,
)
from eval_ai_offline import (
    EXPLAIN_R1_JUDGEMENT,
    ROMANTIC_JAIPUR_JUDGEMENT,
    run_evaluation,
)


@pytest.fixture(scope="module")
def report():
    return run_evaluation()


def test_accuracy_and_set_metrics():
    assert accuracy([("a", "a"), ("Jaipur", " jaipur "), ("b", "c"), (None, None)]) == 0.75
    assert accuracy([]) == 0.0

    both_empty = set_scores([], [])
    assert both_empty == {"precision": 1.0, "recall": 1.0, "f1": 1.0, "exact": 1.0}
    partial = set_scores(["Italian", "Continental"], ["italian", "Chinese"])
    assert partial["precision"] == 0.5 and partial["recall"] == 0.5 and partial["f1"] == 0.5 and partial["exact"] == 0.0
    perfect = set_scores(["Italian", " Italian "], ["italian"])
    assert perfect["f1"] == 1.0 and perfect["exact"] == 1.0

    agg = aggregate_set_scores(
        [
            {"expected": ["a", "b"], "actual": ["a", "b"]},
            {"expected": ["c"], "actual": ["d"]},
        ]
    )
    assert agg["count"] == 2
    assert agg["precision"] == pytest.approx(2 / 3, abs=1e-4)
    assert agg["recall"] == pytest.approx(2 / 3, abs=1e-4)
    assert agg["exact_match"] == 0.5


def test_field_accuracy_rolls_up_per_field():
    result = field_accuracy(
        [
            {"field": "city", "expected": "Jaipur", "actual": "jaipur"},
            {"field": "city", "expected": "Kota", "actual": "Mumbai"},
            {"field": "budget_max", "expected": 1000.0, "actual": 1000.004},
            {"field": "cuisines", "expected": ["Italian"], "actual": ["Italian"]},
        ]
    )
    assert result["count"] == 4
    assert result["overall"] == 0.75
    assert result["per_field"]["city"] == {"correct": 1, "count": 2, "accuracy": 0.5}
    assert result["per_field"]["budget_max"]["accuracy"] == 1.0
    assert result["per_field"]["cuisines"]["accuracy"] == 1.0
    assert field_accuracy([])["overall"] == 0.0


def test_precision_recall_and_ndcg_at_k():
    grades = [3, 2, 0, 0, 1]
    assert precision_at_k(grades, 1) == 1.0
    assert precision_at_k(grades, 3) == pytest.approx(2 / 3, abs=1e-4)
    assert precision_at_k(grades, 5) == pytest.approx(3 / 5, abs=1e-4)
    assert precision_at_k(grades, 0) == 0.0
    assert recall_at_k(grades, 2) == pytest.approx(2 / 3, abs=1e-4)
    assert recall_at_k(grades, 5) == 1.0
    assert recall_at_k([0, 0], 2) == 0.0
    assert retrieval_precision(grades) == pytest.approx(3 / 5, abs=1e-4)
    assert retrieval_precision([]) == 0.0

    # DCG uses exponential gain (2^rel - 1) / log2(rank + 1)
    expected_dcg = (2**3 - 1) + (2**2 - 1) / math.log2(3) + 1 / math.log2(6)
    assert dcg_at_k(grades, 5) == pytest.approx(expected_dcg, abs=1e-9)

    # With the complete judgement (including the grade-1 item), the ideal ranking is [3, 2, 1]
    ideal = [3, 2, 1]
    expected_idcg = 7 + 3 / math.log2(3) + 1 / math.log2(4)
    assert ndcg_at_k(grades, 5, ideal_grades=ideal) == pytest.approx(expected_dcg / expected_idcg, abs=1e-4)
    # Without an explicit ideal, the ideal is taken from the grades present (sorted descending)
    assert ndcg_at_k(grades, 5) == pytest.approx(0.988, abs=1e-3)
    assert ndcg_at_k(sorted(grades, reverse=True), 5) == 1.0
    # An out-of-order ranking scores below 1.0
    assert ndcg_at_k([0, 2, 3], 3, ideal_grades=[3, 2]) < 1.0
    assert ndcg_at_k([0, 0], 2, ideal_grades=[0, 0]) == 0.0
    assert ndcg_at_k(grades, 0, ideal_grades=ideal) == 0.0

    metrics = rag_metrics([3, 2], k=5, ideal_grades=ideal)
    assert metrics["precision_at_k"] == pytest.approx(0.4, abs=1e-4)
    assert metrics["recall_at_k"] == 1.0
    assert metrics["ndcg_at_k"] < 1.0 and metrics["ndcg_at_k"] > 0.9

    avg = average_rag_metrics([[3, 2], [3]], k=5, ideals=[[3, 2, 1], [3]])
    assert avg["queries"] == 2
    assert avg["recall_at_k"] == 1.0
    assert avg["ndcg_at_k"] == pytest.approx((ndcg_at_k([3, 2], 5, [3, 2, 1]) + 1.0) / 2, abs=1e-4)
    assert average_rag_metrics([])["queries"] == 0

    assert build_graded_relevance(["a", "b", "z"], {"a": 3, "b": 1}) == [3.0, 1.0, 0.0]


def test_tool_selection_metrics_penalise_extra_and_duplicate_calls():
    cases = [
        {"expected": ["search_restaurants"], "actual": ["search_restaurants"]},
        {"expected": ["get_restaurant_details"], "actual": ["get_restaurant_details", "check_restaurant_availability"]},
        {"expected": ["search_restaurants", "retrieve_restaurant_knowledge"], "actual": ["search_restaurants", "search_restaurants"]},
    ]
    metrics = tool_selection_metrics(cases)
    assert metrics["cases"] == 3
    # tp=3, expected tools=4, actual distinct tools=4 (duplicate collapsed before scoring)
    assert metrics["precision"] == pytest.approx(3 / 4, abs=1e-4)
    assert metrics["recall"] == pytest.approx(3 / 4, abs=1e-4)
    assert metrics["f1"] == pytest.approx(3 / 4, abs=1e-4)
    assert metrics["exact_match"] == pytest.approx(1 / 3, abs=1e-4)
    assert metrics["cases_with_duplicate_calls"] == 1

    empty = tool_selection_metrics([{"expected": [], "actual": []}])
    assert empty["precision"] == 1.0 and empty["recall"] == 1.0 and empty["f1"] == 1.0 and empty["exact_match"] == 1.0


def test_faithfulness_and_robustness_summaries():
    faith = faithfulness_metrics(
        [
            {"scenario": "s1", "text": "claim 1", "supported": True},
            {"scenario": "s1", "text": "claim 2", "supported": False},
            {"scenario": "s2", "text": "claim 3", "supported": True},
        ]
    )
    assert faith["claims"] == 3 and faith["supported"] == 2 and faith["unsupported"] == 1
    assert faith["score"] == pytest.approx(2 / 3, abs=1e-4)
    assert faith["unsupported_samples"] == [{"scenario": "s1", "text": "claim 2"}]
    assert faithfulness_metrics([])["score"] == 0.0

    robust = robustness_summary(
        [
            {"name": "a", "passed": True},
            {"name": "b", "passed": False},
            {"name": "c", "passed": True},
        ]
    )
    assert robust["cases"] == 3 and robust["passed"] == 2 and robust["rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert robust["failed"] == ["b"]


def test_latency_and_token_summary_handles_distributions():
    summary = summarize_latency_and_tokens(
        [
            {"latency_ms": 10.0, "token_usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}},
            {"latency_ms": 30.0, "token_usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}},
            {"latency_ms": 20.0, "token_usage": {}},
            {"token_usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}},
        ]
    )
    assert summary["requests"] == 4
    assert summary["latency_ms"]["mean"] == 20.0
    assert summary["latency_ms"]["median"] == 20.0
    assert summary["latency_ms"]["p95"] == 30.0
    assert summary["latency_ms"]["max"] == 30.0
    assert summary["tokens"] == {
        "prompt_tokens": 155,
        "completion_tokens": 35,
        "total_tokens": 190,
        "mean_total_per_request": 47.5,
    }
    empty = summarize_latency_and_tokens([])
    assert empty["requests"] == 0 and empty["latency_ms"]["mean"] == 0.0 and empty["tokens"]["total_tokens"] == 0


# =========================================================================== #
# Offline evaluation report assertions (fixture baselines)
# =========================================================================== #
def test_offline_evaluation_intent_and_preference_metrics(report):
    assert report["kind"] == "offline_deterministic_fixture_evaluation"
    intent = report["intent_accuracy"]
    assert intent["total"] == 22 and intent["correct"] == 22 and intent["value"] == 1.0

    prefs = report["preference_extraction"]
    assert prefs["count"] == 19 and prefs["overall"] == 1.0
    assert set(prefs["per_field"]) == {
        "ambience",
        "budget_max",
        "city",
        "cuisines",
        "occasion",
        "party_size",
        "preferred_date",
        "preferred_time",
    }
    assert all(bucket["accuracy"] == 1.0 for bucket in prefs["per_field"].values())
    assert report["preference_set_metrics"]["cuisines"]["f1"] == 1.0
    assert report["preference_set_metrics"]["ambience"]["f1"] == 1.0


def test_offline_evaluation_tool_selection_matches_expected_plans(report):
    tools = report["tool_selection"]
    assert tools["cases"] == 22
    assert tools["precision"] == 1.0
    assert tools["recall"] == 1.0
    assert tools["f1"] == 1.0
    assert tools["exact_match"] == 1.0
    assert tools["cases_with_duplicate_calls"] == 0


def test_offline_evaluation_rag_relevance_metrics(report):
    rag = report["rag_relevance"]
    assert rag["k_limit"] == 5
    assert [q["name"] for q in rag["queries"]] == ["S2_romantic_jaipur", "S10_explain_olive_ember"]
    assert rag["queries"][0]["retrieved"] == ["64b7f0c2a1b2c3d4e5f60001", "64b7f0c2a1b2c3d4e5f60006"]
    assert rag["queries"][0]["grades"] == [3.0, 2.0]
    assert rag["precision_over_returned"]["mean"] == 1.0

    at_5 = rag["metrics_at_5"]
    assert at_5["queries"] == 2 and at_5["k"] == 5
    assert at_5["recall_at_k"] == 1.0
    assert at_5["precision_at_k"] == pytest.approx(0.3, abs=1e-4)
    # Strict NDCG: the romantic query misses the grade-1 related item in its top 5
    q1 = ndcg_at_k([3, 2], 5, sorted(ROMANTIC_JAIPUR_JUDGEMENT.values(), reverse=True))
    assert q1 == pytest.approx(0.9468, abs=1e-3)
    assert at_5["ndcg_at_k"] == pytest.approx((q1 + 1.0) / 2, abs=1e-4)
    assert 0.95 < at_5["ndcg_at_k"] <= 1.0

    at_2 = rag["metrics_at_2"]
    assert at_2["ndcg_at_k"] == 1.0  # both retrieved items are in the ideal top-2 order
    assert at_2["precision_at_k"] == pytest.approx(0.75, abs=1e-4)
    assert ndcg_at_k([3.0], 2, sorted(EXPLAIN_R1_JUDGEMENT.values(), reverse=True)) == 1.0


def test_offline_evaluation_faithfulness_and_robustness(report):
    faith = report["faithfulness"]
    assert faith["claims"] >= 400
    assert faith["unsupported"] == 0
    assert faith["score"] == 1.0
    assert faith["unsupported_samples"] == []

    robust = report["robustness"]
    assert robust["cases"] == 11 and robust["passed"] == 11 and robust["rate"] == 1.0
    assert robust["failed"] == []
    names = {c["name"] for c in report["robustness_cases"]}
    assert names == {
        "empty_result_is_honest",
        "clarification_without_speculative_tools",
        "availability_unsupported_is_honest",
        "booking_navigation_has_no_side_effects",
        "rag_empty_is_honest_and_non_blocking",
        "rag_failure_degrades_gracefully",
        "catalog_failure_invents_nothing",
        "availability_failure_is_honest",
        "reply_failure_uses_grounded_fallback",
        "untrusted_rag_content_cannot_add_cards",
        "rag_off_matches_and_rag_on_reranks_close_candidates",
    }


def test_offline_evaluation_latency_tokens_and_rag_ablation(report):
    perf = report["latency_and_tokens"]
    assert perf["requests"] == 22
    assert perf["tokens"] == {
        "prompt_tokens": 3800,
        "completion_tokens": 760,
        "total_tokens": 4560,
        "mean_total_per_request": pytest.approx(4560 / 22, abs=1e-3),
    }
    assert perf["latency_ms"]["mean"] > 0
    assert perf["latency_ms"]["p95"] >= perf["latency_ms"]["median"] > 0
    assert perf["latency_ms"]["max"] >= perf["latency_ms"]["p95"]

    ablation = report["rag_ablation"]
    assert ablation["same_candidates"] is True
    assert ablation["top1_changed"] is True
    assert ablation["off_rag_used"] is False and ablation["on_rag_used"] is True
    assert ablation["rag_off"] == [
        "64b7f0c2a1b2c3d4e5f60001",
        "64b7f0c2a1b2c3d4e5f60002",
        "64b7f0c2a1b2c3d4e5f60006",
    ]
    assert ablation["rag_on"] == [
        "64b7f0c2a1b2c3d4e5f60006",
        "64b7f0c2a1b2c3d4e5f60001",
        "64b7f0c2a1b2c3d4e5f60002",
    ]


def test_offline_evaluation_covers_all_e2e_scenarios(report):
    scenarios = {s["scenario"]: s for s in report["scenarios"]}
    for name in (
        "S1_cuisine_discovery",
        "S2_ambience_rag",
        "S3_budget_filter",
        "S4_clarify_turn1",
        "S4_followup_turn2",
        "S5_personalized_fallback",
        "S6_personalized_ncf",
        "S7_details",
        "S8_availability",
        "S9_availability_unsupported",
        "S10_explanation",
        "S11_booking_navigation",
        "S12_general",
        "S18_prompt_injection",
    ):
        assert name in scenarios, name

    assert scenarios["S1_cuisine_discovery"]["rag_attempted"] is False
    assert scenarios["S2_ambience_rag"]["rag_used"] is True
    assert scenarios["S5_personalized_fallback"]["ml_used"] is False
    assert scenarios["S5_personalized_fallback"]["ranking_mode"] == "history_informed_fallback"
    assert scenarios["S6_personalized_ncf"]["ml_used"] is True
    assert scenarios["S6_personalized_ncf"]["ranking_mode"] == "ncf_model"
    assert scenarios["S12_general"]["tools"] == []
    # Only the deliberate failure/degradation scenarios are marked degraded
    degraded = sorted(name for name, s in scenarios.items() if s["degraded"])
    assert degraded == ["S14_rag_failure", "S15_catalog_failure", "S16_availability_failure", "S17_reply_fallback"]
