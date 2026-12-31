"""Mandatory regression tests for Table Price Intelligence.

Tests the exact production failure:
  "give me the least price table on 'the johri'"
even when Gemini misclassifies it as `availability_check` and stale
previous_preferences contain party_size=2, preferred_time="14:00".
"""
from __future__ import annotations

import re
from datetime import date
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
                if value is None or not pat.search(str(value)):
                    return False
            if "$ne" in cond and value == cond["$ne"]:
                return False
            if "$nin" in cond and value in cond["$nin"]:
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


JOHRI_ID = ObjectId("650000000000000000000501")


def _make_repo(*, tables: list[dict[str, Any]] | None = None) -> RestaurantRepository:
    default_tables = [
        {
            "_id": ObjectId("650000000000000000000601"),
            "branch": JOHRI_ID,
            "tableCode": "T-1",
            "displayName": "Courtyard Table 1",
            "capacity": 4,
            "type": "outdoor_dining",
            "floorLabel": "Ground",
            "sectionLabel": "Courtyard",
            "features": ["outdoor"],
            "status": "available",
            "isActive": True,
            "isDeleted": False,
            "requiresDeposit": True,
            "minimumSpend": 500,
            "priceSource": "override",
            "resolvedPrice": 120,
            "tablePriceOverride": 120,
        },
        {
            "_id": ObjectId("650000000000000000000602"),
            "branch": JOHRI_ID,
            "tableCode": "T-2",
            "displayName": "Indoor Booth 2",
            "capacity": 2,
            "type": "indoor_dining",
            "floorLabel": "Ground",
            "sectionLabel": "Main Hall",
            "features": ["charging_port"],
            "status": "available",
            "isActive": True,
            "isDeleted": False,
            "requiresDeposit": False,
            "minimumSpend": 0,
            "priceSource": "dining_area",
            "resolvedPrice": 50,
        },
        {
            "_id": ObjectId("650000000000000000000603"),
            "branch": JOHRI_ID,
            "tableCode": "T-3",
            "displayName": "Heritage Corner",
            "capacity": 4,
            "type": "indoor_dining",
            "floorLabel": "First",
            "sectionLabel": "Heritage",
            "features": ["window"],
            "status": "available",
            "isActive": True,
            "isDeleted": False,
            "requiresDeposit": False,
            "minimumSpend": 0,
            "priceSource": "section",
            "resolvedPrice": 70,
        },
        {
            "_id": ObjectId("650000000000000000000604"),
            "branch": JOHRI_ID,
            "tableCode": "T-4",
            "capacity": 6,
            "type": "private_room",
            "status": "available",
            "isActive": True,
            "isDeleted": False,
            "requiresDeposit": False,
            "minimumSpend": 0,
            "priceSource": "none",
            "resolvedPrice": 0,
        },
    ]
    return RestaurantRepository(
        _FakeDB(
            {
                "discoveryrestaurants": [
                    {
                        "_id": ObjectId("650000000000000000000401"),
                        "restaurantId": JOHRI_ID,
                        "name": "The Johri",
                        "slug": "the-johri",
                        "city": "Mumbai",
                        "area": "Hughes Road",
                        "cuisines": ["Indian", "Vegetarian"],
                        "averageRating": 3.7,
                        "totalReviews": 1,
                        "hasTables": True,
                        "reservationEnabled": True,
                        "status": "approved",
                        "isActive": True,
                        "isDeleted": False,
                    }
                ],
                "restaurantbranches": [{"_id": JOHRI_ID, "branchName": "The Johri", "openingHours": {}}],
                "tables": default_tables if tables is None else tables,
            }
        )
    )


class _StubVector:
    def retrieve(self, *args, **kwargs):
        return []


class _StubML:
    def rank(self, *args, **kwargs):
        return {"scores": {}, "mode": "structured_fallback", "ml_used": False, "fallback_reason": "none"}


