"""Shared fakes for the AI Restaurant Discovery test-suite.

Nothing in this module touches MongoDB, Atlas, Redis, Gemini, torch or the
Node backend. Every fake mirrors the small interface the workflow actually
depends on so the tests exercise the real graph/runtime/router code.
"""
from __future__ import annotations

import copy
import re
from datetime import date, datetime, timezone
from typing import Any, Callable

from ai.config import AISettings
from ai.errors import AvailabilityUnavailableError, MLUnavailableError, RetrievalUnavailableError
from ai.gemini_client import ExtractionResult, ReplyResult
from ai.schemas import LLMExtraction, LLMReason, LLMReply

# --------------------------------------------------------------------------- #
# Restaurant fixtures (realistic shape returned by RestaurantRepository)
# --------------------------------------------------------------------------- #
R1 = "64b7f0c2a1b2c3d4e5f60001"  # Olive & Ember (Jaipur, Italian)
R2 = "64b7f0c2a1b2c3d4e5f60002"  # Spice Route (Jaipur, North Indian)
R3 = "64b7f0c2a1b2c3d4e5f60003"  # Kota Biryani House (Kota, Biryani)
R4 = "64b7f0c2a1b2c3d4e5f60004"  # Mumbai Coastal Grill (Mumbai, no tables)
R5 = "64b7f0c2a1b2c3d4e5f60005"  # Delhi Darbar (New Delhi)
R6 = "64b7f0c2a1b2c3d4e5f60006"  # Quiet Garden Cafe (Jaipur, peaceful/outdoor)


def make_card(
    *,
    restaurant_id: str,
    name: str,
    city: str,
    area: str,
    cuisines: list[str],
    rating: float = 4.5,
    reviews: int = 100,
    cost: float | None = 1000,
    has_tables: bool = True,
    reservation_enabled: bool = True,
    slug: str | None = None,
    description: str = "",
    tags: list[str] | None = None,
    image: str | None = None,
    is_featured: bool = False,
) -> dict[str, Any]:
    safe_slug = slug or name.lower().replace(" & ", "-").replace(" ", "-").replace("'", "")
    return {
        "restaurant_id": restaurant_id,
        "discovery_id": "disc-" + restaurant_id[-4:],
        "name": name,
        "slug": safe_slug,
        "image": image,
        "cuisines": list(cuisines),
        "tags": list(tags or []),
        "description": description or None,
        "city": city,
        "area": area,
        "address": f"{area}, {city}",
        "average_rating": float(rating),
        "total_reviews": int(reviews),
        "cost_for_two": cost,
        "has_tables": bool(has_tables),
        "reservation_enabled": bool(reservation_enabled),
        "has_menu": True,
        "popular_categories": [],
        "featured_items": [],
        "is_featured": bool(is_featured),
        "discovery_ranking": 1.0,
        "detail_url": f"/restaurant/{safe_slug}",
        "booking_url": f"/restaurant/{safe_slug}/book" if (has_tables or reservation_enabled) else None,
    }


