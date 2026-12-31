"""Tests for the conversational table booking workflow (Scenarios A-F + edge cases)."""
from __future__ import annotations

from datetime import date, timedelta

from app.conversational_ai.booking import (
    calculate_booking_totals,
    parse_booking_date,
    parse_booking_time,
    parse_guest_count,
    parse_menu_add_requests,
    parse_table_preference,
    select_table_for_booking,
)
from app.conversational_ai.graph import build_graph
from app.conversational_ai.schemas import LLMExtraction
from app.conversational_ai.state import GraphDependencies
from app.core.config import AISettings


class _FakeRepo:
    def __init__(self, restaurants, menu_items=None):
        self._restaurants = restaurants
        self._menu_items = menu_items or []

    def known_cities(self):
        return ["Jaipur"]

    def canonical_city(self, city):
        return city

    def card_public(self, item):
        return dict(item)

    def get_restaurant_details(self, reference):
        ref = str(reference).casefold()
        for r in self._restaurants:
            if ref in {str(r["restaurant_id"]).casefold(), str(r["name"]).casefold(), str(r.get("slug") or "").casefold()}:
                return {
                    "restaurant": dict(r),
                    "description": r.get("description") or "",
                    "opening_hours": {},
                    "booking_policy": {},
                    "menu": {"categories": [], "items": list(self._menu_items)},
                    "reviews": [],
                }
        return None

    def search_menu_items(self, *, restaurant_reference, query=None, category=None, food_types=None, price_min=None, price_max=None, available_only=True, sort_by="recommended", limit=20):
        q = (query or "").casefold().strip()
        items = []
        for item in self._menu_items:
            if available_only and not item.get("is_available", True):
                continue
            if q and q not in str(item.get("name") or "").casefold():
                continue
            items.append(dict(item))
        return {
            "found": bool(items),
            "items": items[:limit],
            "total_items": len(items),
        }


class _FakeAvailability:
    def __init__(self, tables, slots):
        self._tables = tables
        self._slots = slots
        self.calls = []

    def check(self, *, branch_slug, date, guests, table_type=None):
        self.calls.append({"branch_slug": branch_slug, "date": date, "guests": guests})
        filtered = [t for t in self._tables if int(t.get("capacity") or 0) >= int(guests)]
        return {
            "slots": list(self._slots),
            "table_count": len(filtered),
            "available_table_count": sum(1 for t in filtered if t.get("available_slots")),
            "tables": filtered,
        }


class _ExtractResult:
    def __init__(self, extraction):
        self.extraction = extraction
        self.usage = {}


class _ScriptedLLM:
    def __init__(self, extractions):
        self._extractions = list(extractions)
        self._idx = 0

    def extract(self, message, context=None, today=None):
        ext = self._extractions[self._idx]
        self._idx = min(self._idx + 1, len(self._extractions) - 1)
        return _ExtractResult(ext)

    def generate_reply(self, context):
        raise RuntimeError("unused when draft_response is already populated")


def _sample_tables():
    return [
        {
            "table_id": "tbl_c2",
            "name": "C2",
            "display_name": "Corner C2",
            "capacity": 2,
            "type": "indoor_dining",
            "price": 100.0,
            "price_source": "override",
            "floor_label": "Ground",
            "section_label": "Main",
            "available_slots": ["19:00", "20:00"],
            "is_available": True,
        },
        {
            "table_id": "tbl_b4",
            "name": "B4",
            "display_name": "Booth B4",
            "capacity": 4,
            "type": "indoor_dining",
            "price": 200.0,
            "price_source": "override",
            "floor_label": "Ground",
            "section_label": "Lounge",
            "available_slots": ["20:00", "21:00"],
            "is_available": True,
        },
        {
            "table_id": "tbl_f4",
            "name": "F4",
            "display_name": "Family F4",
            "capacity": 4,
            "type": "rooftop_dining",
            "price": 300.0,
            "price_source": "override",
            "floor_label": "Rooftop",
            "section_label": "Terrace",
            "available_slots": ["19:00", "20:00"],
            "is_available": True,
        },
    ]


