"""Preference merging, validation and clarification rules.

Deterministic logic only: Gemini proposes structured updates, these rules
decide how they merge with prior turns, what counts as a hard constraint and
when a concise clarification is genuinely required.
"""
from __future__ import annotations

from typing import Any

from app.core.text import clean_text, dedupe_ci, normalize_key
from app.recommendation.schemas import BudgetPreference, DISCOVERY_INTENTS, Preferences
from app.conversational_ai.schemas import LLMExtraction

DEFAULT_CLARIFICATION_BY_INTENT = {
    "restaurant_discovery": "Which city or area should I search in? You can also mention your budget or cuisine.",
    "cuisine_search": "Which city or area should I look in for that cuisine?",
    "budget_search": "Which city or area should I search in for restaurants within your budget?",
    "ambience_search": "Which city or area should I search in for that kind of place?",
    "menu_search": "Which city or area should I look in for those dishes?",
    "preference_refinement": "Which city or area would you like me to search in?",
    "personalized_recommendation": "Which city or area should I look in for your recommendations?",
}


def _normalise_budget(
    previous: BudgetPreference | None,
    extraction: LLMExtraction,
    party_size: int | None,
    *,
    cleared: bool,
) -> BudgetPreference | None:
    has_new = extraction.budget_max is not None or extraction.budget_min is not None
    party = party_size if party_size and party_size >= 1 else None
    if cleared and not has_new:
        return None
    if not has_new:
        # A "total" budget stated before the party size was known can only be
        # converted to a cost-for-two ceiling once the party size arrives.
        if (
            previous is not None
            and previous.scope == "total"
            and party is not None
            and (previous.stated_max is not None or previous.stated_min is not None)
        ):
            factor = 2.0 / party
            recalculated_max = (
                round(max(0.0, float(previous.stated_max) * factor), 2)
                if previous.stated_max is not None
                else None
            )
            recalculated_min = (
                round(max(0.0, float(previous.stated_min) * factor), 2)
                if previous.stated_min is not None
                else None
            )
            if recalculated_min is not None and recalculated_max is not None and recalculated_min > recalculated_max:
                recalculated_min, recalculated_max = recalculated_max, recalculated_min
            return BudgetPreference(
                min=recalculated_min,
                max=recalculated_max,
                currency=previous.currency,
                stated_max=previous.stated_max,
                stated_min=previous.stated_min,
                scope="total",
            )
        return previous

    scope = extraction.budget_scope
    stated_max = extraction.budget_max
    stated_min = extraction.budget_min

    def to_cost_for_two(value: float | None) -> float | None:
        if value is None:
            return None
        if scope == "total" and party:
            factor = 2.0 / party
        elif scope == "per_person":
            factor = 2.0
        else:
            factor = 1.0
        return round(max(0.0, value * factor), 2)

    cap_max = to_cost_for_two(stated_max)
    cap_min = to_cost_for_two(stated_min)
    if cap_min is not None and cap_max is not None and cap_min > cap_max:
        cap_min, cap_max = cap_max, cap_min
    return BudgetPreference(
        min=cap_min,
        max=cap_max,
        currency="INR",
        stated_max=stated_max,
        stated_min=stated_min,
        scope=scope,
    )


def merge_preferences(
    previous: dict[str, Any] | Preferences | None,
    extraction: LLMExtraction,
    *,
    client_context: dict[str, Any] | None = None,
    user_city_hint: str | None = None,
) -> Preferences:
    """Merge this turn's extraction into prior preferences.

    * Previously established preferences are preserved unless the user
      changes them (or explicitly clears them via ``clear_preferences``).
    * Client context (the city selected in the BookMyTable navbar) is only a
      fallback for an otherwise missing location.
    """
    if isinstance(previous, Preferences):
        base = previous.model_copy(deep=True)
    elif isinstance(previous, dict):
        try:
            base = Preferences.model_validate(previous)
        except Exception:
            base = Preferences()
    else:
        base = Preferences()

    clears = set(extraction.clear_preferences or [])
    if "all" in clears:
        base = Preferences()
    else:
        if "city" in clears:
            base.city = None
        if "area" in clears:
            base.area = None
        if "cuisines" in clears:
            base.cuisines = []
        if "budget" in clears:
            base.budget = None
        if "party_size" in clears:
            base.party_size = None
        if "occasion" in clears:
            base.occasion = None
        if "ambience" in clears:
            base.ambience = []
        if "food_preferences" in clears:
            base.food_preferences = []
        if "facilities" in clears:
            base.facilities = []
        if "menu_preferences" in clears:
            base.menu_preferences = []
        if "date" in clears:
            base.preferred_date = None
        if "time" in clears:
            base.preferred_time = None

    previous_city = normalize_key(base.city or "")

    # Location updates
    if extraction.city:
        new_city = clean_text(extraction.city, max_length=80)
        if new_city and normalize_key(new_city) != previous_city and base.area and not extraction.area:
            base.area = None  # old area belongs to the old city
        base.city = new_city or base.city
    if extraction.area:
        base.area = clean_text(extraction.area, max_length=120) or base.area

    # List preferences: a non-empty list replaces the previous value
    if extraction.cuisines:
        base.cuisines = dedupe_ci(extraction.cuisines, limit=8, max_len=60)
    if extraction.ambience:
        base.ambience = dedupe_ci(extraction.ambience, limit=8, max_len=60)
    if extraction.food_preferences:
        base.food_preferences = dedupe_ci(extraction.food_preferences, limit=8, max_len=60)
    if extraction.facilities:
        base.facilities = dedupe_ci(extraction.facilities, limit=8, max_len=60)
    if extraction.menu_preferences:
        base.menu_preferences = dedupe_ci(extraction.menu_preferences, limit=8, max_len=60)

    # Scalar preferences
    if extraction.party_size is not None:
        base.party_size = int(extraction.party_size)
    if extraction.occasion:
        base.occasion = clean_text(extraction.occasion, max_length=80) or base.occasion
    if extraction.preferred_date:
        base.preferred_date = extraction.preferred_date
    if extraction.preferred_time:
        base.preferred_time = extraction.preferred_time
    if extraction.dish_or_keyword:
        base.dish_or_keyword = clean_text(extraction.dish_or_keyword, max_length=80)

    # Budget (recomputed against the current party size)
    base.budget = _normalise_budget(base.budget, extraction, base.party_size, cleared=("budget" in clears))

    # Fallback location from trusted client context / user history hint
    if not base.city and not base.area:
        ctx_city = clean_text((client_context or {}).get("city"), max_length=80)
        ctx_area = clean_text((client_context or {}).get("area"), max_length=120)
        if ctx_city:
            base.city = ctx_city
        elif user_city_hint:
            base.city = clean_text(user_city_hint, max_length=80) or None
        if ctx_area and not base.area:
            base.area = ctx_area

    return validate_preferences(base)