def default_cards() -> list[dict[str, Any]]:
    return [
        make_card(
            restaurant_id=R1,
            name="Olive & Ember",
            city="Jaipur",
            area="C-Scheme",
            cuisines=["Italian", "Continental"],
            rating=4.6,
            reviews=128,
            cost=1400,
            description="Romantic candlelight Italian dining with cozy interiors and a rooftop terrace.",
            tags=["Romantic", "Rooftop", "Fine Dining"],
            slug="olive-ember",
            image="https://cdn.example.com/olive.jpg",
            is_featured=True,
        ),
        make_card(
            restaurant_id=R2,
            name="Spice Route",
            city="Jaipur",
            area="MI Road",
            cuisines=["North Indian", "Mughlai"],
            rating=4.4,
            reviews=210,
            cost=900,
            description="Family-friendly North Indian restaurant with biryani, paneer and tandoor dishes.",
            tags=["Family", "Biryani"],
            slug="spice-route",
        ),
        make_card(
            restaurant_id=R3,
            name="Kota Biryani House",
            city="Kota",
            area="Talwandi",
            cuisines=["Indian", "Biryani"],
            rating=4.3,
            reviews=98,
            cost=600,
            description="Budget-friendly biryani spot popular with students and families.",
            tags=["Budget", "Biryani"],
            slug="kota-biryani",
        ),
        make_card(
            restaurant_id=R4,
            name="Mumbai Coastal Grill",
            city="Mumbai",
            area="Bandra",
            cuisines=["Seafood", "Continental"],
            rating=4.7,
            reviews=340,
            cost=2200,
            has_tables=False,
            reservation_enabled=False,
            description="Lively rooftop seafood grill with sea views and cocktails.",
            tags=["Rooftop", "Seafood", "Lively"],
            slug="mumbai-coastal-grill",
        ),
        make_card(
            restaurant_id=R5,
            name="Delhi Darbar",
            city="New Delhi",
            area="Connaught Place",
            cuisines=["North Indian"],
            rating=4.2,
            reviews=75,
            cost=1100,
            description="Classic North Indian dining in Connaught Place.",
            tags=["Fine Dining"],
            slug="delhi-darbar",
        ),
        make_card(
            restaurant_id=R6,
            name="Quiet Garden Cafe",
            city="Jaipur",
            area="Malviya Nagar",
            cuisines=["Cafe", "Continental"],
            rating=4.5,
            reviews=60,
            cost=700,
            description="Peaceful garden cafe with outdoor seating, wifi and healthy salads.",
            tags=["Peaceful", "Outdoor", "Cafe", "Wifi"],
            slug="quiet-garden-cafe",
        ),
    ]