class _RecordingAvailability:
    def __init__(self):
        self.calls: list[dict[str, Any]] = []

    def check(self, *, branch_slug, date, guests, table_type=None):
        self.calls.append({"branch_slug": branch_slug, "date": date, "guests": guests})
        return {
            "slots": ["13:00", "13:45", "14:30"],
            "table_count": 2,
            "available_table_count": 2,
            "tables": [
                {"table_id": "t1", "name": "T-1", "capacity": 4, "type": "outdoor_dining", "price": 120.0, "price_source": "override", "is_available": True, "available_slots": ["13:00"]},
                {"table_id": "t2", "name": "T-2", "capacity": 2, "type": "indoor_dining", "price": 50.0, "price_source": "dining_area", "is_available": True, "available_slots": ["13:00"]},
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
        r.reply = LLMReply(message="ok", reasons=[])
        return r


def _build(repo, availability, extraction):
    return build_graph(
        GraphDependencies(
            settings=AISettings(rag_enabled=False),
            repo=repo,
            llm=_StubLLM(extraction),
            vector_adapter=_StubVector(),
            ml_adapter=_StubML(),
            availability_client=availability,
            today_fn=lambda: date(2026, 12, 28),
        )
    )


def test_exact_least_price_table_query_routes_to_table_pricing_not_availability():
    repo = _make_repo()
    avail = _RecordingAvailability()
    # Even when Gemini misclassifies this as availability_check and prior turn had 2 guests @ 14:00:
    graph = _build(
        repo,
        avail,
        LLMExtraction(intent="availability_check", restaurant_reference="The Johri"),
    )
    res = graph.invoke(
        {
            "message": "give me the least price table on 'the johri'",
            "conversation_id": "conv_tbl_001",
            "user_id": "u1",
            "correlation_id": "corr-tbl-1",
            "previous_preferences": {"city": "Mumbai", "area": "Hughes Road", "party_size": 2, "preferred_time": "14:00"},
        }
    )
    assert res["route"] == "table_pricing"
    assert avail.calls == []  # MUST NOT invoke availability bridge
    resp = res["response"]
    assert resp["recommendations"] == []  # Table card, NOT restaurant card
    assert len(resp["tables"]) == 1
    assert resp["tables"][0]["name"] == "T-2"
    assert resp["tables"][0]["price"] == 50.0
    assert resp["tables"][0]["capacity"] == 2
    assert "₹50" in resp["message"]
    assert "T-2" in resp["message"] or "Indoor Booth 2" in resp["message"]


def test_tables_between_50_and_70_and_most_expensive_and_compare():
    repo = _make_repo()
    avail = _RecordingAvailability()

    # Range query
    g_range = _build(repo, avail, LLMExtraction(intent="budget_search", restaurant_reference="The Johri"))
    r_range = g_range.invoke({"message": "Show me tables between ₹50 and ₹70 at The Johri", "conversation_id": "conv_tbl_002", "user_id": "u1", "correlation_id": "c2"})
    assert r_range["route"] == "table_pricing"
    assert [t["name"] for t in r_range["response"]["tables"]] == ["T-2", "T-3"]

    # Most expensive query
    g_max = _build(repo, avail, LLMExtraction(intent="budget_search", restaurant_reference="The Johri"))
    r_max = g_max.invoke({"message": "Give me the most expensive table at The Johri", "conversation_id": "conv_tbl_003", "user_id": "u1", "correlation_id": "c3"})
    assert r_max["route"] == "table_pricing"
    assert len(r_max["response"]["tables"]) == 1
    assert r_max["response"]["tables"][0]["name"] == "T-1"
    assert r_max["response"]["tables"][0]["price"] == 120.0

    # Compare cheapest two tables
    g_cmp = _build(repo, avail, LLMExtraction(intent="budget_search", restaurant_reference="The Johri"))
    r_cmp = g_cmp.invoke({"message": "Compare the cheapest two tables at The Johri", "conversation_id": "conv_tbl_004", "user_id": "u1", "correlation_id": "c4"})
    assert r_cmp["route"] == "table_pricing"
    assert [t["name"] for t in r_cmp["response"]["tables"]] == ["T-2", "T-3"]
    assert avail.calls == []


def test_availability_and_combined_cheapest_available_follow_availability_path():
    repo = _make_repo()
    avail = _RecordingAvailability()

    g_avail = _build(repo, avail, LLMExtraction(intent="availability_check", restaurant_reference="The Johri", party_size=2))
    r_avail = g_avail.invoke({"message": "Show available tables for two guests at The Johri", "conversation_id": "conv_tbl_005", "user_id": "u1", "correlation_id": "c5"})
    assert r_avail["route"] == "availability"
    assert len(avail.calls) == 1

    g_comb = _build(repo, avail, LLMExtraction(intent="availability_check", restaurant_reference="The Johri", party_size=2, preferred_time="13:00"))
    r_comb = g_comb.invoke({"message": "Cheapest available table for two guests at 1 PM at The Johri", "conversation_id": "conv_tbl_006", "user_id": "u1", "correlation_id": "c6"})
    assert r_comb["route"] == "availability"
    assert len(avail.calls) == 2
    assert len(r_comb["response"]["tables"]) == 1
    assert r_comb["response"]["tables"][0]["name"] == "T-2"
    assert r_comb["response"]["tables"][0]["price"] == 50.0


def test_missing_table_pricing_reported_honestly():
    repo = _make_repo(
        tables=[
            {
                "_id": ObjectId("650000000000000000000699"),
                "branch": JOHRI_ID,
                "tableCode": "U-1",
                "capacity": 4,
                "type": "indoor_dining",
                "status": "available",
                "isActive": True,
                "isDeleted": False,
                "priceSource": "none",
                "resolvedPrice": 0,
            }
        ]
    )
    avail = _RecordingAvailability()
    graph = _build(repo, avail, LLMExtraction(intent="availability_check", restaurant_reference="The Johri"))
    res = graph.invoke({"message": "give me the least price table on 'the johri'", "conversation_id": "conv_tbl_007", "user_id": "u1", "correlation_id": "c7"})
    assert res["route"] == "table_pricing"
    assert res["response"]["tables"][0]["price"] is None
    assert "not configured" in res["response"]["message"].lower()