def _make_graph(extractions, tables=None, menu_items=None):
    rest = {
        "restaurant_id": "65f000000000000000000001",
        "name": "The Johri",
        "slug": "the-johri",
        "city": "Jaipur",
        "area": "Johari Bazar",
        "image": "https://example.com/johri.jpg",
        "has_tables": True,
        "reservation_enabled": True,
        "booking_url": "/restaurant/the-johri/book",
    }
    deps = GraphDependencies(
        settings=AISettings(),
        repo=_FakeRepo([rest], menu_items=menu_items),
        llm=_ScriptedLLM(extractions),
        vector_adapter=None,
        ml_adapter=None,
        availability_client=_FakeAvailability(tables or _sample_tables(), ["19:00", "20:00", "21:00"]),
        today_fn=lambda: date(2026, 12, 29),
    )
    return build_graph(deps)


def test_parsers_handle_natural_booking_phrases():
    today = date(2026, 12, 29)
    assert parse_table_preference("Book table C2 for 2 people") == ("C2", "specific")
    assert parse_table_preference("Book any available table for 4 guests") == (None, "automatic")
    assert parse_guest_count("for 3 people") == 3
    assert parse_guest_count("Book a table for 4") == 4
    assert parse_booking_date("tomorrow at 8 PM", today) == (today + timedelta(days=1)).isoformat()
    assert parse_booking_time("tomorrow at 8 PM") == "20:00"
    assert parse_booking_time("7:30 pm") == "19:30"
    assert parse_menu_add_requests("add two paneer tikka and 1 butter naan") == [
        {"name": "paneer tikka", "quantity": 2},
        {"name": "butter naan", "quantity": 1},
    ]


def test_scenario_a_complete_booking_summary_without_locking():
    graph = _make_graph([
        LLMExtraction(
            intent="booking_navigation",
            restaurant_reference="The Johri",
            party_size=2,
            preferred_date="2026-12-30",
            preferred_time="20:00",
            booking_action="start",
        )
    ])
    state = graph.invoke({"user_id": "user_1", "conversation_id": "conv_123456", "message": "Book The Johri for 2 guests tomorrow at 8 PM."})
    resp = state["response"]
    assert resp["response_type"] == "booking_summary"
    bsum = resp["booking_summary"]
    assert bsum["restaurant_name"] == "The Johri"
    assert bsum["booking_date"] == "2026-12-30"
    assert bsum["time_slot"] == "20:00"
    assert bsum["guest_count"] == 2
    assert bsum["table_name"] == "C2"
    assert bsum["table_capacity"] == 2
    assert bsum["table_price"] == 100.0
    assert bsum["tax"] == 5.0
    assert bsum["grand_total"] == 105.0
    assert bsum["confirmation_status"] == "pending_user_confirmation"


def test_scenario_b_auto_select_smallest_suitable_and_disclose_capacity_mismatch():
    graph = _make_graph([
        LLMExtraction(
            intent="booking_navigation",
            restaurant_reference="The Johri",
            party_size=3,
            preferred_date="2026-12-30",
            preferred_time="20:00",
            table_selection_mode="automatic",
            booking_action="start",
        )
    ])
    state = graph.invoke({"user_id": "user_1", "conversation_id": "conv_123456", "message": "Book any available table at The Johri for 3 guests tomorrow at 8 PM."})
    bsum = state["response"]["booking_summary"]
    assert bsum is not None
    # C2 (cap 2) must NOT be selected; B4 (cap 4, ₹200) beats F4 (cap 4, ₹300)
    assert bsum["table_name"] == "B4"
    assert bsum["table_capacity"] == 4
    assert bsum["capacity_mismatch_notice"] is not None
    assert "4" in bsum["capacity_mismatch_notice"]
    assert "3" in bsum["capacity_mismatch_notice"]
    assert bsum["table_price"] == 200.0
    assert bsum["grand_total"] == 210.0


