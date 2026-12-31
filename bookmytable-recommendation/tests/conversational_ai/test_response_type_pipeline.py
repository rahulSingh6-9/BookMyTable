"""Mandatory 12-query regression test for the discriminated response_type pipeline.

Proves that every query type returns the EXACT response_type and payload array
with zero leaking of restaurant recommendation cards onto menu / table / timings /
availability turns.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any

from bson import ObjectId

from app.conversational_ai.graph import build_graph
from app.conversational_ai.schemas import LLMExtraction, LLMReply
from app.conversational_ai.state import GraphDependencies
from app.core.config import AISettings
from app.data.repositories.restaurant_repository import RestaurantRepository


def _matches(doc: dict[str, Any], query: dict[str, Any]) -> bool:
    for key, cond in query.items():
        if key == "$and":
            if not all(_matches(doc, sub) for sub in cond):
                return False
            continue
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
            continue
        value = doc.get(key)
        if isinstance(cond, dict):
            if "$regex" in cond:
                flags = re.IGNORECASE if "i" in cond.get("$options", "") else 0
                pat = re.compile(cond["$regex"], flags)
                if isinstance(value, list):
                    if not any(pat.search(str(v)) for v in value):
                        return False
                elif value is None or not pat.search(str(value)):
                    return False
            if "$in" in cond:
                allowed = cond["$in"]
                if isinstance(value, list):
                    if not any(v in allowed for v in value):
                        return False
                elif value not in allowed:
                    return False
            if "$nin" in cond and value in cond["$nin"]:
                return False
            if "$ne" in cond and value == cond["$ne"]:
                return False
            if "$gte" in cond and (value is None or value < cond["$gte"]):
                return False
        elif value != cond:
            return False
    return True


class _FakeCursor(list):
    def sort(self, spec: Any, direction: int = 1):
        return self

    def limit(self, n: int):
        return _FakeCursor(self[:n])


class _FakeCollection:
    def __init__(self, docs: list[dict[str, Any]] | None = None):
        self.docs = [dict(d) for d in (docs or [])]

    def find(self, query: dict[str, Any], projection: dict[str, Any] | None = None):
        return _FakeCursor([dict(d) for d in self.docs if _matches(d, query)])

    def find_one(self, query: dict[str, Any], projection: dict[str, Any] | None = None):
        for d in self.docs:
            if _matches(d, query):
                return dict(d)
        return None

    def distinct(self, field: str, query: dict[str, Any]):
        return sorted({d.get(field) for d in self.docs if _matches(d, query) and d.get(field)})


class _FakeDB:
    def __init__(self, collections: dict[str, list[dict[str, Any]]]):
        self._cols = {k: _FakeCollection(v) for k, v in collections.items()}

    def __getitem__(self, name: str):
        return self._cols.setdefault(name, _FakeCollection())


JOHRI_ID = ObjectId("650000000000000000000801")
CAT_DESSERT = ObjectId("650000000000000000000901")
CAT_MAINS = ObjectId("650000000000000000000902")


def _make_repo() -> RestaurantRepository:
    return RestaurantRepository(
        _FakeDB(
            {
                "discoveryrestaurants": [
                    {
                        "_id": ObjectId("650000000000000000000701"),
                        "restaurantId": JOHRI_ID,
                        "name": "The Johri",
                        "slug": "the-johri",
                        "city": "Mumbai",
                        "area": "Hughes Road",
                        "addressLine1": "118, Dharam Palace, Hughes Road, Mumbai",
                        "cuisines": ["Indian", "Desserts", "Vegetarian"],
                        "averageRating": 3.7,
                        "totalReviews": 1,
                        "hasMenu": True,
                        "hasTables": True,
                        "reservationEnabled": True,
                        "status": "approved",
                        "isActive": True,
                        "isDeleted": False,
                    }
                ],
                "restaurantbranches": [
                    {
                        "_id": JOHRI_ID,
                        "branchName": "The Johri",
                        "openingHours": {
                            "mon": {"open": 600, "close": 1380, "isClosed": False},
                            "tue": {"open": 600, "close": 1380, "isClosed": False},
                            "wed": {"open": 600, "close": 1380, "isClosed": False},
                            "thu": {"open": 600, "close": 1380, "isClosed": False},
                            "fri": {"open": 600, "close": 1440, "isClosed": False},
                            "sat": {"open": 600, "close": 1440, "isClosed": False},
                            "sun": {"open": 0, "close": 0, "isClosed": True},
                        },
                    }
                ],
                "menucategories": [
                    {"_id": CAT_DESSERT, "branch": JOHRI_ID, "name": "Desserts", "isActive": True, "order": 1},
                    {"_id": CAT_MAINS, "branch": JOHRI_ID, "name": "Mains", "isActive": True, "order": 2},
                ],
                "menuitems": [
                    {
                        "_id": ObjectId("650000000000000000001001"),
                        "branch": JOHRI_ID,
                        "category": CAT_DESSERT,
                        "name": "Mawa Kachori",
                        "description": "Traditional sweet pastry",
                        "price": 175,
                        "foodType": "veg",
                        "isAvailable": True,
                        "isActive": True,
                        "isRecommended": True,
                    },
                    {
                        "_id": ObjectId("650000000000000000001002"),
                        "branch": JOHRI_ID,
                        "category": CAT_MAINS,
                        "name": "Dal Baati",
                        "description": "Rajasthani classic",
                        "price": 320,
                        "foodType": "veg",
                        "isAvailable": True,
                        "isActive": True,
                    },
                    {
                        "_id": ObjectId("650000000000000000001003"),
                        "branch": JOHRI_ID,
                        "category": CAT_MAINS,
                        "name": "Laal Maas",
                        "description": "Spicy mutton curry",
                        "price": 450,
                        "foodType": "non_veg",
                        "isAvailable": True,
                        "isActive": True,
                    },
                ],
                "tables": [
                    {
                        "_id": ObjectId("650000000000000000001101"),
                        "branch": JOHRI_ID,
                        "tableCode": "T-1",
                        "displayName": "Indoor Table 1",
                        "capacity": 2,
                        "type": "indoor_dining",
                        "status": "available",
                        "isActive": True,
                        "isDeleted": False,
                        "priceSource": "dining_area",
                        "resolvedPrice": 50,
                    },
                    {
                        "_id": ObjectId("650000000000000000001102"),
                        "branch": JOHRI_ID,
                        "tableCode": "T-2",
                        "displayName": "Courtyard Table 2",
                        "capacity": 4,
                        "type": "outdoor_dining",
                        "features": ["outdoor"],
                        "status": "available",
                        "isActive": True,
                        "isDeleted": False,
                        "priceSource": "override",
                        "resolvedPrice": 70,
                        "tablePriceOverride": 70,
                    },
                    {
                        "_id": ObjectId("650000000000000000001103"),
                        "branch": JOHRI_ID,
                        "tableCode": "T-3",
                        "displayName": "Royal Room",
                        "capacity": 6,
                        "type": "private_room",
                        "status": "available",
                        "isActive": True,
                        "isDeleted": False,
                        "priceSource": "override",
                        "resolvedPrice": 150,
                        "tablePriceOverride": 150,
                    },
                ],
            }
        )
    )


class _StubVector:
    def retrieve(self, *args, **kwargs):
        return []


class _StubML:
    def rank(self, *args, **kwargs):
        return {"scores": {}, "mode": "structured_fallback", "ml_used": False, "fallback_reason": "none"}


class _StubAvailability:
    def __init__(self):
        self.calls: list[dict[str, Any]] = []

    def check(self, *, branch_slug, date, guests, table_type=None):
        self.calls.append({"branch_slug": branch_slug, "date": date, "guests": guests})
        return {
            "slots": ["13:00", "13:30", "19:00"],
            "table_count": 2,
            "available_table_count": 2,
            "tables": [
                {"table_id": "t1", "name": "T-1", "capacity": 2, "type": "indoor_dining", "price": 50.0, "price_source": "dining_area", "is_available": True, "available_slots": ["13:00"]},
                {"table_id": "t2", "name": "T-2", "capacity": 4, "type": "outdoor_dining", "price": 70.0, "price_source": "override", "is_available": True, "available_slots": ["13:00", "13:30"]},
            ],
        }


class _StubLLM:
    def __init__(self, extraction: LLMExtraction):
        self.extraction = extraction

    def extract(self, message, context=None, today=None):
        class _R:
            usage = {}
        r = _R()
        r.extraction = self.extraction
        return r

    def generate_reply(self, context):
        class _R:
            usage = {}
        r = _R()
        r.reply = LLMReply(message="Restaurant reply.", reasons=[])
        return r


def _run_turn(repo, avail, extraction, message, *, selected=None, prev_prefs=None):
    # Monday 2026-12-28 12:00 IST (06:30 UTC) -> The Johri is OPEN (10:00–23:00)
    graph = build_graph(
        GraphDependencies(
            settings=AISettings(rag_enabled=False),
            repo=repo,
            llm=_StubLLM(extraction),
            vector_adapter=_StubVector(),
            ml_adapter=_StubML(),
            availability_client=avail,
            today_fn=lambda: date(2026, 12, 28),
            now_fn=lambda: datetime(2026, 12, 28, 6, 30, tzinfo=timezone.utc),
        )
    )
    return graph.invoke(
        {
            "message": message,
            "conversation_id": "conv_rt_12",
            "user_id": "u1",
            "correlation_id": "corr-rt-12",
            "selected_restaurant": selected,
            "previous_preferences": prev_prefs or {},
        }
    )


def test_exact_12_query_response_type_sequence():
    repo = _make_repo()
    avail = _StubAvailability()

    # 1. Show me restaurants in Mumbai -> response_type: "restaurant"
    s1 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_discovery", city="Mumbai"), "Show me restaurants in Mumbai")
    r1 = s1["response"]
    assert r1["response_type"] == "restaurant"
    assert len(r1["recommendations"]) == 1
    assert r1["menu_items"] == []
    assert r1["tables"] == []
    assert r1["timings"] is None

    # 2. Show me The Johri menu -> response_type: "menu" (even if LLM says restaurant_details!)
    s2 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details", restaurant_reference="The Johri"), "Show me The Johri menu")
    r2 = s2["response"]
    assert r2["response_type"] == "menu"
    assert r2["recommendations"] == []
    assert len(r2["menu_items"]) == 3
    selected = s2["selected_restaurant"]

    # 3. Show vegetarian dishes at The Johri -> response_type: "menu" (filtered veg only)
    s3 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details", restaurant_reference="The Johri"), "Show vegetarian dishes at The Johri", selected=selected)
    r3 = s3["response"]
    assert r3["response_type"] == "menu"
    assert r3["recommendations"] == []
    assert {i["name"] for i in r3["menu_items"]} == {"Mawa Kachori", "Dal Baati"}

    # 4. Show me the cheapest dish at The Johri -> response_type: "menu" (limit=1, ₹175)
    s4 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details", restaurant_reference="The Johri"), "Show me the cheapest dish at The Johri", selected=selected)
    r4 = s4["response"]
    assert r4["response_type"] == "menu"
    assert r4["recommendations"] == []
    assert len(r4["menu_items"]) == 1
    assert r4["menu_items"][0]["name"] == "Mawa Kachori"
    assert r4["menu_items"][0]["price"] == 175.0

    # 5. Show me the tables at The Johri -> response_type: "table"
    s5 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details", restaurant_reference="The Johri"), "Show me the tables at The Johri", selected=selected)
    r5 = s5["response"]
    assert r5["response_type"] == "table"
    assert r5["recommendations"] == []
    assert len(r5["tables"]) == 3
    assert avail.calls == []

    # 6. Give me the cheapest table at The Johri -> response_type: "table" (limit=1, ₹50)
    s6 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details", restaurant_reference="The Johri"), "Give me the cheapest table at The Johri", selected=selected)
    r6 = s6["response"]
    assert r6["response_type"] == "table"
    assert r6["recommendations"] == []
    assert len(r6["tables"]) == 1
    assert r6["tables"][0]["name"] == "T-1"
    assert r6["tables"][0]["price"] == 50.0
    assert avail.calls == []

    # 7. Show tables between ₹50 and ₹70 -> response_type: "table"
    s7 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details"), "Show tables between ₹50 and ₹70", selected=selected)
    r7 = s7["response"]
    assert r7["response_type"] == "table"
    assert r7["recommendations"] == []
    assert [t["name"] for t in r7["tables"]] == ["T-1", "T-2"]

    # 8. Check timings -> response_type: "timings" (no restaurant card!)
    s8 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details"), "Check timings", selected=selected)
    r8 = s8["response"]
    assert r8["response_type"] == "timings"
    assert r8["recommendations"] == []
    assert r8["timings"]["restaurant_name"] == "The Johri"
    assert len(r8["timings"]["days"]) == 7

    # 9. Is The Johri open today? -> response_type: "timings", is_open_now=True (Mon 12:00 IST)
    s9 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details", restaurant_reference="The Johri"), "Is The Johri open today?", selected=selected)
    r9 = s9["response"]
    assert r9["response_type"] == "timings"
    assert r9["recommendations"] == []
    assert r9["timings"]["is_open_now"] is True
    assert r9["timings"]["current_day"] == "Monday"

    # 10. Check available tables for two guests at 1 PM -> response_type: "availability"
    s10 = _run_turn(
        repo,
        avail,
        LLMExtraction(intent="availability_check", party_size=2, preferred_time="13:00"),
        "Check available tables for two guests at 1 PM",
        selected=selected,
    )
    r10 = s10["response"]
    assert r10["response_type"] == "availability"
    assert r10["recommendations"] == []
    assert r10["availability"]["available"] is True
    assert len(avail.calls) == 1

    # 11. Show me the menu again -> response_type: "menu" (resolved from selected_restaurant)
    s11 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details"), "Show me the menu again", selected=selected)
    r11 = s11["response"]
    assert r11["response_type"] == "menu"
    assert r11["recommendations"] == []
    assert len(r11["menu_items"]) == 3

    # 12. Now show me the cheapest table -> response_type: "table" (resolved from selected_restaurant)
    s12 = _run_turn(repo, avail, LLMExtraction(intent="restaurant_details"), "Now show me the cheapest table", selected=selected)
    r12 = s12["response"]
    assert r12["response_type"] == "table"
    assert r12["recommendations"] == []
    assert len(r12["tables"]) == 1
    assert r12["tables"][0]["name"] == "T-1"
    assert r12["tables"][0]["price"] == 50.0


def test_screenshot_regressions_menues_typo_table_cards_and_multi_party_followup():
    repo = _make_repo()
    avail = _StubAvailability()

    # Image 1: "give me menues of the johri" (typo)
    s_menu = _run_turn(
        repo,
        avail,
        LLMExtraction(intent="restaurant_details", restaurant_reference="The Johri"),
        "give me menues of the johri",
    )
    assert s_menu["route"] == "menu"
    assert s_menu["response"]["response_type"] == "menu"
    assert s_menu["response"]["recommendations"] == []
    assert len(s_menu["response"]["menu_items"]) == 3
    selected = s_menu["selected_restaurant"]

    # Image 2: "give me the least price table on 'the johri' restaurant"
    s_least = _run_turn(
        repo,
        avail,
        LLMExtraction(intent="availability_check", restaurant_reference="The Johri"),
        "give me the least price table on 'the johri' restaurant",
    )
    assert s_least["route"] == "table_pricing"
    assert s_least["response"]["response_type"] == "table"
    assert s_least["response"]["recommendations"] == []
    assert len(s_least["response"]["tables"]) == 1
    assert s_least["response"]["tables"][0]["name"] == "T-1"
    assert avail.calls == []

    # Image 3: "give me table cards"
    s_cards = _run_turn(
        repo,
        avail,
        LLMExtraction(intent="restaurant_details"),
        "give me table cards",
        selected=selected,
    )
    assert s_cards["route"] == "table_pricing"
    assert s_cards["response"]["response_type"] == "table"
    assert s_cards["response"]["recommendations"] == []
    assert len(s_cards["response"]["tables"]) == 3

    # Multi-party follow-up: "Show available tables at The Johri" -> "2 and 4 both"
    s_ask = _run_turn(
        repo,
        avail,
        LLMExtraction(intent="availability_check", restaurant_reference="The Johri"),
        "Show available tables at The Johri",
    )
    assert s_ask["pending_clarification"]["intent"] == "availability_check"

    graph = build_graph(
        GraphDependencies(
            settings=AISettings(rag_enabled=False),
            repo=repo,
            llm=_StubLLM(LLMExtraction(intent="general_conversation")),
            vector_adapter=_StubVector(),
            ml_adapter=_StubML(),
            availability_client=avail,
            today_fn=lambda: date(2026, 12, 28),
            now_fn=lambda: datetime(2026, 12, 28, 6, 30, tzinfo=timezone.utc),
        )
    )
    s_both = graph.invoke(
        {
            "message": "2 and 4 both",
            "conversation_id": "conv_rt_multi",
            "user_id": "u1",
            "correlation_id": "corr-multi",
            "selected_restaurant": selected,
            "pending_clarification": s_ask["pending_clarification"],
        }
    )
    assert s_both["route"] == "availability"
    assert s_both["response"]["response_type"] == "availability"
    assert s_both["response"]["recommendations"] == []
    by_size = s_both["response"]["availability"]["by_party_size"]
    assert [e["guests"] for e in by_size] == [2, 4]
    assert [c["guests"] for c in avail.calls] == [2, 4]
    assert "2 guests" in s_both["response"]["message"]
    assert "4 guests" in s_both["response"]["message"]

