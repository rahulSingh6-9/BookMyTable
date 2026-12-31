"""Deterministic conversational booking state, parsing, table selection and totals.

No database, LLM or network calls live here. The LangGraph booking node calls
these helpers together with controlled backend tools so that table selection,
capacity checks, pricing calculations and missing-field prompts are 100%
deterministic and unit-testable.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from app.core.text import clean_text, is_valid_date, normalize_time

ACTIVE_BOOKING_STATUSES = frozenset({"collecting", "awaiting_table", "summary_ready", "unavailable"})

_TABLE_CODE_RE = re.compile(
    r"\btable\s+(?:no\.?\s*|number\s*|#\s*)?([A-Za-z]{1,4}[-]?\d{1,3}|\d{1,3})\b",
    re.IGNORECASE,
)
_BARE_TABLE_CODE_RE = re.compile(
    r"\b([A-Za-z]{1,2}\d{1,2}|VIP[-]?\d{1,2})\b",
    re.IGNORECASE,
)
_AUTO_TABLE_RE = re.compile(
    r"\b(any\s+(?:available|suitable|free|open)?\s*tables?|suitable\s+table|auto(?:matic)?\s+table|whatever\s+table|best\s+table|pick\s+(?:a|any)\s+table)\b",
    re.IGNORECASE,
)
_CANCEL_BOOKING_RE = re.compile(
    r"\b(cancel\s+(?:this\s+)?booking|stop\s+booking|never\s*mind|forget\s+booking|don'?t\s+book|exit\s+booking)\b",
    re.IGNORECASE,
)
_SKIP_MENU_RE = re.compile(
    r"\b(without\s+(?:selecting\s+)?(?:a\s+)?menu|no\s+menu|skip\s+menu|no\s+food|just\s+(?:a\s+)?table|table\s+only)\b",
    re.IGNORECASE,
)
_GUESTS_RE = re.compile(
    r"\b(?:for\s+)?(\d{1,2})\s*(?:people|persons?|guests?|pax|adults?|members?|seats?)\b|\bfor\s+(\d{1,2})\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)\b|\b(\d{1,2}):(\d{2})\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

_WORD_NUMBERS: dict[str, int] = {
    "one": 1,
    "a": 1,
    "an": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_ADD_MENU_RE = re.compile(
    r"\b(?:add|include|with|order)\s+(?:(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s+)?([A-Za-z][A-Za-z0-9 &'-]{2,50})",
    re.IGNORECASE,
)
_TRAILING_MENU_NOISE_RE = re.compile(
    r"\s+(?:to\s+(?:my\s+)?booking|in\s+(?:my\s+)?booking|please|also|for\s+\d+\s*(?:people|guests?|pax)?|at\s+\d{1,2}.*|tomorrow|today|tonight)\s*$",
    re.IGNORECASE,
)
_NON_MENU_WORDS = frozenset({
    "a table", "table", "any table", "available table", "suitable table",
    "me", "booking", "reservation", "it", "this", "that", "guests", "people",
})


def empty_booking_state(user_id: str | None = None) -> dict[str, Any]:
    return {
        "user_id": str(user_id) if user_id else None,
        "restaurant_id": None,
        "restaurant_name": None,
        "restaurant_slug": None,
        "restaurant_image": None,
        "branch_id": None,
        "city": None,
        "area": None,
        "booking_url": None,
        "booking_date": None,
        "time_slot": None,
        "guest_count": None,
        "table_id": None,
        "table_name": None,
        "table_capacity": None,
        "table_type": None,
        "table_price": None,
        "table_selection_mode": "unspecified",  # specific | automatic | unspecified
        "requested_table_code": None,
        "selected_menu_items": [],
        "menu_skipped": False,
        "booking_status": "idle",  # idle | collecting | awaiting_table | summary_ready | unavailable | cancelled
        "availability_status": "unknown",  # unknown | available | unavailable
        "confirmation_status": "pending_user_confirmation",
    }


def is_booking_active(booking_state: Any) -> bool:
    if not isinstance(booking_state, dict):
        return False
    return str(booking_state.get("booking_status") or "") in ACTIVE_BOOKING_STATUSES


def is_booking_cancel_message(message: str) -> bool:
    return bool(_CANCEL_BOOKING_RE.search(str(message or "")))


def is_skip_menu_message(message: str) -> bool:
    return bool(_SKIP_MENU_RE.search(str(message or "")))


def parse_table_preference(message: str) -> tuple[str | None, str]:
    """Return ``(table_code, mode)`` where mode is specific | automatic | unspecified."""
    text = str(message or "")
    match = _TABLE_CODE_RE.search(text)
    if match:
        code = match.group(1).strip().upper()
        if code and code not in {"FOR", "AT", "IN", "ON", "NO"}:
            return code, "specific"

    # Avoid false positives like "PM" or "AM"
    for bare in _BARE_TABLE_CODE_RE.finditer(text):
        token = bare.group(1).strip().upper()
        if token in {"AM", "PM", "A1"} and not re.search(r"\btable\b", text, re.IGNORECASE):
            continue
        if re.match(r"^[A-Z]{1,2}\d{1,2}$", token) or token.startswith("VIP"):
            return token, "specific"

    if _AUTO_TABLE_RE.search(text):
        return None, "automatic"

    return None, "unspecified"


def parse_guest_count(message: str) -> int | None:
    text = str(message or "")
    match = _GUESTS_RE.search(text)
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    try:
        val = int(raw)
        return val if 1 <= val <= 50 else None
    except (TypeError, ValueError):
        return None


def parse_booking_date(message: str, today: date) -> str | None:
    text = str(message or "")
    lower = text.casefold()
    iso = _ISO_DATE_RE.search(text)
    if iso and is_valid_date(iso.group(1)):
        return iso.group(1)
    if re.search(r"\btomorrow\b|\bkal\b", lower):
        return (today + timedelta(days=1)).isoformat()
    if re.search(r"\btoday\b|\btonight\b|\baaj\b", lower):
        return today.isoformat()
    if re.search(r"\bday\s+after\s+tomorrow\b", lower):
        return (today + timedelta(days=2)).isoformat()
    return None


def parse_booking_time(message: str) -> str | None:
    text = str(message or "")
    for match in _TIME_RE.finditer(text):
        if match.group(1) and match.group(3):
            hour = int(match.group(1))
            minute = int(match.group(2) or "0")
            period = match.group(3).replace(".", "").lower()
            if 1 <= hour <= 12 and 0 <= minute <= 59:
                if period == "pm" and hour != 12:
                    hour += 12
                elif period == "am" and hour == 12:
                    hour = 0
                return f"{hour:02d}:{minute:02d}"
        elif match.group(4) and match.group(5):
            hour = int(match.group(4))
            minute = int(match.group(5))
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return f"{hour:02d}:{minute:02d}"
    return normalize_time(None)


def parse_menu_add_requests(message: str) -> list[dict[str, Any]]:
    """Extract optional menu item additions like 'add two paneer tikka and 1 butter naan'."""
    text = str(message or "")
    if _SKIP_MENU_RE.search(text):
        return []
    items: list[dict[str, Any]] = []
    # Split clauses on commas / "and"
    clauses = re.split(r",|\band\b", text, flags=re.IGNORECASE)
    in_add_list = False
    for clause in clauses:
        stripped = clause.strip()
        match = _ADD_MENU_RE.search(stripped)
        if match:
            in_add_list = True
            qty_raw = (match.group(1) or "").strip().lower()
            name_raw = (match.group(2) or "").strip()
        elif in_add_list:
            # Continuation item after "add X and 1 butter naan"
            cont = re.match(
                r"^(?:(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s+)?([A-Za-z][A-Za-z0-9 &'-]{2,50})$",
                stripped,
                re.IGNORECASE,
            )
            if not cont:
                in_add_list = False
                continue
            qty_raw = (cont.group(1) or "").strip().lower()
            name_raw = (cont.group(2) or "").strip()
        else:
            continue
        name_raw = _TRAILING_MENU_NOISE_RE.sub("", name_raw).strip(" .,!?")
        if not name_raw:
            continue
        if name_raw.casefold() in _NON_MENU_WORDS:
            continue
        if re.match(r"^(?:table|seat|guest|people|suitable|available)\b", name_raw, re.IGNORECASE):
            continue
        if qty_raw.isdigit():
            qty = max(1, min(50, int(qty_raw)))
        elif qty_raw in _WORD_NUMBERS:
            qty = _WORD_NUMBERS[qty_raw]
        else:
            qty = 1
        items.append({"name": clean_text(name_raw, max_length=80), "quantity": qty})
    return items[:10]


def calculate_booking_totals(
    table_price: float | int | None,
    menu_items: list[dict[str, Any]] | None,
) -> dict[str, float]:
    """Match Express `initiateBookingHold` calculation exactly (5% tax)."""
    t_price = float(table_price or 0.0)
    if t_price < 0:
        t_price = 0.0
    food_total = 0.0
    for item in menu_items or []:
        if not isinstance(item, dict):
            continue
        qty = max(1, int(item.get("quantity") or 1))
        unit = float(item.get("unit_price") if item.get("unit_price") is not None else item.get("price") or 0.0)
        food_total += max(0.0, unit) * qty
    food_total = round(food_total, 2)
    t_price = round(t_price, 2)
    tax = round((food_total + t_price) * 0.05, 2)
    grand_total = round(food_total + t_price + tax, 2)
    return {
        "table_price": t_price,
        "food_total": food_total,
        "tax": tax,
        "grand_total": grand_total,
    }


def _table_matches_code(table: dict[str, Any], code: str) -> bool:
    norm = re.sub(r"[^A-Z0-9]", "", str(code or "").upper())
    if not norm:
        return False
    for key in ("name", "display_name", "table_id"):
        val = str(table.get(key) or "").strip()
        if not val:
            continue
        if re.sub(r"[^A-Z0-9]", "", val.upper()) == norm:
            return True
    return False


def _table_has_slot(table: dict[str, Any], time_slot: str) -> bool:
    slots = table.get("available_slots") or []
    return time_slot in slots


def select_table_for_booking(
    tables: list[dict[str, Any]],
    *,
    guest_count: int,
    time_slot: str,
    requested_table_code: str | None = None,
    table_selection_mode: str = "unspecified",
) -> dict[str, Any]:
    """Deterministically validate/select a table from live availability.

    Rules:
      * If `table_selection_mode == "specific"` (or `requested_table_code` is set):
        - NEVER silently substitute another table.
        - Reject if table is not found, has insufficient capacity, or is unavailable at `time_slot`.
        - Return suitable `alternatives` on rejection.
      * Otherwise (automatic):
        - Consider tables with `capacity >= guest_count` and `time_slot` available.
        - Prefer smallest suitable capacity, then lowest price, then name.
        - Emit explicit `capacity_mismatch_notice` when `selected.capacity > guest_count`.
    """
    valid_tables = [t for t in (tables or []) if isinstance(t, dict) and t.get("table_id")]
    suitable_available = [
        t
        for t in valid_tables
        if int(t.get("capacity") or 0) >= guest_count and _table_has_slot(t, time_slot)
    ]
    suitable_available.sort(
        key=lambda t: (
            int(t.get("capacity") or 999),
            float(t.get("price") if isinstance(t.get("price"), (int, float)) else 0.0),
            str(t.get("name") or ""),
        )
    )

    # Specific table mode
    if requested_table_code and (table_selection_mode == "specific" or table_selection_mode == "unspecified"):
        matched = next((t for t in valid_tables if _table_matches_code(t, requested_table_code)), None)
        if not matched:
            return {
                "ok": False,
                "reason": "table_not_found",
                "message": f"I couldn't find table {requested_table_code} at this restaurant.",
                "alternatives": suitable_available[:4],
                "capacity_mismatch_notice": None,
                "mode": "specific",
            }
        cap = int(matched.get("capacity") or 0)
        if cap < guest_count:
            return {
                "ok": False,
                "reason": "insufficient_capacity",
                "message": (
                    f"Table {matched.get('name') or requested_table_code} seats {cap} "
                    f"guest{'s' if cap != 1 else ''}, which is too small for your party of {guest_count}."
                ),
                "alternatives": suitable_available[:4],
                "capacity_mismatch_notice": None,
                "mode": "specific",
            }
        if not _table_has_slot(matched, time_slot):
            return {
                "ok": False,
                "reason": "table_unavailable",
                "message": (
                    f"Table {matched.get('name') or requested_table_code} is not available at {time_slot}."
                ),
                "alternatives": suitable_available[:4],
                "capacity_mismatch_notice": None,
                "mode": "specific",
            }
        notice = None
        if cap > guest_count:
            notice = (
                f"Table {matched.get('name') or requested_table_code} has a capacity of {cap} guests "
                f"for your party of {guest_count}."
            )
        return {
            "ok": True,
            "table": matched,
            "mode": "specific",
            "capacity_mismatch_notice": notice,
            "alternatives": [],
        }

    # Automatic table mode
    if not suitable_available:
        return {
            "ok": False,
            "reason": "no_available_tables",
            "message": f"No tables for {guest_count} guest{'s' if guest_count != 1 else ''} are available at {time_slot}.",
            "alternatives": [],
            "capacity_mismatch_notice": None,
            "mode": "automatic",
        }

    chosen = suitable_available[0]
    cap = int(chosen.get("capacity") or 0)
    notice = None
    if cap > guest_count:
        t_name = chosen.get("name") or chosen.get("display_name") or "Selected table"
        notice = (
            f"{t_name} is a {cap}-capacity table — selected as the smallest available table "
            f"for {guest_count} guest{'s' if guest_count != 1 else ''}."
        )
    return {
        "ok": True,
        "table": chosen,
        "mode": "automatic",
        "capacity_mismatch_notice": notice,
        "alternatives": [],
    }


def next_missing_field(booking_state: dict[str, Any]) -> str | None:
    if not booking_state.get("restaurant_id"):
        return "restaurant"
    if not booking_state.get("guest_count"):
        return "guest_count"
    if not booking_state.get("booking_date"):
        return "booking_date"
    if not booking_state.get("time_slot"):
        return "time_slot"
    return None


def build_missing_field_prompt(missing: str, restaurant_name: str | None = None) -> tuple[str, list[str]]:
    name = restaurant_name or "the restaurant"
    if missing == "restaurant":
        return (
            "Which restaurant would you like to book a table at?",
            ["Book a table at The Johri", "Find restaurants in Jaipur"],
        )
    if missing == "guest_count":
        return (
            f"Sure! How many guests should I book the table for at {name}?",
            ["For 2 guests", "For 3 guests", "For 4 guests"],
        )
    if missing == "booking_date":
        return (
            f"Got it. What date would you like to visit {name}?",
            ["Today", "Tomorrow"],
        )
    if missing == "time_slot":
        return (
            f"What time slot would you prefer at {name}?",
            ["7:00 PM", "8:00 PM", "9:00 PM"],
        )
    return (
        f"Which table would you prefer at {name}, or should I pick the best available one?",
        ["Any available table"],
    )


def format_table_label(table: dict[str, Any]) -> str:
    name = table.get("name") or table.get("display_name") or "Table"
    cap = table.get("capacity")
    price = table.get("price")
    parts = []
    if cap:
        parts.append(f"{cap} guests")
    if isinstance(price, (int, float)) and price > 0:
        parts.append(f"₹{price:g}")
    return f"{name} ({', '.join(parts)})" if parts else str(name)


__all__ = [
    "ACTIVE_BOOKING_STATUSES",
    "empty_booking_state",
    "is_booking_active",
    "is_booking_cancel_message",
    "is_skip_menu_message",
    "parse_table_preference",
    "parse_guest_count",
    "parse_booking_date",
    "parse_booking_time",
    "parse_menu_add_requests",
    "calculate_booking_totals",
    "select_table_for_booking",
    "next_missing_field",
    "build_missing_field_prompt",
    "format_table_label",
]