# --------------------------------------------------------------------------- #
# Repository fake
# --------------------------------------------------------------------------- #
class FakeRepo:
    def __init__(self, cards: list[dict[str, Any]] | None = None, *, cities: list[str] | None = None, user_context: dict[str, Any] | None = None):
        self.cards = copy.deepcopy(cards if cards is not None else default_cards())
        self.cities = list(cities if cities is not None else ["Jaipur", "Kota", "Mumbai", "New Delhi"])
        self.user_context = copy.deepcopy(
            user_context
            if user_context is not None
            else {
                "user_id": "user-1",
                "has_history": False,
                "interaction_count": 0,
                "favorite_restaurant_ids": [],
                "booked_restaurant_ids": [],
                "recent_restaurant_ids": [],
                "top_cuisines": [],
                "top_cities": [],
                "derived_city": None,
                "language": None,
            }
        )
        self.search_calls: list[dict[str, Any]] = []
        self.details_calls: list[str] = []
        self.user_context_calls: list[str] = []
        self.search_error: Exception | None = None
        self.user_context_error: Exception | None = None
        self.details_error: Exception | None = None

    def known_cities(self) -> list[str]:
        return list(self.cities)

    def canonical_city(self, value: str | None) -> str | None:
        if not value:
            return None
        for city in self.cities:
            if city.casefold() == str(value).strip().casefold():
                return city
        return str(value).strip() or None

    def card_public(self, card: dict[str, Any]) -> dict[str, Any]:
        from ai.repository import RestaurantRepository

        return RestaurantRepository.card_public(card)

    def _matches(self, card: dict[str, Any], *, city=None, area=None, cuisines=None, budget_max=None, budget_min=None, keyword=None) -> bool:
        if city and str(card.get("city") or "").casefold() != str(city).casefold():
            return False
        if area and str(area).casefold() not in str(card.get("area") or "").casefold():
            return False
        if cuisines:
            available = " ".join(str(c).casefold() for c in card.get("cuisines") or [])
            if not any(str(want).casefold() in available for want in cuisines):
                return False
        cost = card.get("cost_for_two")
        if budget_max is not None or (budget_min is not None and budget_min > 0):
            if cost is None:
                return False
            if budget_max is not None and float(cost) > float(budget_max):
                return False
            if budget_min is not None and budget_min > 0 and float(cost) < float(budget_min):
                return False
        if keyword:
            haystack = " ".join(
                str(x or "")
                for x in [
                    card.get("name"),
                    " ".join(card.get("cuisines") or []),
                    " ".join(card.get("tags") or []),
                    card.get("description"),
                ]
            ).casefold()
            if str(keyword).casefold() not in haystack:
                return False
        return True

    def search_restaurants(self, *, city=None, area=None, cuisines=None, budget_max=None, budget_min=None, keyword=None, limit=40):
        self.search_calls.append(
            {
                "city": city,
                "area": area,
                "cuisines": list(cuisines or []),
                "budget_max": budget_max,
                "budget_min": budget_min,
                "keyword": keyword,
                "limit": limit,
            }
        )
        if self.search_error:
            raise self.search_error
        found = [
            copy.deepcopy(c)
            for c in self.cards
            if self._matches(
                c,
                city=city,
                area=area,
                cuisines=cuisines,
                budget_max=budget_max,
                budget_min=budget_min,
                keyword=keyword,
            )
        ]
        found.sort(key=lambda c: (-float(c.get("average_rating") or 0), -int(c.get("total_reviews") or 0), str(c.get("name") or "").casefold()))
        return found[: max(1, min(80, int(limit)))]

    def _resolve(self, reference: str) -> dict[str, Any] | None:
        ref = str(reference or "").strip().casefold()
        if not ref:
            return None
        for card in self.cards:
            if ref in {str(card.get("restaurant_id") or "").casefold(), str(card.get("slug") or "").casefold(), str(card.get("name") or "").casefold()}:
                return card
        if len(ref) >= 3:
            for card in self.cards:
                if ref in str(card.get("name") or "").casefold():
                    return card
        return None

    def get_restaurant_details(self, reference: str) -> dict[str, Any] | None:
        self.details_calls.append(str(reference))
        if self.details_error:
            raise self.details_error
        card = self._resolve(reference)
        if not card:
            return None
        return {
            "restaurant": self.card_public(card),
            "description": card.get("description"),
            "tags": list(card.get("tags") or []),
            "opening_hours": {
                "mon": {"open": 600, "close": 1320, "isClosed": False},
                "fri": {"open": 600, "close": 1380, "isClosed": False},
            },
            "booking_policy": {
                "auto_accept": True,
                "requires_manual_confirmation": False,
                "min_guests": 1,
                "max_guests": 12,
                "advance_booking_days": 30,
                "cancellation_policy": None,
                "cancellation_allowed_before_minutes": 60,
                "deposit_required": False,
                "slot_interval_minutes": 30,
                "slot_duration_minutes": 60,
            },
            "menu": {
                "categories": [{"name": "Mains", "description": None}],
                "items": [
                    {
                        "name": "Margherita Pizza" if card["restaurant_id"] == R1 else "Signature Biryani",
                        "description": "House favourite",
                        "price": 450.0,
                        "food_type": "veg",
                        "is_available": True,
                        "is_recommended": True,
                        "is_chef_special": False,
                    }
                ],
            },
            "reviews": [{"rating": 4.5, "excerpt": "Warm service and great food."}],
        }

    def get_user_context(self, user_id: str) -> dict[str, Any]:
        self.user_context_calls.append(str(user_id))
        if self.user_context_error:
            raise self.user_context_error
        context = copy.deepcopy(self.user_context)
        context["user_id"] = str(user_id)
        return context


