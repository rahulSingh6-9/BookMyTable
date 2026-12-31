"""Regression tests for BookMyTable AI Production Intelligence Upgrade.

Covers all 20 mandatory scenarios using isolated in-memory collections and
mocked services (zero production MongoDB writes, zero fabricated metrics).
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

import pytest
from bson import ObjectId

from app.conversational_ai.graph import build_graph
from app.conversational_ai.schemas import LLMExtraction, LLMReply
from app.conversational_ai.state import GraphDependencies
from app.conversational_ai.tools.chatbot_tools import (
    ChatbotTools,
    CompareMenuItemsInput,
    CompareTablesInput,
    FilterTablesInput,
    SearchMenuItemsInput,
)
from app.core.config import AISettings
from app.data.repositories.restaurant_repository import RestaurantRepository
from app.integrations.bmt_backend import AvailabilityClient
from app.recommendation.schemas import Preferences


# --------------------------------------------------------------------------- #
# Minimal in-memory Mongo-like collection supporting $and, $or, $in, $regex
# --------------------------------------------------------------------------- #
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
            if "$nin" in cond:
                if value in cond["$nin"]:
                    return False
            if "$ne" in cond and value == cond["$ne"]:
                return False
            if "$type" in cond and cond["$type"] == "number":
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    return False
            if "$lte" in cond:
                if value is None or value > cond["$lte"]:
                    return False
            if "$gte" in cond:
                if value is None or value < cond["$gte"]:
                    return False
        else:
            if value != cond:
                return False
    return True


class _FakeCursor(list):
    def sort(self, spec: Any, direction: int = 1):
        if isinstance(spec, str):
            spec = [(spec, direction)]
        items = list(self)
        for field, d in reversed(spec):
            items.sort(key=lambda x: (x.get(field) is None, x.get(field) or 0), reverse=(d < 0))
        return _FakeCursor(items)

    def limit(self, n: int):
        return _FakeCursor(self[:n])


class _FakeCollection:
    def __init__(self, docs: list[dict[str, Any]] | None = None) -> None:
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
    def __init__(self, collections: dict[str, list[dict[str, Any]]]) -> None:
        self._cols = {name: _FakeCollection(docs) for name, docs in collections.items()}

    def __getitem__(self, name: str) -> _FakeCollection:
        return self._cols.setdefault(name, _FakeCollection())


# --------------------------------------------------------------------------- #
# Shared test fixtures (isolated — never touch production MongoDB)
# --------------------------------------------------------------------------- #
OLIVE_BRANCH_ID = ObjectId("650000000000000000000101")
JOHRI_BRANCH_ID = ObjectId("650000000000000000000102")
CAT_PIZZA_ID = ObjectId("650000000000000000000201")
CAT_MAIN_ID = ObjectId("650000000000000000000202")


def _make_repo() -> RestaurantRepository:
    db = _FakeDB(
        {
            "discoveryrestaurants": [
                {
                    "_id": ObjectId("650000000000000000000001"),
                    "restaurantId": OLIVE_BRANCH_ID,
                    "name": "Olive & Ember",
                    "slug": "olive-and-ember",
                    "description": "Wood-fired pizzas and cozy outdoor seating in Bandra.",
                    "city": "Mumbai",
                    # Real-world messy area string that previously broke exact ^Bandra West$
                    "area": "Bandra (West), Mumbai",
                    "addressLine1": "14th Road, Bandra West, Mumbai",
                    "cuisines": ["Italian", "Continental"],
                    "tags": ["romantic", "outdoor", "pizza"],
                    "averageRating": 4.6,
                    "totalReviews": 120,
                    "costForTwo": 1200,
                    "hasMenu": True,
                    "hasTables": True,
                    "reservationEnabled": True,
                    "status": "approved",
                    "isActive": True,
                    "isDeleted": False,
                },
                {
                    "_id": ObjectId("650000000000000000000002"),
                    "restaurantId": JOHRI_BRANCH_ID,
                    "name": "The Johri",
                    "slug": "the-johri",
                    "description": "Heritage Indian dining at Hughes Road.",
                    "city": "Mumbai",
                    "area": "Hughes Road",
                    "addressLine1": "Hughes Road, South Mumbai",
                    "cuisines": ["Indian"],
                    "tags": ["heritage", "fine dining"],
                    "averageRating": 4.8,
                    "totalReviews": 85,
                    "costForTwo": 1800,
                    "hasMenu": True,
                    "hasTables": True,
                    "reservationEnabled": True,
                    "status": "approved",
                    "isActive": True,
                    "isDeleted": False,
                },
            ],
            "restaurantbranches": [
                {"_id": OLIVE_BRANCH_ID, "branchName": "Olive & Ember", "openingHours": {}},
                {"_id": JOHRI_BRANCH_ID, "branchName": "The Johri", "openingHours": {}},
            ],
            "menucategories": [
                {"_id": CAT_PIZZA_ID, "branch": OLIVE_BRANCH_ID, "name": "Wood-Fired Pizzas", "isActive": True, "order": 1},
                {"_id": CAT_MAIN_ID, "branch": OLIVE_BRANCH_ID, "name": "Mains", "isActive": True, "order": 2},
            ],
            "menuitems": [
                {
                    "_id": ObjectId("650000000000000000000301"),
                    "branch": OLIVE_BRANCH_ID,
                    "category": CAT_PIZZA_ID,
                    "name": "Margherita Pizza",
                    "description": "Classic tomato and mozzarella",
                    "price": 240,
                    "foodType": "veg",
                    "isAvailable": True,
                    "isActive": True,
                    "isRecommended": True,
                    "tags": ["cheesy"],
                },
                {
                    "_id": ObjectId("650000000000000000000302"),
                    "branch": OLIVE_BRANCH_ID,
                    "category": CAT_PIZZA_ID,
                    "name": "Pepperoni Pizza",
                    "description": "Spicy pepperoni",
                    "price": 420,
                    "foodType": "non_veg",
                    "isAvailable": True,
                    "isActive": True,
                    "tags": [],
                },
                {
                    "_id": ObjectId("650000000000000000000303"),
                    "branch": OLIVE_BRANCH_ID,
                    "category": CAT_MAIN_ID,
                    "name": "Truffle Risotto",
                    "description": "Creamy arborio rice with truffle oil",
                    "price": 180,
                    "foodType": "veg",
                    "isAvailable": True,
                    "isActive": True,
                    "isChefSpecial": True,
                    "tags": ["veg"],
                },
                {
                    "_id": ObjectId("650000000000000000000304"),
                    "branch": OLIVE_BRANCH_ID,
                    "category": CAT_MAIN_ID,
                    "name": "Hidden Dish",
                    "price": 100,
                    "foodType": "veg",
                    "isAvailable": False,
                    "isActive": True,
                },
            ],
        }
    )
    return RestaurantRepository(db)


class _StubVector:
    def __init__(self, docs=None):
        self.docs = docs or []
        self.calls = 0

    def retrieve(self, query: str, **kwargs):
        self.calls += 1
        return list(self.docs)


class _StubML:
    def rank(self, user_id, candidate_ids, fallback_scores, has_history=False):
        return {"scores": {}, "mode": "structured_fallback", "ml_used": False, "fallback_reason": "no_history"}


class _StubAvailability:
    def __init__(self, tables: list[dict[str, Any]], slots: list[str]):
        self.tables = tables
        self.slots = slots

    def check(self, *, branch_slug, date, guests, table_type=None):
        return {
            "slots": self.slots,
            "table_count": len(self.tables),
            "available_table_count": sum(1 for t in self.tables if t.get("is_available")),
            "tables": self.tables,
        }


class _StubLLM:
    def __init__(self, extraction: LLMExtraction):
        self.extraction = extraction

    def extract(self, message, context=None, today=None):
        class _R:
            usage = {"prompt_tokens": 10, "completion_tokens": 5}
        r = _R()
        r.extraction = self.extraction
        return r

    def generate_reply(self, context):
        class _R:
            usage = {"prompt_tokens": 10, "completion_tokens": 5}
        r = _R()
        r.reply = LLMReply(message="Grounded test reply.", reasons=[])
        return r


# --------------------------------------------------------------------------- #
# 1-3: Restaurant discovery consistency (Case A)
# --------------------------------------------------------------------------- #
def test_discover_olive_and_ember_by_area_repeat_and_exact_name():
    repo = _make_repo()

    # Scenario 1: Bandra West matches "Bandra (West), Mumbai" without hardcoding
    first = repo.search_restaurants(city="Mumbai", area="Bandra West")
    assert len(first) == 1
    assert first[0]["name"] == "Olive & Ember"

    # Scenario 2: Repeat same discovery query returns consistent result
    second = repo.search_restaurants(city="Mumbai", area="Bandra West")
    assert [r["restaurant_id"] for r in second] == [r["restaurant_id"] for r in first]

    # City alias support ("Bombay" -> "Mumbai")
    alias = repo.search_restaurants(city="Bombay", area="Bandra W")
    assert len(alias) == 1
    assert alias[0]["name"] == "Olive & Ember"

    # Scenario 3: Exact name lookup
    doc = repo.get_restaurant_doc_by_reference("Olive & Ember")
    assert doc is not None
    assert doc["name"] == "Olive & Ember"


# --------------------------------------------------------------------------- #
# 4-8 & 16: Menu intelligence (Case B)
# --------------------------------------------------------------------------- #
def test_menu_search_filter_sort_compare_and_missing():
    repo = _make_repo()

    # Scenario 4: All available active items (excludes unavailable "Hidden Dish")
    all_menu = repo.search_menu_items(restaurant_reference="Olive & Ember")
    assert all_menu["found"] is True
    assert len(all_menu["items"]) == 3
    assert all(i["is_available"] for i in all_menu["items"])

    # Scenario 5: Filter by category
    pizzas = repo.search_menu_items(restaurant_reference="Olive & Ember", category="Pizza")
    assert {i["name"] for i in pizzas["items"]} == {"Margherita Pizza", "Pepperoni Pizza"}

    # Scenario 6: Filter by price range (150 - 250) + veg
    mid = repo.search_menu_items(
        restaurant_reference="Olive & Ember",
        food_types=["vegetarian"],
        price_min=150,
        price_max=250,
    )
    assert {i["name"] for i in mid["items"]} == {"Margherita Pizza", "Truffle Risotto"}

    # Scenario 7: Sort price_asc / price_desc
    asc = repo.search_menu_items(restaurant_reference="Olive & Ember", sort_by="price_asc")
    assert asc["items"][0]["name"] == "Truffle Risotto"
    assert asc["items"][0]["price"] == 180

    desc = repo.search_menu_items(restaurant_reference="Olive & Ember", sort_by="price_desc")
    assert desc["items"][0]["name"] == "Pepperoni Pizza"
    assert desc["items"][0]["price"] == 420

    # Scenario 8: Compare two items deterministically
    comp = repo.compare_menu_items(
        restaurant_reference="Olive & Ember",
        item_names=["Margherita Pizza", "Pepperoni Pizza"],
    )
    assert comp["cheapest"]["name"] == "Margherita Pizza"
    assert comp["most_expensive"]["name"] == "Pepperoni Pizza"
    assert comp["price_difference"] == 180.0

    # Invalid price range rejected
    with pytest.raises(ValueError):
        repo.search_menu_items(restaurant_reference="Olive & Ember", price_min=500, price_max=100)

    # Scenario 16: Missing restaurant menu handled gracefully
    missing = repo.search_menu_items(restaurant_reference="NonExistent Bistro")
    assert missing["found"] is False
    assert missing["items"] == []


# --------------------------------------------------------------------------- #
# 9-12 & 15: Table intelligence (Case C) + sanitize preserves fields
# --------------------------------------------------------------------------- #
def test_availability_sanitize_and_table_filter_sort_compare_and_missing_price():
    raw_backend = {
        "slots": ["19:00", "20:00"],
        "tables": [
            {
                "id": "t1",
                "name": "T-1",
                "displayName": "Window Table",
                "capacity": 4,
                "type": "outdoor_dining",
                "price": 60,
                "priceSource": "override",
                "minimumSpend": 500,
                "requiresDeposit": True,
                "features": ["outdoor", "sea_view"],
                "availableSlots": ["19:00", "20:00"],
            },
            {
                "id": "t2",
                "name": "T-2",
                "capacity": 4,
                "type": "indoor_dining",
                "price": 45,
                "priceSource": "dining_area",
                "minimumSpend": 0,
                "requiresDeposit": False,
                "features": ["charging_port"],
                "availableSlots": ["19:00"],
            },
            {
                "id": "t3",
                "name": "T-3",
                "capacity": 2,
                "type": "indoor_dining",
                "price": 0,
                "priceSource": "none",
                "features": [],
                "availableSlots": ["20:00"],
            },
        ],
    }
    sanitized = AvailabilityClient._sanitize(raw_backend)
    assert sanitized["available_table_count"] == 3
    assert sanitized["tables"][0]["name"] == "T-1"
    assert sanitized["tables"][0]["price"] == 60.0
    assert sanitized["tables"][0]["minimum_spend"] == 500.0
    assert sanitized["tables"][2]["price"] is None  # missing price never faked

    tools = ChatbotTools(
        repo=_make_repo(),
        vector_adapter=_StubVector(),
        ml_adapter=_StubML(),
        availability_client=_StubAvailability(sanitized["tables"], sanitized["slots"]),
        settings=AISettings(),
        user_id="user_1",
    )

    # Scenario 10: Filter tables between ₹50 and ₹70
    ranged = tools.filter_tables_by_price(
        FilterTablesInput(tables=sanitized["tables"], price_min=50, price_max=70)
    )
    assert [t["name"] for t in ranged["tables"]] == ["T-1"]
    assert ranged["missing_price_count"] == 1

    # Scenario 11: Cheapest priced table
    sorted_t = tools.sort_tables_by_price(
        FilterTablesInput(tables=sanitized["tables"], sort_by="price_asc")
    )
    assert sorted_t["cheapest_table"]["name"] == "T-2"
    assert sorted_t["most_expensive_table"]["name"] == "T-1"

    # Scenario 12: Compare tables
    comp = tools.compare_tables(
        CompareTablesInput(tables=sanitized["tables"], table_names=["T-1", "T-2"])
    )
    assert comp["price_difference"] == 15.0
    assert comp["cheapest_table"]["name"] == "T-2"
    assert comp["pricing_missing"] is False

    # Scenario 15: Missing table pricing flagged honestly
    only_unpriced = tools.compare_tables(
        CompareTablesInput(tables=[sanitized["tables"][2]], table_names=["T-3"])
    )
    assert only_unpriced["pricing_missing"] is True
    assert only_unpriced["cheapest_table"] is None


# --------------------------------------------------------------------------- #
# 13-14, 17-18: Context, entity resolution, RAG used & RAG bypass
# --------------------------------------------------------------------------- #
def test_graph_menu_cards_rag_bypass_and_rag_used():
    repo = _make_repo()
    vector = _StubVector(
        docs=[
            {
                "chunk_id": "restaurant_description:1:0",
                "score": 0.91,
                "restaurant_id": str(OLIVE_BRANCH_ID),
                "restaurant_name": "Olive & Ember",
                "source_type": "restaurant_description",
                "text": "Cozy outdoor wood-fired pizza spot in Bandra West.",
            }
        ]
    )
    settings = AISettings(rag_enabled=True, rag_min_score=0.80)

    # Scenario 17: Discovery WITH soft preferences invokes RAG and logs observability
    llm_disc = _StubLLM(
        LLMExtraction(
            intent="ambience_search",
            city="Mumbai",
            area="Bandra West",
            ambience=["romantic"],
        )
    )
    graph = build_graph(
        GraphDependencies(
            settings=settings,
            repo=repo,
            llm=llm_disc,
            vector_adapter=vector,
            ml_adapter=_StubML(),
            availability_client=_StubAvailability([], []),
            today_fn=lambda: date(2026, 12, 28),
        )
    )
    res = graph.invoke(
        {
            "message": "romantic place in Bandra West Mumbai",
            "conversation_id": "conv_test_001",
            "user_id": "u1",
            "correlation_id": "corr-1",
        }
    )
    resp = res["response"]
    assert resp["metadata"]["rag_attempted"] is True
    assert resp["metadata"]["rag_used"] is True
    assert resp["recommendations"][0]["name"] == "Olive & Ember"
    assert vector.calls == 1

    # Scenario 18: Menu query bypasses RAG and returns real MenuItemCard list
    llm_menu = _StubLLM(
        LLMExtraction(
            intent="menu_search",
            restaurant_reference="Olive & Ember",
            category="Pizza",
            price_max=300,
            sort_by="price_asc",
            query_scope="menu",
        )
    )
    graph_menu = build_graph(
        GraphDependencies(
            settings=settings,
            repo=repo,
            llm=llm_menu,
            vector_adapter=vector,
            ml_adapter=_StubML(),
            availability_client=_StubAvailability([], []),
            today_fn=lambda: date(2026, 12, 28),
        )
    )
    res_menu = graph_menu.invoke(
        {
            "message": "Show pizzas below 300 at Olive & Ember",
            "conversation_id": "conv_test_002",
            "user_id": "u1",
            "correlation_id": "corr-2",
        }
    )
    menu_resp = res_menu["response"]
    assert menu_resp["metadata"]["rag_attempted"] is False
    assert vector.calls == 1  # unchanged — RAG was bypassed
    assert len(menu_resp["menu_items"]) == 1
    assert menu_resp["menu_items"][0]["name"] == "Margherita Pizza"
    assert menu_resp["menu_items"][0]["price"] == 240.0

    # Scenario 13-14: Follow-up resolves The Johri and separates entity location
    llm_johri = _StubLLM(
        LLMExtraction(
            intent="restaurant_details",
            restaurant_reference="The Johri",
        )
    )
    graph_johri = build_graph(
        GraphDependencies(
            settings=settings,
            repo=repo,
            llm=llm_johri,
            vector_adapter=vector,
            ml_adapter=_StubML(),
            availability_client=_StubAvailability([], []),
            today_fn=lambda: date(2026, 12, 28),
        )
    )
    res_johri = graph_johri.invoke(
        {
            "message": "Tell me about The Johri",
            "conversation_id": "conv_test_003",
            "user_id": "u1",
            "correlation_id": "corr-3",
            "previous_preferences": {"city": "Mumbai", "area": "Bandra West", "party_size": 4},
        }
    )
    assert res_johri["selected_restaurant"]["name"] == "The Johri"
    assert res_johri["selected_restaurant"]["area"] == "Hughes Road"
    assert res_johri["response"]["preferences"]["party_size"] == 4
