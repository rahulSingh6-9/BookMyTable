"""Pure routing rules and shared state helpers used by workflow nodes.

These helpers contain no database, LLM or network calls; they keep node state
transitions deterministic and unit-testable independently from the graph.
"""
from __future__ import annotations

import re
import time
from typing import Any, Awaitable, Callable

from app.conversational_ai.booking import is_booking_active, is_booking_cancel_message
from app.conversational_ai.llm.gemini_client import merge_usage
from app.conversational_ai.state import ChatState
from app.conversational_ai.tools import ChatbotTools
from app.core.text import clean_text
from app.conversational_ai.schemas import LLMExtraction
from app.recommendation.preferences import current_preferences, required_clarification
from app.recommendation.schemas import DISCOVERY_INTENTS, Preferences


_TABLE_WORD_RE = re.compile(r"\b(tables?|seating)\b", re.IGNORECASE)
_PRICE_WORD_RE = re.compile(
    r"\b(least\s+price|lowest[\s-]*price(?:d)?|cheapest|cheap|budget|price|priced|pricing|cost|expensive|highest[\s-]*price(?:d)?|most\s+expensive|priciest|compare|sasta|mehnga|kimat|rs\.?|inr|between)\b|₹",
    re.IGNORECASE,
)
_AVAILABILITY_WORD_RE = re.compile(
    r"\b(available|availability|slots?|timing|timings|open|free\s+table|tonight|tomorrow|today|book(?:ing)?\s+slot|at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm))\b",
    re.IGNORECASE,
)
_TIMINGS_WORD_RE = re.compile(
    r"\b(timings?|opening\s+hours?|closing\s+time|open\s+time|close\s+time|operating\s+hours?|business\s+hours?|when\s+does\s+.*open|when\s+does\s+.*close|is\s+.*open\s+(?:now|today)|open\s+today|open\s+now|closed\s+days?|which\s+days?.*closed|hours\s+of\s+operation|kab\s+khulta|kab\s+band)\b",
    re.IGNORECASE,
)
_MENU_WORD_RE = re.compile(
    r"\b(menus?|menues?|dishes?|food\s+items?|items?\s+between|pizzas?|burgers?|biryani|pasta|desserts?|starters?|drinks?|beverages?|mains?|vegetarian\s+dishes?|veg\s+dishes?|non[\s-]*veg\s+dishes?|vegan\s+dishes?|jain\s+dishes?|cheapest\s+dish|cheapest\s+menu|most\s+expensive\s+dish|khana)\b",
    re.IGNORECASE,
)
_PARTY_SIZE_NUM_RE = re.compile(r"\b(\d{1,2})\b")


def parse_party_sizes(message: str) -> list[int]:
    """Extract one or more party sizes from a follow-up like '2 and 4 both'."""
    text = str(message or "")
    # Ignore time/price tokens like "13:00", "₹50"
    cleaned = re.sub(r"\b\d{1,2}:\d{2}\b", " ", text)
    cleaned = re.sub(r"₹\s*\d+(?:\.\d+)?", " ", cleaned)
    nums: list[int] = []
    for match in _PARTY_SIZE_NUM_RE.finditer(cleaned):
        val = int(match.group(1))
        if 1 <= val <= 50 and val not in nums:
            nums.append(val)
    return nums[:4]