def test_scenario_c_specific_table_never_silently_substituted_when_unavailable():
    tables = _sample_tables()
    # Make B4 unavailable at 19:00
    res = select_table_for_booking(
        tables,
        guest_count=3,
        time_slot="19:00",
        requested_table_code="B4",
        table_selection_mode="specific",
    )
    assert res["ok"] is False
    assert res["reason"] == "table_unavailable"
    assert any(t["name"] == "F4" for t in res["alternatives"])


def test_scenario_d_insufficient_capacity_rejected_with_alternatives():
    graph = _make_graph([
        LLMExtraction(
            intent="booking_navigation",
            restaurant_reference="The Johri",
            party_size=4,
            preferred_date="2026-12-30",
            preferred_time="20:00",
            table_reference="C2",
            table_selection_mode="specific",
            booking_action="start",
        )
    ])
    state = graph.invoke({"user_id": "user_1", "conversation_id": "conv_123456", "message": "Book table C2 at The Johri for 4 people tomorrow at 8 PM."})
    resp = state["response"]
    assert resp["booking_summary"] is None
    assert "too small" in resp["message"].lower()
    assert "B4" in resp["message"] or "F4" in resp["message"]


def test_scenario_e_optional_menu_item_validated_and_totaled():
    menu_items = [
        {"item_id": "65f000000000000000000099", "name": "Paneer Tikka", "price": 250.0, "food_type": "veg", "is_available": True},
    ]
    graph = _make_graph(
        [
            LLMExtraction(
                intent="booking_navigation",
                restaurant_reference="The Johri",
                party_size=4,
                preferred_date="2026-12-30",
                preferred_time="20:00",
                booking_action="start",
                menu_items_requested=[{"name": "paneer tikka", "quantity": 2}],
            )
        ],
        menu_items=menu_items,
    )
    state = graph.invoke({"user_id": "user_1", "conversation_id": "conv_123456", "message": "Book a table at The Johri for 4 tomorrow at 8 PM and add two paneer tikka."})
    bsum = state["response"]["booking_summary"]
    assert bsum is not None
    assert len(bsum["menu_items"]) == 1
    assert bsum["menu_items"][0]["name"] == "Paneer Tikka"
    assert bsum["menu_items"][0]["quantity"] == 2
    assert bsum["food_total"] == 500.0
    assert bsum["table_price"] == 200.0
    assert bsum["tax"] == 35.0
    assert bsum["grand_total"] == 735.0


def test_scenario_f_missing_details_multi_turn_collection():
    graph = _make_graph([
        LLMExtraction(intent="booking_navigation", restaurant_reference="The Johri", booking_action="start"),
        LLMExtraction(intent="booking_navigation", party_size=3, booking_action="update"),
        LLMExtraction(intent="booking_navigation", preferred_date="2026-12-30", preferred_time="20:00", booking_action="update"),
    ])
    # Turn 1: only restaurant
    s1 = graph.invoke({"user_id": "user_1", "conversation_id": "conv_1", "message": "Book a table at The Johri."})
    assert s1["response"]["booking_summary"] is None
    assert "how many guests" in s1["response"]["message"].lower()
    assert s1["booking_state"]["restaurant_name"] == "The Johri"

    # Turn 2: add guest count -> asks only for date
    s2 = graph.invoke({**s1, "message": "3 people."})
    assert s2["response"]["booking_summary"] is None
    assert "date" in s2["response"]["message"].lower()
    assert s2["booking_state"]["guest_count"] == 3

    # Turn 3: add date + time -> produces booking summary!
    s3 = graph.invoke({**s2, "message": "Tomorrow at 8 PM."})
    assert s3["response"]["response_type"] == "booking_summary"
    bsum = s3["response"]["booking_summary"]
    assert bsum["restaurant_name"] == "The Johri"
    assert bsum["guest_count"] == 3
    assert bsum["table_name"] == "B4"
    assert bsum["capacity_mismatch_notice"] is not None


def test_totals_match_express_formula():
    totals = calculate_booking_totals(199.5, [{"quantity": 2, "unit_price": 125.0}])
    assert totals["table_price"] == 199.5
    assert totals["food_total"] == 250.0
    assert totals["tax"] == round(449.5 * 0.05, 2)
    assert totals["grand_total"] == round(449.5 + totals["tax"], 2)
