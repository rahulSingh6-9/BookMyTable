"""Deterministic ranking facade.

Gemini never assigns scores or chooses restaurant IDs. For personalised
requests the existing NCF model's scores order candidates when its vocabulary
matches; otherwise transparent structured signals order the verified database
candidates. Scores from the fallback are never presented as ML scores.
"""
from __future__ import annotations

from app.recommendation.business_rules import fallback_reason, matched_preferences_for
from app.recommendation.candidate_merger import (
    fallback_scores_for,
    rank_structured,
    rank_with_ml,
    structured_order_from_ml_result,
)
from app.recommendation.feature_assembly import (
    build_search_text,
    cuisine_matches,
    history_affinity,
    score_candidate,
    soft_matches,
)

__all__ = [
    "build_search_text",
    "cuisine_matches",
    "soft_matches",
    "history_affinity",
    "score_candidate",
    "matched_preferences_for",
    "fallback_reason",
    "rank_structured",
    "fallback_scores_for",
    "rank_with_ml",
    "structured_order_from_ml_result",
]
