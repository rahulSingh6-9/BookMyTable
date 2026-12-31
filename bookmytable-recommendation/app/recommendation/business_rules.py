"""Grounded preference matching and deterministic fallback reasons."""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from app.core.text import normalize_key
from app.recommendation.feature_assembly import cuisine_matches, history_affinity, soft_matches
from app.recommendation.schemas import Preferences


def matched_preferences_for(
    card: Mapping[str, Any],
    prefs: Preferences,
    *,
    rag_score: float | None = None,
    history: Mapping[str, Any] | None = None,
) -> list[str]:
    """Only preferences actually supported by verified data are listed."""
    matched: list[str] = []

    if prefs.area and card.get("area") and normalize_key(str(card["area"])) == normalize_key(prefs.area):
        matched.append(f"Located in {card['area']}")
    elif prefs.city and card.get("city") and normalize_key(str(card["city"])) == normalize_key(prefs.city):
        matched.append(f"Located in {card['city']}")

    cuisines = cuisine_matches(card, prefs.cuisines)
    if cuisines:
        matched.append("Cuisine: " + ", ".join(cuisines[:3]))

    if prefs.budget and prefs.budget.max is not None and card.get("cost_for_two") is not None:
        try:
            cost = float(card["cost_for_two"])
            if cost <= float(prefs.budget.max):
                if prefs.budget.stated_max is not None and prefs.budget.scope == "total" and prefs.party_size:
                    matched.append(f"Fits about ₹{int(prefs.budget.stated_max):,} total for {prefs.party_size}")
                else:
                    matched.append(f"Within ₹{int(prefs.budget.max):,} for two")
        except (TypeError, ValueError):
            pass

    for term in soft_matches(card, prefs)[:4]:
        matched.append(f"Matches '{term}'")

    if history:
        _, notes = history_affinity(card, history)
        matched.extend(notes[:2])

    if not matched and card.get("city"):
        matched.append(f"Available in {card['city']}")
    return matched[:8]


def fallback_reason(card: Mapping[str, Any], prefs: Preferences, matched: Iterable[str] | None = None) -> str:
    """Grounded, deterministic recommendation reason from verified fields only."""
    name = str(card.get("name") or "This restaurant")
    bits: list[str] = []
    matched_list = list(matched or [])
    if matched_list:
        bits.append("Matches: " + "; ".join(matched_list[:3]))
    cuisines = card.get("cuisines") or []
    if cuisines:
        bits.append("Cuisines: " + ", ".join(cuisines[:3]))
    rating = float(card.get("average_rating") or 0.0)
    reviews = int(card.get("total_reviews") or 0)
    if reviews > 0 and rating > 0:
        bits.append(f"rated {rating:.1f}/5 by diners")
    locality = ", ".join([p for p in (card.get("area"), card.get("city")) if p])
    if locality:
        bits.append(f"in {locality}")
    if not bits:
        return f"{name} is an active restaurant on BookMyTable."
    return f"{name}: " + " · ".join(bits) + "."


__all__ = ["matched_preferences_for", "fallback_reason"]
