"""Candidate merging/ordering for structured and ML-assisted recommendations."""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from app.recommendation.business_rules import fallback_reason, matched_preferences_for
from app.recommendation.feature_assembly import (
    _rag_scores_by_restaurant,
    history_affinity,
    score_candidate,
    soft_matches,
)
from app.recommendation.schemas import Preferences


def rank_structured(
    candidates: Iterable[Mapping[str, Any]],
    prefs: Preferences,
    *,
    retrieved_documents: Iterable[Mapping[str, Any]] | None = None,
    history: Mapping[str, Any] | None = None,
    max_results: int = 5,
) -> list[dict[str, Any]]:
    """Non-personalised deterministic ranking (no ML claim)."""
    rag_scores = _rag_scores_by_restaurant(retrieved_documents)
    ranked: list[dict[str, Any]] = []
    for raw in candidates or []:
        card = dict(raw)
        rid = str(card.get("restaurant_id") or "")
        rag_score = rag_scores.get(rid)
        score = score_candidate(card, prefs, rag_score=rag_score, history=history)
        matched = matched_preferences_for(card, prefs, rag_score=rag_score, history=history)
        card["_ranking_score"] = score
        card["_rag_score"] = rag_score
        card["_matched_preferences"] = matched
        card["_soft_matches"] = soft_matches(card, prefs)
        card["_fallback_reason"] = fallback_reason(card, prefs, matched)
        card["_recommendation_score"] = None
        card["_score_source"] = "structured_fallback"
        ranked.append(card)
    ranked.sort(
        key=lambda c: (
            -float(c.get("_ranking_score") or 0.0),
            -float(c.get("average_rating") or 0.0),
            -int(c.get("total_reviews") or 0),
            str(c.get("name") or "").casefold(),
        )
    )
    return ranked[: max(1, int(max_results))]


def fallback_scores_for(
    candidates: Iterable[Mapping[str, Any]],
    prefs: Preferences,
    *,
    retrieved_documents: Iterable[Mapping[str, Any]] | None = None,
    history: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    rag_scores = _rag_scores_by_restaurant(retrieved_documents)
    scores: dict[str, float] = {}
    for raw in candidates or []:
        rid = str(raw.get("restaurant_id") or "")
        if not rid:
            continue
        scores[rid] = score_candidate(raw, prefs, rag_score=rag_scores.get(rid), history=history)
    return scores


def rank_with_ml(
    candidates: Iterable[Mapping[str, Any]],
    prefs: Preferences,
    ml_result: Mapping[str, Any],
    *,
    retrieved_documents: Iterable[Mapping[str, Any]] | None = None,
    history: Mapping[str, Any] | None = None,
    max_results: int = 5,
) -> list[dict[str, Any]]:
    """Rank candidates using NCF scores when available, else fallback order."""
    rag_scores = _rag_scores_by_restaurant(retrieved_documents)
    ml_scores: Mapping[str, Any] = ml_result.get("scores") or {}
    ml_used = bool(ml_result.get("ml_used")) and bool(ml_scores)

    enriched: list[dict[str, Any]] = []
    for raw in candidates or []:
        card = dict(raw)
        rid = str(card.get("restaurant_id") or "")
        rag_score = rag_scores.get(rid)
        hist_score = history_affinity(card, history)[0] if history else 0.0
        structured = score_candidate(card, prefs, rag_score=rag_score, history=history)
        matched = matched_preferences_for(card, prefs, rag_score=rag_score, history=history)
        ml_score: float | None = None
        if ml_used and rid in ml_scores:
            try:
                ml_score = float(ml_scores[rid])
            except (TypeError, ValueError):
                ml_score = None
            if ml_score is not None:
                ml_score = max(0.0, min(1.0, ml_score))
        card["_ranking_score"] = ml_score if ml_score is not None else structured
        card["_ml_score"] = ml_score
        card["_fallback_score"] = structured
        card["_history_score"] = hist_score
        card["_rag_score"] = rag_score
        card["_matched_preferences"] = matched
        card["_soft_matches"] = soft_matches(card, prefs)
        card["_fallback_reason"] = fallback_reason(card, prefs, matched)
        card["_recommendation_score"] = ml_score
        card["_score_source"] = "ncf_model" if ml_score is not None else "structured_fallback"
        enriched.append(card)

    if ml_used:
        scored = [c for c in enriched if c.get("_ml_score") is not None]
        unscored = [c for c in enriched if c.get("_ml_score") is None]
        scored.sort(key=lambda c: (-float(c["_ml_score"]), str(c.get("restaurant_id") or "")))
        unscored.sort(
            key=lambda c: (
                -float(c.get("_fallback_score") or 0.0),
                -float(c.get("average_rating") or 0.0),
                str(c.get("name") or "").casefold(),
            )
        )
        ordered = scored + unscored
    else:
        ordered = sorted(
            enriched,
            key=lambda c: (
                -float(c.get("_fallback_score") or 0.0),
                -float(c.get("average_rating") or 0.0),
                -int(c.get("total_reviews") or 0),
                str(c.get("name") or "").casefold(),
            ),
        )
    return ordered[: max(1, int(max_results))]


def structured_order_from_ml_result(
    candidates: Iterable[Mapping[str, Any]],
    prefs: Preferences,
    ml_result: Mapping[str, Any],
    *,
    retrieved_documents: Iterable[Mapping[str, Any]] | None = None,
    history: Mapping[str, Any] | None = None,
    max_results: int = 5,
) -> list[dict[str, Any]]:
    return rank_with_ml(
        candidates,
        prefs,
        ml_result,
        retrieved_documents=retrieved_documents,
        history=history,
        max_results=max_results,
    )


__all__ = [
    "rank_structured",
    "fallback_scores_for",
    "rank_with_ml",
    "structured_order_from_ml_result",
]