# --------------------------------------------------------------------------- #
# LLM fake
# --------------------------------------------------------------------------- #
class ScriptedLLM:
    """Returns pre-scripted extractions in order and grounded replies."""

    model_name = "fake-gemini"

    def __init__(
        self,
        extractions: list[LLMExtraction | Exception] | None = None,
        *,
        reply_factory: Callable[[dict[str, Any]], LLMReply] | None = None,
        reply_error: Exception | None = None,
        usage: dict[str, int] | None = None,
    ):
        self.extractions = list(extractions or [])
        self.reply_factory = reply_factory
        self.reply_error = reply_error
        self.usage = usage or {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
        self.extract_contexts: list[dict[str, Any]] = []
        self.reply_contexts: list[dict[str, Any]] = []
        self.extract_calls = 0
        self.reply_calls = 0
        self.ping_result: dict[str, Any] = {"ok": True, "reason": "ok", "model": "fake-gemini"}

    def extract(self, message: str, *, context: dict[str, Any], today: str) -> ExtractionResult:
        self.extract_calls += 1
        self.extract_contexts.append({"message": message, "context": copy.deepcopy(context), "today": today})
        if not self.extractions:
            raise AssertionError(f"No scripted extraction for message: {message!r}")
        item = self.extractions.pop(0) if len(self.extractions) > 1 else self.extractions[0]
        if isinstance(item, Exception):
            raise item
        return ExtractionResult(extraction=item, usage=dict(self.usage), latency_ms=5.0)

    def _default_reply(self, context: dict[str, Any]) -> LLMReply:
        recs = context.get("recommendations") or []
        route = context.get("route")
        if route == "explain":
            return LLMReply(
                message="Here is why I recommended it, based only on verified listing data.",
                follow_up_question=None,
                follow_up_suggestions=["Show details", "Check availability"],
                reasons=[],
            )
        if route == "general":
            return LLMReply(
                message="I can help you discover restaurants on BookMyTable.",
                follow_up_question="Which city are you in?",
                follow_up_suggestions=["Italian in Jaipur", "Budget dinner in Kota"],
                reasons=[],
            )
        if recs:
            names = ", ".join(r.get("name", "restaurant") for r in recs[:2])
            reasons = [
                LLMReason(restaurant_id=str(r["restaurant_id"]), reason=f"Grounded match for {r.get('name')}")
                for r in recs[:3]
                if r.get("restaurant_id")
            ]
            return LLMReply(
                message=f"I found {len(recs)} verified option(s): {names}.",
                follow_up_question="Would you like to refine by budget or area?",
                follow_up_suggestions=["Cheaper options", "Show details", "Check availability"],
                reasons=reasons,
            )
        return LLMReply(
            message="I couldn't find verified matches for those preferences. Try relaxing a filter.",
            follow_up_question=None,
            follow_up_suggestions=["Remove budget filter", "Try another cuisine"],
            reasons=[],
        )

    def generate_reply(self, context: dict[str, Any]) -> ReplyResult:
        self.reply_calls += 1
        self.reply_contexts.append(copy.deepcopy(context))
        if self.reply_error is not None:
            raise self.reply_error
        reply = self.reply_factory(context) if self.reply_factory else self._default_reply(context)
        return ReplyResult(reply=reply, usage=dict(self.usage), latency_ms=7.0)

    def status(self) -> dict[str, Any]:
        return {"configured": True, "model": self.model_name, "key_source": "test", "timeout_seconds": 30.0, "max_retries": 1}

    def ping(self) -> dict[str, Any]:
        return dict(self.ping_result)


# --------------------------------------------------------------------------- #
# Vector / ML / availability fakes
# --------------------------------------------------------------------------- #
def knowledge_doc(restaurant_id: str = R1, *, chunk_id: str = "desc:1:0", score: float = 0.91, text: str | None = None, source_type: str = "restaurant_description") -> dict[str, Any]:
    names = {R1: "Olive & Ember", R2: "Spice Route", R3: "Kota Biryani House", R4: "Mumbai Coastal Grill", R5: "Delhi Darbar", R6: "Quiet Garden Cafe"}
    return {
        "chunk_id": chunk_id,
        "score": score,
        "restaurant_id": restaurant_id,
        "restaurant_name": names.get(restaurant_id, "Restaurant"),
        "source_type": source_type,
        "text": text
        or "Olive & Ember is known for romantic candlelight dinners, a rooftop terrace and handmade pasta.",
        "metadata": {"city": "Jaipur"},
    }


class FakeVector:
    def __init__(self, docs: list[dict[str, Any]] | None = None, *, error: Exception | None = None):
        self.docs = copy.deepcopy(docs if docs is not None else [])
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def retrieve(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append({"query": query, **kwargs})
        if self.error:
            raise self.error
        docs = copy.deepcopy(self.docs)
        min_score = kwargs.get("min_score")
        if min_score is not None:
            docs = [d for d in docs if float(d.get("score") or 0) >= float(min_score)]
        limit = int(kwargs.get("limit") or 5)
        return docs[:limit]


class FakeML:
    def __init__(self, *, scores: dict[str, float] | None = None, ml_used: bool = False, mode: str | None = None, fallback_reason: str | None = None, error: Exception | None = None):
        self.scores = dict(scores or {})
        self.ml_used = bool(ml_used)
        self.mode = mode or ("ncf_model" if ml_used else "structured_fallback")
        self.fallback_reason = fallback_reason if fallback_reason is not None else (None if ml_used else "user_not_in_model_vocabulary")
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def rank(self, user_id: str, candidate_ids: list[str], fallback_scores: dict[str, float], *, has_history: bool = False) -> dict[str, Any]:
        self.calls.append({"user_id": user_id, "candidate_ids": list(candidate_ids), "fallback_scores": dict(fallback_scores), "has_history": has_history})
        if self.error:
            raise self.error
        return {
            "scores": dict(self.scores) if self.ml_used else {},
            "mode": self.mode,
            "ml_used": self.ml_used,
            "fallback_reason": self.fallback_reason,
            "model_user": user_id if self.ml_used else None,
        }

    def status(self) -> dict[str, Any]:
        return {"model": "ncf_neumf", "loaded": self.ml_used, "checkpoint_available": True}


class FakeAvailability:
    def __init__(self, *, slots: list[str] | None = None, error: Exception | None = None, available_table_count: int = 2, table_count: int = 3):
        self.slots = list(slots) if slots is not None else ["10:00", "10:30", "11:00", "12:00", "13:00", "18:00", "18:30", "19:00", "19:30", "20:00", "21:00"]
        self.error = error
        self.available_table_count = available_table_count
        self.table_count = table_count
        self.calls: list[dict[str, Any]] = []

    def check(self, *, branch_slug: str, date: str, guests: int, table_type: str | None = None) -> dict[str, Any]:
        self.calls.append({"branch_slug": branch_slug, "date": date, "guests": guests, "table_type": table_type})
        if self.error:
            raise self.error
        return {
            "slots": list(self.slots),
            "table_count": self.table_count,
            "available_table_count": self.available_table_count,
            "tables": [{"capacity": 4, "type": "Indoor", "is_available": True}],
        }


# --------------------------------------------------------------------------- #
# Settings + graph helpers
# --------------------------------------------------------------------------- #
FIXED_TODAY = date(2026, 12, 24)  # Thursday
FIXED_NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
CONVERSATION_ID = "conv_12345678"
USER_ID = "user-1"


def test_settings(**overrides: Any) -> AISettings:
    base: dict[str, Any] = {
        "mongo_uri": "mongodb://localhost:27017/test",
        "gemini_api_key": "test-gemini-key",
        "gemini_key_source": "GEMINI_API_KEY",
        "internal_secret": "test-internal-secret",
        "gemini_model": "fake-gemini",
        "node_backend_url": "http://127.0.0.1:5000",
        "node_backend_timeout_seconds": 2.0,
    }
    base.update(overrides)
    return AISettings(**base)


test_settings.__test__ = False  # helper, not a pytest test


def build_test_graph(
    *,
    cards: list[dict[str, Any]] | None = None,
    llm: ScriptedLLM,
    vector: FakeVector | None = None,
    ml: FakeML | None = None,
    availability: FakeAvailability | None = None,
    repo: FakeRepo | None = None,
    settings: AISettings | None = None,
    checkpointer: Any = None,
):
    from ai.graph import GraphDependencies, build_graph

    repo = repo or FakeRepo(cards)
    deps = GraphDependencies(
        settings=settings or test_settings(),
        repo=repo,
        llm=llm,
        vector_adapter=vector or FakeVector(),
        ml_adapter=ml or FakeML(),
        availability_client=availability or FakeAvailability(),
        today_fn=lambda: FIXED_TODAY,
        now_fn=lambda: FIXED_NOW,
    )
    graph = build_graph(deps, checkpointer=checkpointer)
    return graph, deps


def invoke_turn(graph, message: str, *, conversation_id: str = CONVERSATION_ID, user_id: str = USER_ID, client_context: dict[str, Any] | None = None, rag_enabled: bool = True, correlation_id: str = "corr-test-1") -> dict[str, Any]:
    payload = {
        "message": message,
        "conversation_id": conversation_id,
        "user_id": user_id,
        "correlation_id": correlation_id,
        "client_context": client_context or {},
        "rag_enabled": rag_enabled,
    }
    config = {"configurable": {"thread_id": conversation_id, "checkpoint_ns": ""}, "recursion_limit": 40}
    return graph.invoke(payload, config=config)


def extraction(intent: str = "restaurant_discovery", **fields: Any) -> LLMExtraction:
    return LLMExtraction(intent=intent, **fields)


def make_doc(text: str, *, chunk_id: str = "desc:1:0", restaurant_id: str = R1, score: float = 0.91) -> dict[str, Any]:
    return knowledge_doc(restaurant_id, chunk_id=chunk_id, score=score, text=text)


# --------------------------------------------------------------------------- #
# In-memory Mongo-like collection for repository/conversation tests
# --------------------------------------------------------------------------- #
class FakeCursor:
    def __init__(self, docs: list[dict[str, Any]]):
        self._docs = docs

    def sort(self, key, direction: int = 1):
        if isinstance(key, str):
            key = [(key, direction)]
        docs = list(self._docs)
        for field, order in reversed(list(key)):
            docs.sort(key=lambda d: (d.get(field) is None, d.get(field)), reverse=(order == -1))
        self._docs = docs
        return self

    def limit(self, value: int):
        self._docs = self._docs[: max(0, int(value))]
        return self

    def __iter__(self):
        return iter(self._docs)

    def __len__(self):
        return len(self._docs)


def _field_values(doc: Any, key: str) -> list[Any]:
    """Resolve a (possibly dotted / array-traversing) field path for FakeCollection."""
    values: list[Any] = [doc]
    for part in str(key).split("."):
        next_values: list[Any] = []
        for value in values:
            if isinstance(value, dict):
                if part in value:
                    next_values.append(value[part])
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and part in item:
                        next_values.append(item[part])
        values = next_values
    return values


def _match_condition(actual: Any, condition: Any) -> bool:
    if isinstance(condition, dict):
        for operator, operand in condition.items():
            if operator == "$gt":
                if actual is None or not (actual > operand):
                    return False
            elif operator == "$gte":
                if actual is None or not (actual >= operand):
                    return False
            elif operator == "$regex":
                flags = re.IGNORECASE if str(condition.get("$options") or "").lower() == "i" else 0
                if actual is None or re.search(str(operand), str(actual), flags) is None:
                    return False
            elif operator == "$options":
                continue
            elif operator == "$in":
                if actual not in (operand or []):
                    return False
            else:  # pragma: no cover - unsupported operator should fail loudly
                raise NotImplementedError(f"FakeCollection operator not supported: {operator}")
        return True
    return actual == condition


def _doc_matches(doc: dict[str, Any], query: dict[str, Any] | None) -> bool:
    for key, condition in (query or {}).items():
        if key == "$or":
            if not any(_doc_matches(doc, branch) for branch in condition or []):
                return False
        elif key == "$and":
            if not all(_doc_matches(doc, branch) for branch in condition or []):
                return False
        else:
            values = _field_values(doc, key)
            if not any(_match_condition(value, condition) for value in values):
                return False
    return True


class FakeCollection:
    """Tiny subset of pymongo Collection used by ConversationStore tests."""

    def __init__(self, docs: list[dict[str, Any]] | None = None):
        self.docs = copy.deepcopy(docs or [])
        self.indexes: list[dict[str, Any]] = []
        self.find_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.delete_calls: list[dict[str, Any]] = []

    def create_index(self, keys, **kwargs):
        self.indexes.append({"keys": list(keys), **kwargs})
        return kwargs.get("name") or "index"

    def find_one(self, query):
        for doc in self.docs:
            if _doc_matches(doc, query):
                return copy.deepcopy(doc)
        return None

    def update_one(self, query, update, upsert=False):
        self.update_calls.append({"query": copy.deepcopy(query), "update": copy.deepcopy(update), "upsert": upsert})
        target = None
        for doc in self.docs:
            if _doc_matches(doc, query):
                target = doc
                break
        if target is None:
            if upsert:
                doc = {"messages": []}
                doc.update(copy.deepcopy(update.get("$setOnInsert") or {}))
                new_id = doc.get("_id")
                if new_id is not None and any(existing.get("_id") == new_id for existing in self.docs):
                    # Mirrors MongoDB's unique _id constraint: an upsert whose
                    # query does not match (e.g. foreign owner) cannot silently
                    # insert a second document with the same _id.
                    raise RuntimeError("E11000 duplicate key error collection: _id")
                target = doc
                self.docs.append(target)
            else:
                class Result:
                    upserted_id = None
                    matched_count = 0

                return Result()
        target.update(copy.deepcopy(update.get("$set") or {}))
        push = update.get("$push") or {}
        for field, spec in push.items():
            items = spec.get("$each") if isinstance(spec, dict) else [spec]
            current = list(target.get(field) or [])
            current.extend(copy.deepcopy(items or []))
            if isinstance(spec, dict) and spec.get("$slice"):
                current = current[int(spec["$slice"]) :]
            target[field] = current

        class Result:
            upserted_id = target.get("_id")
            matched_count = 1

        return Result()

    def delete_one(self, query):
        before = len(self.docs)
        self.delete_calls.append(copy.deepcopy(query))
        for idx, doc in enumerate(self.docs):
            if _doc_matches(doc, query):
                self.docs.pop(idx)
                break

        class Result:
            deleted_count = before - len(self.docs)

        return Result()

    def find(self, query=None, projection=None):
        self.find_calls.append({"query": copy.deepcopy(query or {}), "projection": copy.deepcopy(projection)})
        result = []
        for doc in self.docs:
            match = _doc_matches(doc, query)
            if match:
                item = copy.deepcopy(doc)
                if projection:
                    include = {k for k, v in projection.items() if v}
                    if include:
                        item = {k: item.get(k) for k in include if k in item}
                result.append(item)
        return FakeCursor(result)


class FakeCheckpointer:
    def __init__(self):
        self.deleted: list[str] = []

    def delete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


class FakeDB:
    def __init__(self, collections: dict[str, Any] | None = None):
        self._collections = dict(collections or {})

    def __getitem__(self, name: str):
        if name not in self._collections:
            self._collections[name] = FakeCollection()
        return self._collections[name]


__all__ = [
    "R1",
    "R2",
    "R3",
    "R4",
    "R5",
    "R6",
    "FIXED_TODAY",
    "FIXED_NOW",
    "CONVERSATION_ID",
    "USER_ID",
    "make_card",
    "default_cards",
    "FakeRepo",
    "ScriptedLLM",
    "FakeVector",
    "FakeML",
    "FakeAvailability",
    "FakeCollection",
    "FakeCheckpointer",
    "FakeDB",
    "knowledge_doc",
    "test_settings",
    "build_test_graph",
    "invoke_turn",
    "extraction",
    "make_doc",
]