_BETWEEN_RANGE_RE = re.compile(
    r"(?:between|from)\s*₹?\s*(\d+(?:\.\d+)?)\s*(?:and|to|-)\s*₹?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_MAX_PRICE_RE = re.compile(r"(?:under|below|less\s+than|upto|up\s+to|max)\s*₹?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_MIN_PRICE_RE = re.compile(r"(?:above|over|more\s+than|min(?:imum)?)\s*₹?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def parse_timings_request(message: str) -> dict[str, Any]:
    """Detect operating-hours / open-closed queries deterministically."""
    text = str(message or "")
    has_timings = bool(_TIMINGS_WORD_RE.search(text))
    lower = text.casefold()
    asks_open_today = bool(re.search(r"\b(open\s+today|open\s+now|is\s+.*open)\b", lower))
    return {
        "is_timings_query": has_timings,
        "asks_open_today": asks_open_today,
    }


def parse_menu_request(message: str) -> dict[str, Any]:
    """Detect menu / dish queries and extract deterministic price/dietary/sort ops."""
    text = str(message or "")
    has_menu = bool(_MENU_WORD_RE.search(text))
    lower = text.casefold()

    is_compare = "compare" in lower
    is_min = bool(re.search(r"\b(least|lowest|cheapest|cheap|sasta|minimum\s+price|min\s+price)\b", lower))
    is_max = bool(re.search(r"\b(most\s+expensive|highest|priciest|costliest|mehnga|max(?:imum)?\s+price)\b", lower))

    price_min: float | None = None
    price_max: float | None = None
    between = _BETWEEN_RANGE_RE.search(text)
    if between:
        a, b = float(between.group(1)), float(between.group(2))
        price_min, price_max = (min(a, b), max(a, b))
    else:
        max_m = _MAX_PRICE_RE.search(text)
        min_m = _MIN_PRICE_RE.search(text)
        if max_m:
            price_max = float(max_m.group(1))
        if min_m:
            price_min = float(min_m.group(1))

    food_types: list[str] = []
    if re.search(r"\b(vegan)\b", lower):
        food_types.append("vegan")
    elif re.search(r"\b(jain)\b", lower):
        food_types.append("jain")
    elif re.search(r"\b(non[\s-]*veg(?:etarian)?)\b", lower):
        food_types.append("non_veg")
    elif re.search(r"\b(veg(?:etarian)?)\b", lower):
        food_types.append("veg")

    if is_max:
        sort_by = "price_desc"
        limit = 1
    elif is_min:
        sort_by = "price_asc"
        limit = 1
    elif price_min is not None or price_max is not None:
        sort_by = "price_asc"
        limit = 20
    else:
        sort_by = "recommended"
        limit = 20

    return {
        "is_menu_query": has_menu,
        "is_compare": is_compare,
        "is_min": is_min,
        "is_max": is_max,
        "food_types": food_types,
        "price_min": price_min,
        "price_max": price_max,
        "sort_by": sort_by,
        "limit": limit,
    }


def parse_table_price_request(message: str) -> dict[str, Any]:
    """Deterministically detect table pricing queries and extract exact operations.

    Separates price-only queries (`"give me the least price table on 'the johri'"`)
    from live availability queries (`"cheapest available table for 2 guests at 1 pm"`).
    """
    text = str(message or "")
    has_table = bool(_TABLE_WORD_RE.search(text))
    has_price = bool(_PRICE_WORD_RE.search(text))
    has_availability = bool(_AVAILABILITY_WORD_RE.search(text))
    lower = text.casefold()

    is_compare = "compare" in lower
    is_min = bool(re.search(r"\b(least|lowest|cheapest|cheap|sasta|minimum\s+price|min\s+price)\b", lower))
    is_max = bool(re.search(r"\b(most\s+expensive|highest|priciest|costliest|mehnga|max(?:imum)?\s+price)\b", lower))

    price_min: float | None = None
    price_max: float | None = None
    between = _BETWEEN_RANGE_RE.search(text)
    if between:
        a, b = float(between.group(1)), float(between.group(2))
        price_min, price_max = (min(a, b), max(a, b))
    else:
        max_m = _MAX_PRICE_RE.search(text)
        min_m = _MIN_PRICE_RE.search(text)
        if max_m:
            price_max = float(max_m.group(1))
        if min_m:
            price_min = float(min_m.group(1))

    if is_max:
        sort_by = "price_desc"
        limit = 1
    elif is_compare:
        sort_by = "price_asc"
        limit = 2 if re.search(r"\b(two|2)\b", lower) else 4
    elif is_min:
        sort_by = "price_asc"
        limit = 1
    else:
        sort_by = "price_asc"
        limit = 20

    is_price_only = has_table and has_price and not has_availability
    is_table_list_only = has_table and not has_availability and not re.search(r"\b(book|reserve)\b", lower)
    return {
        "is_table_query": has_table,
        "is_price_query": has_table and has_price,
        "is_price_only": is_price_only,
        "is_table_list_only": is_table_list_only,
        "has_availability": has_availability,
        "is_compare": is_compare,
        "is_min": is_min,
        "is_max": is_max,
        "price_min": price_min,
        "price_max": price_max,
        "sort_by": sort_by,
        "limit": limit,
    }


def choose_route(
    intent: str,
    prefs: Preferences,
    extraction: LLMExtraction | None,
    previous_recommendations: list[dict[str, Any]] | None = None,
    selected_restaurant: dict[str, Any] | None = None,
    message: str | None = None,
    pending_clarification: dict[str, Any] | None = None,
    booking_state: dict[str, Any] | None = None,
) -> str:
    """Conditional router: decide which bounded operation a turn needs."""
    text = message or ""
    ext_ref = (getattr(extraction, "restaurant_reference", None) or "").strip() if extraction else ""
    query_scope = getattr(extraction, "query_scope", "auto") if extraction else "auto"
    has_target = bool(ext_ref or selected_restaurant or (previous_recommendations and len(previous_recommendations) == 1))

    # 0a. Active conversational booking continuation (missing details, table choice, menu add, cancel)
    if is_booking_active(booking_state):
        if is_booking_cancel_message(text) or getattr(extraction, "booking_action", "none") == "cancel":
            return "booking"
        if intent == "booking_navigation" or getattr(extraction, "booking_action", "none") in {
            "start", "update", "add_menu", "remove_menu", "skip_menu"
        }:
            return "booking"
        # Short follow-ups during an active booking turn stay in the booking workflow
        if intent not in {"restaurant_discovery", "personalized_recommendation", "cuisine_search", "ambience_search", "general_conversation"}:
            return "booking"
        if isinstance(pending_clarification, dict) and pending_clarification.get("intent") == "booking_navigation":
            return "booking"

    # 0b. Explicit booking intent (even if message contains "table" or "menu")
    if intent == "booking_navigation" or getattr(extraction, "booking_action", "none") in {"start", "add_menu"}:
        return "booking"

    # 0c. Pending availability clarification follow-up (e.g. "2 and 4 both")
    if (
        isinstance(pending_clarification, dict)
        and pending_clarification.get("intent") == "availability_check"
        and has_target
        and parse_party_sizes(text)
    ):
        return "availability"

    # 1. Deterministic separation for table queries
    parsed_table = parse_table_price_request(text)
    if parsed_table["is_price_only"]:
        return "table_pricing"
    if (
        query_scope == "table"
        and not parsed_table["has_availability"]
        and (
            getattr(extraction, "price_min", None) is not None
            or getattr(extraction, "price_max", None) is not None
            or getattr(extraction, "sort_by", "none") in {"price_asc", "price_desc"}
            or bool(getattr(extraction, "compare_items", None))
        )
    ):
        return "table_pricing"

    # Explicit "show me the tables at X" (no availability/slot/time/book) -> table_pricing
    if parsed_table["is_table_list_only"] and has_target and not parsed_table["has_availability"]:
        return "table_pricing"

    # 2. Operating hours / open-today queries -> dedicated `timings` route
    parsed_timings = parse_timings_request(text)
    if parsed_timings["is_timings_query"] and not parsed_table["is_table_query"]:
        return "timings"

    # 3. Menu / dish queries targeted at a named or active restaurant -> dedicated `menu` route
    parsed_menu = parse_menu_request(text)
    if (
        (parsed_menu["is_menu_query"] or intent == "menu_search" or query_scope == "menu")
        and has_target
        and not parsed_table["is_table_query"]
    ):
        return "menu"

    # 4. Table availability queries (explicitly requesting availability / slots / time)
    if query_scope == "table" and intent in {"availability_check", "budget_search", "restaurant_details"}:
        return "availability"

    if intent in DISCOVERY_INTENTS:
        if required_clarification(intent, prefs, extraction):
            return "clarify"
        return "discover"
    if intent == "personalized_recommendation":
        return "personalized"
    if intent == "restaurant_details":
        return "details"
    if intent == "availability_check":
        return "availability"
    if intent == "recommendation_explanation":
        return "explain"
    if intent == "booking_navigation":
        return "booking"
    return "general"


def _meta(state: ChatState) -> dict[str, Any]:
    base = dict(state.get("execution_metadata") or {})
    for key in ("latency_ms", "token_usage", "personalization", "availability"):
        base[key] = dict(base.get(key) or {})
    base["errors"] = list(base.get("errors") or [])
    return base


def _errors(state: ChatState) -> list[dict[str, str]]:
    return [dict(item) for item in (state.get("errors") or []) if isinstance(item, dict)]


def _append_error(errors: list[dict[str, str]], code: str, stage: str) -> list[dict[str, str]]:
    record = {"code": str(code)[:60], "stage": str(stage)[:40]}
    if record not in errors:
        errors.append(record)
    return errors


def _merge_tokens(meta: dict[str, Any], usage: dict[str, int] | None) -> None:
    meta["token_usage"] = merge_usage(meta.get("token_usage") or {}, usage or {})


def _public_prefs(state: ChatState) -> Preferences:
    return current_preferences(state)


def _clarify_update(intent: str, question: str, suggestions: list[str] | None = None) -> dict[str, Any]:
    question = clean_text(question, max_length=220) or "Could you tell me a little more?"
    return {
        "draft_response": {
            "message": question,
            "follow_up_question": question,
            "follow_up_suggestions": (suggestions or [])[:3],
            "reasons": {},
        },
        "pending_clarification": {"intent": intent, "question": question},
    }


def _dedupe_errors(errors: list[dict[str, str]]) -> list[dict[str, str]]:
    output: list[dict[str, str]] = []
    for item in errors:
        if item not in output:
            output.append(item)
    return output


def _stamp_latency(name: str, state: ChatState, result: dict[str, Any], started: float) -> dict[str, Any]:
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    meta = dict(result.get("execution_metadata") or state.get("execution_metadata") or {})
    latency = dict(meta.get("latency_ms") or {})
    latency[name] = elapsed_ms
    meta["latency_ms"] = latency
    result["execution_metadata"] = meta
    return result


def _timed(name: str, fn: Callable[[ChatState], dict[str, Any]]):
    def wrapped(state: ChatState) -> dict[str, Any]:
        started = time.perf_counter()
        result = fn(state) or {}
        return _stamp_latency(name, state, result, started)

    return wrapped


def _timed_async(name: str, fn: Callable[[ChatState], Awaitable[dict[str, Any]]]):
    async def wrapped(state: ChatState) -> dict[str, Any]:
        started = time.perf_counter()
        result = (await fn(state)) or {}
        return _stamp_latency(name, state, result, started)

    return wrapped


def _tool_updates(previous_trace: list[dict[str, Any]] | None, tools: ChatbotTools) -> dict[str, Any]:
    return {"tool_cache": tools.cache, "tool_trace": list(previous_trace or []) + list(tools.trace)}


def _decode_result(value: Any) -> Any:
    """Normalise cached/fake tool outputs into plain JSON-like structures."""
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return value


__all__ = [
    "choose_route",
    "parse_table_price_request",
    "parse_menu_request",
    "parse_timings_request",
    "parse_party_sizes",
    "_meta",
    "_errors",
    "_append_error",
    "_merge_tokens",
    "_public_prefs",
    "_clarify_update",
    "_dedupe_errors",
    "_timed",
    "_timed_async",
    "_tool_updates",
    "_decode_result",
]