def validate_preferences(preferences: Preferences) -> Preferences:
    """Defensive validation/clamping of a merged Preferences object."""
    prefs = preferences.model_copy(deep=True)
    prefs.city = clean_text(prefs.city, max_length=80) or None if prefs.city else None
    prefs.area = clean_text(prefs.area, max_length=120) or None if prefs.area else None
    prefs.cuisines = dedupe_ci(prefs.cuisines, limit=8, max_len=60)
    prefs.ambience = dedupe_ci(prefs.ambience, limit=8, max_len=60)
    prefs.food_preferences = dedupe_ci(prefs.food_preferences, limit=8, max_len=60)
    prefs.facilities = dedupe_ci(prefs.facilities, limit=8, max_len=60)
    prefs.menu_preferences = dedupe_ci(prefs.menu_preferences, limit=8, max_len=60)
    if prefs.occasion:
        prefs.occasion = clean_text(prefs.occasion, max_length=80) or None
    if prefs.dish_or_keyword:
        prefs.dish_or_keyword = clean_text(prefs.dish_or_keyword, max_length=80) or None
    if prefs.party_size is not None:
        prefs.party_size = max(1, min(50, int(prefs.party_size)))
    if prefs.budget is not None:
        budget = prefs.budget
        for field in ("min", "max", "stated_max", "stated_min"):
            value = getattr(budget, field)
            if value is not None:
                setattr(budget, field, max(0.0, min(1_000_000.0, float(value))))
        if budget.min is not None and budget.max is not None and budget.min > budget.max:
            budget.min, budget.max = budget.max, budget.min
    return prefs


def current_preferences(state: dict[str, Any]) -> Preferences:
    raw = state.get("extracted_preferences")
    if isinstance(raw, dict) and raw:
        try:
            return Preferences.model_validate(raw)
        except Exception:
            pass
    return Preferences()


def canonical_soft_terms(prefs: Preferences) -> list[str]:
    return dedupe_ci(prefs.soft_terms(), limit=20, max_len=60)


def required_clarification(
    intent: str,
    prefs: Preferences,
    extraction: LLMExtraction | None = None,
) -> str | None:
    """Return a concise clarification question when essential info is missing.

    Only location is treated as essential before searching. Budget, cuisine
    and ambience are optional refinements and never trigger a blocking
    question when a location is already known.
    """
    if intent not in DISCOVERY_INTENTS:
        return None
    if intent == "preference_refinement" and not prefs.has_soft_preferences() and not prefs.cuisines and not prefs.budget and not prefs.city and not prefs.area:
        # Nothing actionable yet; ask for the location/refinement.
        pass
    if not prefs.has_location():
        llm_question = clean_text(getattr(extraction, "clarification_question", None), max_length=200) if extraction else ""
        return llm_question or DEFAULT_CLARIFICATION_BY_INTENT.get(
            intent, "Which city or area should I search in?"
        )
    return None


def build_knowledge_query(message: str, prefs: Preferences) -> str:
    """Compose a compact semantic query from the message and soft preferences."""
    parts: list[str] = []
    if prefs.ambience:
        parts.append(f"{', '.join(prefs.ambience)} ambience")
    if prefs.occasion:
        parts.append(prefs.occasion.replace("_", " "))
    if prefs.facilities:
        parts.append("facilities: " + ", ".join(prefs.facilities))
    if prefs.food_preferences:
        parts.append("food: " + ", ".join(prefs.food_preferences))
    if prefs.menu_preferences:
        parts.append("menu: " + ", ".join(prefs.menu_preferences))
    if prefs.dish_or_keyword:
        parts.append(prefs.dish_or_keyword)
    if prefs.cuisines:
        parts.append("cuisine: " + ", ".join(prefs.cuisines))
    prefix = "; ".join(parts)
    base_message = clean_text(message, max_length=220)
    query = f"{base_message} — {prefix}" if prefix and base_message else (prefix or base_message)
    return query[:480]


__all__ = [
    "merge_preferences",
    "validate_preferences",
    "current_preferences",
    "required_clarification",
    "build_knowledge_query",
    "canonical_soft_terms",
    "DEFAULT_CLARIFICATION_BY_INTENT",
]
