"""Offline evaluation metrics for the BookMyTable AI restaurant assistant.

Pure, dependency-free metric helpers used by the offline evaluation harness
(``tests/eval_ai_offline.py``) and its assertions (``tests/test_ai_evaluation.py``).
The harness runs the *real* LangGraph workflow with deterministic fakes, so the
numbers describe workflow behaviour on fixed fixtures; they are not claims
about live Gemini or production traffic quality.
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Iterable, Sequence

__all__ = [
    "accuracy",
    "set_scores",
    "aggregate_set_scores",
    "field_accuracy",
    "precision_at_k",
    "recall_at_k",
    "retrieval_precision",
    "dcg_at_k",
    "ndcg_at_k",
    "rag_metrics",
    "average_rag_metrics",
    "tool_selection_metrics",
    "faithfulness_metrics",
    "robustness_summary",
    "summarize_latency_and_tokens",
    "rag_ablation_summary",
]


def _ratio(numerator: float, denominator: float) -> float:
    return float(numerator) / float(denominator) if denominator else 0.0


def _round(value: float, digits: int = 4) -> float:
    return round(float(value), digits)


def _norm(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.strip().lower().split())
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    return value


# --------------------------------------------------------------------------- #
# Classification / extraction metrics
# --------------------------------------------------------------------------- #
def accuracy(pairs: Sequence[tuple[Any, Any]]) -> float:
    """Exact-match accuracy over ``(expected, actual)`` pairs (0.0 for empty input)."""
    if not pairs:
        return 0.0
    hits = sum(1 for expected, actual in pairs if _norm(expected) == _norm(actual))
    return _round(_ratio(hits, len(pairs)))


def set_scores(expected: Iterable[str], actual: Iterable[str]) -> dict[str, float]:
    """Precision/recall/F1 between two string sets after case/whitespace folding."""
    exp = {" ".join(str(v).strip().lower().split()) for v in expected if str(v).strip()}
    act = {" ".join(str(v).strip().lower().split()) for v in actual if str(v).strip()}
    if not exp and not act:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0, "exact": 1.0}
    tp = len(exp & act)
    precision = _ratio(tp, len(act))
    recall = _ratio(tp, len(exp))
    f1 = _ratio(2 * precision * recall, precision + recall)
    return {
        "precision": _round(precision),
        "recall": _round(recall),
        "f1": _round(f1),
        "exact": 1.0 if exp == act else 0.0,
    }


def aggregate_set_scores(cases: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Micro-averaged precision/recall/F1 and exact-match rate over set cases."""
    tp = exp_total = act_total = 0
    exact = 0
    for case in cases:
        exp = {" ".join(str(v).strip().lower().split()) for v in case["expected"] if str(v).strip()}
        act = {" ".join(str(v).strip().lower().split()) for v in case["actual"] if str(v).strip()}
        tp += len(exp & act)
        exp_total += len(exp)
        act_total += len(act)
        if exp == act:
            exact += 1
    precision = _ratio(tp, act_total) if (exp_total or act_total) else 1.0
    recall = _ratio(tp, exp_total) if (exp_total or act_total) else 1.0
    f1 = _ratio(2 * precision * recall, precision + recall)
    return {
        "count": len(cases),
        "precision": _round(precision),
        "recall": _round(recall),
        "f1": _round(f1),
        "exact_match": _round(_ratio(exact, len(cases))),
    }


