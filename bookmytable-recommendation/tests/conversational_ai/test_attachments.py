"""Regression tests for structured restaurant attachments (drag & drop context)."""
from __future__ import annotations

from datetime import date

from app.conversational_ai.graph import build_graph
from app.conversational_ai.schemas import LLMExtraction
from app.conversational_ai.state import GraphDependencies
from app.core.config import AISettings


class _FakeRepo:
    def __init__(self, restaurants, menus):
        self._restaurants = restaurants
        self._menus = menus

    def known_cities(self):
        return ["Jaipur"]

    def canonical_city(self, city):
        return city

    def card_public(self, item):
        return dict(item)

    def get_restaurant_details(self, reference):
        ref = str(reference).casefold()
        for r in self._restaurants:
            if ref in {
                str(r["restaurant_id"]).casefold(),
                str(r["name"]).casefold(),
                str(r.get("slug") or "").casefold(),
            }:
                return {
                    "restaurant": dict(r),
                    "description": r.get("description") or "",
                    "opening_hours": {},
                    "booking_policy": {},
                    "menu": {"categories": [], "items": list(self._menus.get(r["restaurant_id"], []))},
                    "reviews": [],
                }
        return None

    def search_menu_items(self, *, restaurant_reference, **kwargs):
        details = self.get_restaurant_details(restaurant_reference)
        if not details:
            return {"found": False, "items": [], "total_items": 0}
        items = list(details["menu"]["items"])
        return {"found": bool(items), "items": items, "total_items": len(items)}


class _FakeAvailability:
    def __init__(self):
        self.calls = []

    def check(self, *, branch_slug, date, guests, table_type=None):
        self.calls.append({"branch_slug": branch_slug, "date": date, "guests": guests})
        if branch_slug == "the-johri":
            return {
                "slots": ["19:00", "20:00"],
                "table_count": 2,
                "available_table_count": 2,
                "tables": [
                    {
                        "table_id": "t_johri_c2",
                        "name": "C2",
                        "capacity": 2,
                        "type": "indoor_dining",
                        "price": 150.0,
                        "price_source": "override",
                        "available_slots": ["19:00", "20:00"],
                        "is_available": True,
                    },
                    {
                        "table_id": "t_johri_vip",
                        "name": "VIP1",
                        "capacity": 4,
                        "type": "private_room",
                        "price": 500.0,
                        "price_source": "override",
                        "available_slots": ["20:00"],
                        "is_available": True,
                    },
                ],
            }
        return {"slots": [], "table_count": 0, "available_table_count": 0, "tables": []}


class _ExtractResult:
    def __init__(self, extraction):
        self.extraction = extraction
        self.usage = {}


class _ReplyObj:
    def __init__(self, msg):
        self.message = msg
        self.follow_up_question = None
        self.follow_up_suggestions = []
        self.reasons = []


class _ReplyResult:
    def __init__(self, msg):
        self.reply = _ReplyObj(msg)
        self.usage = {}


class _ScriptedLLM:
    def __init__(self, extraction):
        self._extraction = extraction

    def extract(self, message, context=None, today=None):
        return _ExtractResult(self._extraction)

    def generate_reply(self, context):
        return _ReplyResult("Here are the matching results for The Johri.")


def _make_graph(extraction, availability):
    johri = {
        "restaurant_id": "65f000000000000000000001",
        "name": "The Johri",
        "slug": "the-johri",
        "city": "Jaipur",
        "area": "Johari Bazar",
        "has_tables": True,
        "reservation_enabled": True,
        "booking_url": "/restaurant/the-johri/book",
    }
    other = {
        "restaurant_id": "65f000000000000000000002",
        "name": "Other Bistro",
        "slug": "other-bistro",
        "city": "Jaipur",
        "area": "C-Scheme",
        "has_tables": True,
        "reservation_enabled": True,
        "booking_url": "/restaurant/other-bistro/book",
    }
    menus = {
        johri["restaurant_id"]: [
            {"item_id": "m1", "name": "Johri Dal Makhani", "price": 320.0, "food_type": "veg", "is_available": True}
        ],
        other["restaurant_id"]: [
            {"item_id": "m2", "name": "Other Pizza", "price": 450.0, "food_type": "veg", "is_available": True}
        ],
    }
    deps = GraphDependencies(
        settings=AISettings(),
        repo=_FakeRepo([johri, other], menus),
        llm=_ScriptedLLM(extraction),
        vector_adapter=None,
        ml_adapter=None,
        availability_client=availability,
        today_fn=lambda: date(2026, 12, 29),
    )
    return build_graph(deps)


def test_attachment_resolves_cheapest_available_table_for_attached_restaurant_only():
    avail = _FakeAvailability()
    graph = _make_graph(
        LLMExtraction(
            intent="availability_check",
            party_size=2,
            sort_by="price_asc",
            query_scope="table",
            # Deliberately NO restaurant_reference from LLM — must come from structured attachment!
            restaurant_reference=None,
        ),
        avail,
    )
    state = graph.invoke(
        {
            "user_id": "user_1",
            "conversation_id": "conv_attach_1",
            "message": "Find available tables at the cheapest price for 2 guests.",
            "attachments": [
                {
                    "type": "restaurant",
                    "restaurant_id": "65f000000000000000000001",
                    "restaurant_name": "The Johri",
                    "slug": "the-johri",
                }
            ],
        }
    )
    assert len(avail.calls) == 1
    assert avail.calls[0]["branch_slug"] == "the-johri"
    assert avail.calls[0]["guests"] == 2
    resp = state["response"]
    assert resp["response_type"] == "availability"
    assert len(resp["tables"]) >= 1
    assert resp["tables"][0]["name"] == "C2"
    assert resp["tables"][0]["restaurant_slug"] == "the-johri"


def test_attachment_resolves_menu_for_attached_restaurant_only():
    avail = _FakeAvailability()
    graph = _make_graph(
        LLMExtraction(
            intent="menu_search",
            query_scope="menu",
            restaurant_reference=None,
        ),
        avail,
    )
    state = graph.invoke(
        {
            "user_id": "user_1",
            "conversation_id": "conv_attach_2",
            "message": "Show me its menu.",
            "attachments": [
                {
                    "type": "restaurant",
                    "restaurant_id": "65f000000000000000000001",
                    "restaurant_name": "The Johri",
                    "slug": "the-johri",
                }
            ],
        }
    )
    resp = state["response"]
    assert resp["response_type"] == "menu"
    assert len(resp["menu_items"]) == 1
    assert resp["menu_items"][0]["name"] == "Johri Dal Makhani"
