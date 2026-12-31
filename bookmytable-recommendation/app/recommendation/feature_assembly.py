"""Feature assembly and transparent candidate scoring signals.

All signals are derived from trusted restaurant fields, optional RAG evidence
and the authenticated user's own history. No LLM assigns scores.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from app.core.text import keyword_groups_for, normalize_key, text_matches_any
from app.recommendation.schemas import Preferences


def build_search_text(card: Mapping[str, Any]) -> str:
    parts: list[str] = [
        str(card.get("name") or ""),
        " ".join(card.get("cuisines") or []),
        " ".join(card.get("tags") or []),
        str(card.get("description") or ""),
        " ".join(card.get("popular_categories") or []),
        " ".join(card.get("featured_items") or []),
        str(card.get("city") or ""),
        str(card.get("area") or ""),
    ]
    return normalize_key(" ".join(parts))


def cuisine_matches(card: Mapping[str, Any], wanted: Iterable[str]) -> list[str]:
    available = [normalize_key(c) for c in (card.get("cuisines") or []) if c]
    matched: list[str] = []
    for cuisine in wanted or []:
        needle = normalize_key(cuisine)
        if not needle:
            continue
        for item in available:
            if needle == item or needle in item or item in needle:
                matched.append(cuisine)
                break
    return matched


def soft_matches(card: Mapping[str, Any], prefs: Preferences) -> list[str]:
    """Soft preference terms with actual keyword evidence in trusted text."""
    text = build_search_text(card)
    matched: list[str] = []
    for term in prefs.soft_terms():
        groups = keyword_groups_for([term])
        if any(text_matches_any(text, group) for group in groups):
            matched.append(term)
    return matched


def history_affinity(card: Mapping[str, Any], history: Mapping[str, Any] | None) -> tuple[float, list[str]]:
    """Transparent affinity signals from the user's own live history."""
    if not history:
        return 0.0, []
    score = 0.0
    notes: list[str] = []
    card_cuisines = {normalize_key(c) for c in (card.get("cuisines") or [])}
    top_cuisines = [c for c in (history.get("top_cuisines") or []) if c]
    overlap = [c for c in top_cuisines if normalize_key(c) in card_cuisines]
    if overlap:
        score += 0.12 * min(1.0, len(overlap) / 2.0)
        notes.append(f"Matches your interest in {overlap[0]}")
    rid = str(card.get("restaurant_id") or "")
    if rid and rid in set(history.get("booked_restaurant_ids") or []):
        score += 0.06
        notes.append("You've booked here before")
    elif rid and rid in set(history.get("favorite_restaurant_ids") or []):
        score += 0.06
        notes.append("Saved in your favorites")
    return min(score, 0.2), notes


def _rag_scores_by_restaurant(retrieved_documents: Iterable[Mapping[str, Any]] | None) -> dict[str, float]:
    best: dict[str, float] = {}
    for doc in retrieved_documents or []:
        rid = doc.get("restaurant_id")
        if not rid:
            continue
        try:
            score = float(doc.get("score") or 0.0)
        except (TypeError, ValueError):
            continue
        key = str(rid)
        if key not in best or score > best[key]:
            best[key] = score
    return best


def score_candidate(
    card: Mapping[str, Any],
    prefs: Preferences,
    *,
    rag_score: float | None = None,
    history: Mapping[str, Any] | None = None,
) -> float:
    rating = float(card.get("average_rating") or 0.0)
    reviews = int(card.get("total_reviews") or 0)
    quality = 0.30 * (max(0.0, min(5.0, rating)) / 5.0)
    popularity = 0.08 * min(1.0, math.log1p(max(0, reviews)) / math.log1p(200))

    score = quality + popularity
    if prefs.cuisines and cuisine_matches(card, prefs.cuisines):
        score += 0.18
    matched_soft = soft_matches(card, prefs)
    score += min(0.25, 0.07 * len(matched_soft))
    if rag_score is not None:
        # RAG similarity is only a small evidence boost, never a replacement ranker.
        normalized = max(0.0, min(1.0, (float(rag_score) - 0.75) / 0.25))
        score += 0.12 * normalized
    if prefs.budget and prefs.budget.max is not None and card.get("cost_for_two") is not None:
        try:
            if float(card["cost_for_two"]) <= float(prefs.budget.max):
                score += 0.04
        except (TypeError, ValueError):
            pass
    if card.get("is_featured"):
        score += 0.02
    if history:
        affinity, _ = history_affinity(card, history)
        score += affinity
    return round(max(0.0, min(1.0, score)), 6)


__all__ = [
    "build_search_text",
    "cuisine_matches",
    "soft_matches",
    "history_affinity",
    "score_candidate",
]