def field_accuracy(cases: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Per-field exact-match accuracy for structured preference extraction.

    Each case is ``{"field": str, "expected": Any, "actual": Any}``.
    """
    per_field: dict[str, dict[str, Any]] = {}
    total = 0
    hits = 0
    for case in cases:
        field = str(case["field"])
        ok = _norm(case.get("expected")) == _norm(case.get("actual"))
        bucket = per_field.setdefault(field, {"correct": 0, "count": 0})
        bucket["count"] += 1
        bucket["correct"] += int(ok)
        total += 1
        hits += int(ok)
    for bucket in per_field.values():
        bucket["accuracy"] = _round(_ratio(bucket["correct"], bucket["count"]))
    return {
        "overall": _round(_ratio(hits, total)),
        "count": total,
        "per_field": dict(sorted(per_field.items())),
    }


# --------------------------------------------------------------------------- #
# Ranking / RAG relevance metrics
# --------------------------------------------------------------------------- #
def precision_at_k(grades: Sequence[float], k: int) -> float:
    """Fraction of the top ``k`` slots occupied by relevant (grade > 0) items."""
    if k <= 0:
        return 0.0
    top = list(grades)[:k]
    return _round(_ratio(sum(1 for g in top if g > 0), k))


def recall_at_k(grades: Sequence[float], k: int) -> float:
    relevant = sum(1 for g in grades if g > 0)
    if relevant == 0 or k <= 0:
        return 0.0
    return _round(_ratio(sum(1 for g in grades[:k] if g > 0), relevant))


def retrieval_precision(grades: Sequence[float]) -> float:
    """Share of actually returned items that are relevant (no empty-slot penalty)."""
    items = list(grades)
    if not items:
        return 0.0
    return _round(_ratio(sum(1 for g in items if g > 0), len(items)))


def dcg_at_k(grades: Sequence[float], k: int) -> float:
    """Discounted cumulative gain with exponential gain ``2**grade - 1``."""
    if k <= 0:
        return 0.0
    total = 0.0
    for index, grade in enumerate(list(grades)[:k]):
        if grade > 0:
            total += (2.0 ** float(grade) - 1.0) / math.log2(index + 2.0)
    return total


def ndcg_at_k(grades: Sequence[float], k: int, ideal_grades: Sequence[float] | None = None) -> float:
    """NDCG@K for a ranked graded list.

    ``ideal_grades`` optionally supplies the complete relevance judgement for
    the query (including relevant items that were *not* retrieved); otherwise
    the ideal ranking is taken from the grades present in ``grades``.
    """
    ideal = sorted((float(g) for g in (ideal_grades if ideal_grades is not None else grades)), reverse=True)
    idcg = dcg_at_k(ideal, k)
    if idcg <= 0:
        return 0.0
    return _round(dcg_at_k(grades, k) / idcg)


def rag_metrics(grades: Sequence[float], k: int = 5, ideal_grades: Sequence[float] | None = None) -> dict[str, float]:
    return {
        "precision_at_k": precision_at_k(grades, k),
        "recall_at_k": recall_at_k(grades, k),
        "ndcg_at_k": ndcg_at_k(grades, k, ideal_grades),
    }


def average_rag_metrics(
    rankings: Sequence[Sequence[float]],
    k: int = 5,
    ideals: Sequence[Sequence[float]] | None = None,
) -> dict[str, Any]:
    """Average Precision@K / Recall@K / NDCG@K over graded rankings.

    ``ideals`` (optional, same length as ``rankings``) supplies the full
    relevance judgement per query for a stricter NDCG ideal.
    """
    if not rankings:
        return {"queries": 0, "k": k, "precision_at_k": 0.0, "recall_at_k": 0.0, "ndcg_at_k": 0.0}
    per_query = [
        rag_metrics(grades, k=k, ideal_grades=ideals[i] if ideals is not None else None)
        for i, grades in enumerate(rankings)
    ]
    return {
        "queries": len(per_query),
        "k": k,
        "precision_at_k": _round(statistics.fmean(m["precision_at_k"] for m in per_query)),
        "recall_at_k": _round(statistics.fmean(m["recall_at_k"] for m in per_query)),
        "ndcg_at_k": _round(statistics.fmean(m["ndcg_at_k"] for m in per_query)),
        "per_query": per_query,
    }


def build_graded_relevance(retrieved_ids: Sequence[str], relevant_grades: dict[str, float]) -> list[float]:
    """Map a ranked list of retrieved restaurant ids to graded relevance values."""
    return [float(relevant_grades.get(str(rid), 0.0)) for rid in retrieved_ids]


# --------------------------------------------------------------------------- #
# Tool selection metrics
# --------------------------------------------------------------------------- #
def tool_selection_metrics(cases: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Tool-selection quality.

    ``cases`` items: ``{"expected": [tool, ...], "actual": [tool, ...]}``.
    Micro precision/recall/F1 are computed over deduplicated tool sets; the
    exact-match rate requires the exact same tool set and no duplicate calls.
    """
    tp = exp_total = act_total = 0
    exact = 0
    duplicates = 0
    for case in cases:
        exp = {str(t) for t in case.get("expected") or []}
        actual_list = [str(t) for t in case.get("actual") or []]
        act = set(actual_list)
        if len(actual_list) != len(act):
            duplicates += 1
        tp += len(exp & act)
        exp_total += len(exp)
        act_total += len(act)
        if exp == act and len(actual_list) == len(act):
            exact += 1
    if exp_total == 0 and act_total == 0:
        precision = recall = f1 = 1.0
    else:
        precision = _ratio(tp, act_total)
        recall = _ratio(tp, exp_total)
        f1 = _ratio(2 * precision * recall, precision + recall)
    return {
        "cases": len(cases),
        "precision": _round(precision),
        "recall": _round(recall),
        "f1": _round(f1),
        "exact_match": _round(_ratio(exact, len(cases))),
        "cases_with_duplicate_calls": duplicates,
    }


# --------------------------------------------------------------------------- #
# Faithfulness, robustness, latency/tokens, RAG ablation
# --------------------------------------------------------------------------- #
def faithfulness_metrics(claims: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate claim-level groundedness.

    Each claim: ``{"text": str, "supported": bool, "scenario": str}``.
    """
    total = len(claims)
    supported = sum(1 for c in claims if c.get("supported"))
    unsupported = [
        {"scenario": c.get("scenario"), "text": c.get("text")}
        for c in claims
        if not c.get("supported")
    ]
    return {
        "claims": total,
        "supported": supported,
        "unsupported": len(unsupported),
        "score": _round(_ratio(supported, total)) if total else 0.0,
        "unsupported_samples": unsupported[:10],
    }


def robustness_summary(cases: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Pass rate for graceful-degradation cases: ``{"name", "passed", ...}``."""
    total = len(cases)
    passed = sum(1 for c in cases if c.get("passed"))
    return {
        "cases": total,
        "passed": passed,
        "rate": _round(_ratio(passed, total)),
        "failed": [c.get("name") for c in cases if not c.get("passed")],
    }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil((pct / 100.0) * len(ordered)))
    return float(ordered[min(rank, len(ordered)) - 1])


def summarize_latency_and_tokens(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Latency (ms) distribution and token usage totals over workflow records."""
    latencies = [float(r.get("latency_ms") or 0.0) for r in records if r.get("latency_ms") is not None]
    prompt = sum(int((r.get("token_usage") or {}).get("prompt_tokens") or 0) for r in records)
    completion = sum(int((r.get("token_usage") or {}).get("completion_tokens") or 0) for r in records)
    total_tokens = sum(int((r.get("token_usage") or {}).get("total_tokens") or 0) for r in records)
    count = len(records)
    return {
        "requests": count,
        "latency_ms": {
            "mean": _round(statistics.fmean(latencies)) if latencies else 0.0,
            "median": _round(statistics.median(latencies)) if latencies else 0.0,
            "p95": _round(_percentile(latencies, 95)) if latencies else 0.0,
            "max": _round(max(latencies)) if latencies else 0.0,
        },
        "tokens": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total_tokens,
            "mean_total_per_request": _round(_ratio(total_tokens, count)) if count else 0.0,
        },
    }


def rag_ablation_summary(off_ids: Sequence[str], on_ids: Sequence[str]) -> dict[str, Any]:
    """Compare ranked restaurant ids for the same request with RAG off vs on."""
    off = [str(v) for v in off_ids]
    on = [str(v) for v in on_ids]
    moved = [rid for rid in on if rid in off and on.index(rid) != off.index(rid)]
    return {
        "rag_off": off,
        "rag_on": on,
        "same_candidates": set(off) == set(on),
        "top1_changed": bool(off and on and off[0] != on[0]),
        "positions_changed": moved,
        "top1_gain": 1 if (on and off and on[0] != off[0]) else 0,
    }
