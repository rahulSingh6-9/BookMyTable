"""Eight controlled chatbot tools with strict Pydantic argument schemas.

The LLM never receives raw database access and cannot add its own tools: the
LangGraph router chooses these bounded tools deterministically, and every
argument is validated against a strict schema before execution. Tools never
create, update or cancel bookings/payments and never accept a user id from
their arguments (user identity is bound from the server-verified request).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date
from typing import Any, Callable, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.recommendation.pipeline import RecommendationPipeline

from app.core.exceptions import (
    AvailabilityUnavailableError,
    MLUnavailableError,
    RetrievalUnavailableError,
)
from app.core.text import clean_text, is_valid_date

logger = logging.getLogger(__name__)

TOOL_NAMES = (
    "search_restaurants",
    "get_personalized_recommendations",
    "retrieve_restaurant_knowledge",
    "get_restaurant_details",
    "get_menu_details",
    "search_menu_items",
    "filter_menu_items",
    "compare_menu_items",
    "get_available_tables",
    "search_tables",
    "filter_tables_by_price",
    "sort_tables_by_price",
    "compare_tables",
    "check_restaurant_availability",
    "get_user_preferences",
    "get_recommendation_explanation",
)


class SearchRestaurantsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    city: str | None = Field(default=None, max_length=80)
    area: str | None = Field(default=None, max_length=120)
    cuisines: list[str] = Field(default_factory=list, max_length=8)
    budget_max: float | None = Field(default=None, ge=0, le=1_000_000)
    budget_min: float | None = Field(default=None, ge=0, le=1_000_000)
    keyword: str | None = Field(default=None, max_length=80)
    limit: int = Field(default=40, ge=1, le=50)


class PersonalizedRecommendationsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_restaurant_ids: list[str] = Field(min_length=1, max_length=50)
    has_history: bool = False
    fallback_scores: dict[str, float] = Field(default_factory=dict, max_length=50)


class RetrievalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=5, ge=1, le=10)
    restaurant_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    city: str | None = Field(default=None, max_length=80)
    source_type: str | None = Field(default=None, pattern=r"^[a-z_]{3,40}$")
    min_score: float | None = Field(default=None, ge=0, le=1)


class RestaurantRefInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str = Field(min_length=1, max_length=160)


class GetMenuDetailsInput(BaseModel):
    """Strict arguments for reading a verified restaurant's menu."""

    model_config = ConfigDict(extra="forbid")
    restaurant_reference: str = Field(min_length=1, max_length=160)
    query: str | None = Field(default=None, max_length=80)
    veg_only: bool = False
    max_items: int = Field(default=20, ge=1, le=50)

    @field_validator("query", mode="before")
    @classmethod
    def _clean_query(cls, value: Any) -> str | None:
        if value is None:
            return None
        return clean_text(value, max_length=80) or None


class AvailabilityInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch_slug: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9._-]+$")
    date: str = Field(min_length=10, max_length=10)
    guests: int = Field(ge=1, le=50)
    table_type: str | None = Field(default=None, max_length=40)

    @field_validator("date")
    @classmethod
    def _validate_date(cls, value: str) -> str:
        text = value.strip()
        if not is_valid_date(text):
            raise ValueError("date must be an ISO date (YYYY-MM-DD)")
        try:
            date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("date is not a valid calendar date") from exc
        return text

    @field_validator("table_type", mode="before")
    @classmethod
    def _clean_type(cls, value: Any) -> str | None:
        if value is None:
            return None
        return clean_text(value, max_length=40) or None


class UserPreferencesInput(BaseModel):
    """No arguments: the authenticated user is bound server-side."""

    model_config = ConfigDict(extra="forbid")


class SearchMenuItemsInput(BaseModel):
    """Strict arguments for deterministic DB menu search, filtering & sorting."""

    model_config = ConfigDict(extra="forbid")
    restaurant_reference: str = Field(min_length=1, max_length=160)
    query: str | None = Field(default=None, max_length=80)
    category: str | None = Field(default=None, max_length=80)
    food_types: list[str] = Field(default_factory=list, max_length=6)
    price_min: float | None = Field(default=None, ge=0, le=1_000_000)
    price_max: float | None = Field(default=None, ge=0, le=1_000_000)
    available_only: bool = True
    sort_by: str = Field(default="recommended", pattern=r"^(recommended|price_asc|price_desc)$")
    limit: int = Field(default=20, ge=1, le=50)

    @field_validator("query", "category", mode="before")
    @classmethod
    def _clean_text_field(cls, value: Any) -> str | None:
        if value is None:
            return None
        return clean_text(value, max_length=80) or None


class CompareMenuItemsInput(BaseModel):
    """Compare two or more named menu items within a verified restaurant."""

    model_config = ConfigDict(extra="forbid")
    restaurant_reference: str = Field(min_length=1, max_length=160)
    item_names: list[str] = Field(min_length=2, max_length=6)


class SearchTablesInput(BaseModel):
    """Direct MongoDB table pricing & discovery lookup (no date/time/party_size required)."""

    model_config = ConfigDict(extra="forbid")
    restaurant_reference: str = Field(min_length=1, max_length=160)
    price_min: float | None = Field(default=None, ge=0, le=1_000_000)
    price_max: float | None = Field(default=None, ge=0, le=1_000_000)
    min_capacity: int | None = Field(default=None, ge=1, le=50)
    table_type: str | None = Field(default=None, max_length=40)
    features: list[str] = Field(default_factory=list, max_length=8)
    sort_by: str = Field(default="price_asc", pattern=r"^(price_asc|price_desc|capacity_asc)$")
    limit: int = Field(default=20, ge=1, le=50)


class FilterTablesInput(BaseModel):
    """Filter/sort live available tables deterministically (never LLM-guessed)."""

    model_config = ConfigDict(extra="forbid")
    tables: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    price_min: float | None = Field(default=None, ge=0, le=1_000_000)
    price_max: float | None = Field(default=None, ge=0, le=1_000_000)
    min_capacity: int | None = Field(default=None, ge=1, le=50)
    table_type: str | None = Field(default=None, max_length=40)
    features: list[str] = Field(default_factory=list, max_length=8)
    available_only: bool = True
    sort_by: str = Field(default="none", pattern=r"^(none|price_asc|price_desc|capacity_asc)$")


class CompareTablesInput(BaseModel):
    """Compare specific tables by name/identifier."""

    model_config = ConfigDict(extra="forbid")
    tables: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    table_names: list[str] = Field(default_factory=list, max_length=6)


class ExplanationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restaurant_reference: str = Field(min_length=1, max_length=160)
    previous_reason: str | None = Field(default=None, max_length=400)
    matched_preferences: list[str] = Field(default_factory=list, max_length=8)
    preference_query: str | None = Field(default=None, max_length=480)
    ranking_mode: str | None = Field(default=None, max_length=60)
    recommendation_score: float | None = Field(default=None, ge=0, le=1)


class ChatbotTools:
    """Bound tool instance for one authenticated user and one turn."""

    def __init__(
        self,
        *,
        repo,
        vector_adapter,
        ml_adapter,
        availability_client,
        settings,
        user_id: str,
        cache: dict[str, Any] | None = None,
        pipeline: RecommendationPipeline | None = None,
    ) -> None:
        self.repo = repo
        self.vector = vector_adapter
        self.ml = ml_adapter
        self.availability = availability_client
        self.settings = settings
        self._user_id = str(user_id)
        self.cache: dict[str, Any] = cache if cache is not None else {}
        self.trace: list[dict[str, Any]] = []
        self.last_details_reference: str | None = None
        # The assistant reuses the single recommendation pipeline (no second engine).
        self.pipeline = pipeline or RecommendationPipeline(
            repo=repo,
            vector_adapter=vector_adapter,
            ml_adapter=ml_adapter,
            settings=settings,
        )

    # ------------------------------------------------------------------ #
    # Tool dispatch with per-turn dedupe cache + safe trace
    # ------------------------------------------------------------------ #
    def _call(self, name: str, arguments: dict[str, Any], fn: Callable[[], Any]) -> Any:
        key = name + ":" + json.dumps(arguments, sort_keys=True, default=str, separators=(",", ":"))
        started = time.perf_counter()
        if key in self.cache:
            self.trace.append(
                {
                    "tool": name,
                    "status": "ok",
                    "cache_hit": True,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                }
            )
            return self.cache[key]
        try:
            result = fn()
        except Exception as exc:
            code = getattr(exc, "code", type(exc).__name__)
            self.trace.append(
                {
                    "tool": name,
                    "status": "error",
                    "cache_hit": False,
                    "error_code": str(code)[:60],
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                }
            )
            raise
        self.cache[key] = result
        self.trace.append(
            {
                "tool": name,
                "status": "ok",
                "cache_hit": False,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            }
        )
        return result

    # ------------------------------------------------------------------ #
    # 1. search_restaurants
    # ------------------------------------------------------------------ #
    def search_restaurants(self, inp: SearchRestaurantsInput) -> list[dict[str, Any]]:
        args = inp.model_dump()
        return self._call(
            "search_restaurants",
            args,
            lambda: self.pipeline.search_restaurants(
                city=inp.city,
                area=inp.area,
                cuisines=inp.cuisines,
                budget_max=inp.budget_max,
                budget_min=inp.budget_min,
                keyword=inp.keyword,
                limit=inp.limit,
            ),
        )

    # ------------------------------------------------------------------ #
    # 2. get_personalized_recommendations (existing NCF model adapter)
    # ------------------------------------------------------------------ #
    def get_personalized_recommendations(self, inp: PersonalizedRecommendationsInput) -> dict[str, Any]:
        args = inp.model_dump()
        return self._call(
            "get_personalized_recommendations",
            args,
            lambda: self.pipeline.personalized_scores(
                self._user_id,
                inp.candidate_restaurant_ids,
                inp.fallback_scores,
                has_history=bool(inp.has_history),
            ),
        )

    # ------------------------------------------------------------------ #
    # 3. retrieve_restaurant_knowledge (existing Atlas Vector Search)
    # ------------------------------------------------------------------ #
    def retrieve_restaurant_knowledge(self, inp: RetrievalInput) -> list[dict[str, Any]]:
        args = inp.model_dump()
        return self._call(
            "retrieve_restaurant_knowledge",
            args,
            lambda: self.pipeline.retrieve_knowledge(
                inp.query,
                limit=inp.limit,
                restaurant_id=inp.restaurant_id,
                source_type=inp.source_type,
                city=inp.city,
                min_score=inp.min_score,
                num_candidates=self.settings.rag_num_candidates,
            ),
        )

    # ------------------------------------------------------------------ #
    # 4. get_restaurant_details (trusted application DB)
    # ------------------------------------------------------------------ #
    def get_restaurant_details(self, inp: RestaurantRefInput) -> dict[str, Any] | None:
        args = inp.model_dump()
        self.last_details_reference = inp.reference
        return self._call(
            "get_restaurant_details",
            args,
            lambda: self.pipeline.restaurant_details(inp.reference),
        )

    # ------------------------------------------------------------------ #
    # 4b. get_menu_details (authoritative menu from the application DB)
    # ------------------------------------------------------------------ #
    def _cached_details(self, reference: str) -> dict[str, Any] | None:
        """Read restaurant details, reusing the per-turn cache without a new trace row."""
        key = "get_restaurant_details:" + json.dumps({"reference": reference}, sort_keys=True, default=str, separators=(",", ":"))
        if key in self.cache:
            return self.cache[key]
        result = self.pipeline.restaurant_details(reference)
        self.cache[key] = result
        return result

    def get_menu_details(self, inp: GetMenuDetailsInput) -> dict[str, Any]:
        args = inp.model_dump()

        def _run() -> dict[str, Any]:
            details = self._cached_details(inp.restaurant_reference)
            filters = {"query": inp.query or None, "veg_only": bool(inp.veg_only)}
            if not details or not isinstance(details.get("restaurant"), Mapping):
                return {
                    "found": False,
                    "restaurant": None,
                    "categories": [],
                    "items": [],
                    "total_items": 0,
                    "returned_items": 0,
                    "match_count": 0,
                    "filters": filters,
                }
            card = details["restaurant"]
            menu = details.get("menu") if isinstance(details.get("menu"), Mapping) else {}
            categories = [
                str(cat.get("name"))
                for cat in (menu.get("categories") or [])
                if isinstance(cat, Mapping) and cat.get("name")
            ]
            raw_items = [item for item in (menu.get("items") or []) if isinstance(item, Mapping)]
            query_key = (inp.query or "").casefold()
            matched: list[dict[str, Any]] = []
            for item in raw_items:
                food_type = str(item.get("food_type") or "").strip().casefold()
                if inp.veg_only and food_type not in {"veg", "vegan", "vegetarian"}:
                    continue
                if query_key:
                    haystack = f"{item.get('name') or ''} {item.get('description') or ''}".casefold()
                    if query_key not in haystack:
                        continue
                matched.append(
                    {
                        "name": clean_text(item.get("name"), max_length=100),
                        "description": clean_text(item.get("description"), max_length=200) or None,
                        "price": item.get("price"),
                        "food_type": clean_text(item.get("food_type"), max_length=20) or None,
                        "is_available": bool(item.get("is_available", True)),
                        "is_recommended": bool(item.get("is_recommended")),
                        "is_chef_special": bool(item.get("is_chef_special")),
                    }
                )
            items = matched[: inp.max_items]
            return {
                "found": True,
                "restaurant": {
                    "restaurant_id": card.get("restaurant_id"),
                    "name": card.get("name"),
                    "city": card.get("city"),
                    "area": card.get("area"),
                    "has_menu": card.get("has_menu"),
                },
                "categories": categories,
                "items": items,
                "total_items": len(raw_items),
                "match_count": len(matched),
                "returned_items": len(items),
                "filters": filters,
            }

        return self._call("get_menu_details", args, _run)

    # ------------------------------------------------------------------ #
    # 4c. Deterministic menu intelligence tools
    # ------------------------------------------------------------------ #
    def search_menu_items(self, inp: SearchMenuItemsInput) -> dict[str, Any]:
        args = inp.model_dump()
        return self._call(
            "search_menu_items",
            args,
            lambda: self.repo.search_menu_items(
                restaurant_reference=inp.restaurant_reference,
                query=inp.query,
                category=inp.category,
                food_types=inp.food_types,
                price_min=inp.price_min,
                price_max=inp.price_max,
                available_only=inp.available_only,
                sort_by=inp.sort_by,
                limit=inp.limit,
            ),
        )

    def filter_menu_items(self, inp: SearchMenuItemsInput) -> dict[str, Any]:
        """Alias delegating to deterministic MongoDB menu filtering."""
        return self.search_menu_items(inp)

    def compare_menu_items(self, inp: CompareMenuItemsInput) -> dict[str, Any]:
        args = inp.model_dump()
        return self._call(
            "compare_menu_items",
            args,
            lambda: self.repo.compare_menu_items(
                restaurant_reference=inp.restaurant_reference,
                item_names=inp.item_names,
            ),
        )

    # ------------------------------------------------------------------ #
    # 5. Table intelligence tools (deterministic over live availability)
    # ------------------------------------------------------------------ #
    def search_tables(self, inp: SearchTablesInput) -> dict[str, Any]:
        """Query the MongoDB `tables` collection directly for pricing/attributes."""
        args = inp.model_dump()
        return self._call(
            "search_tables",
            args,
            lambda: self.repo.search_tables(
                restaurant_reference=inp.restaurant_reference,
                price_min=inp.price_min,
                price_max=inp.price_max,
                min_capacity=inp.min_capacity,
                table_type=inp.table_type,
                features=inp.features,
                sort_by=inp.sort_by,
                limit=inp.limit,
            ),
        )

    def get_available_tables(self, inp: AvailabilityInput) -> dict[str, Any]:
        """Fetch live individual tables from the authoritative Node backend."""
        return self.check_restaurant_availability(inp)

    @staticmethod
    def _filter_and_sort_tables(
        tables: list[dict[str, Any]],
        *,
        price_min: float | None = None,
        price_max: float | None = None,
        min_capacity: int | None = None,
        table_type: str | None = None,
        features: list[str] | None = None,
        available_only: bool = True,
        sort_by: str = "none",
    ) -> dict[str, Any]:
        if price_min is not None and price_max is not None and float(price_min) > float(price_max):
            raise ValueError("price_min cannot be greater than price_max")

        filtered: list[dict[str, Any]] = []
        missing_price_count = 0
        type_key = (table_type or "").strip().casefold()
        feature_keys = [f.strip().casefold() for f in (features or []) if isinstance(f, str) and f.strip()]
        has_price_filter = price_min is not None or price_max is not None

        for tbl in tables or []:
            if not isinstance(tbl, Mapping):
                continue
            if available_only and not tbl.get("is_available", False):
                continue
            cap = tbl.get("capacity")
            if min_capacity is not None:
                try:
                    if int(cap or 0) < int(min_capacity):
                        continue
                except (TypeError, ValueError):
                    continue
            if type_key:
                t_type = str(tbl.get("type") or "").casefold()
                if type_key not in t_type:
                    continue
            if feature_keys:
                t_features = [str(f).casefold() for f in (tbl.get("features") or [])]
                t_type_text = str(tbl.get("type") or "").casefold()
                t_section_text = str(tbl.get("section_label") or "").casefold()
                combined = " ".join(t_features + [t_type_text, t_section_text])
                if not all(fk in combined for fk in feature_keys):
                    continue

            raw_price = tbl.get("price")
            try:
                price_val = (
                    float(raw_price)
                    if raw_price is not None and not isinstance(raw_price, bool)
                    else None
                )
            except (TypeError, ValueError):
                price_val = None
            if price_val is None:
                missing_price_count += 1
            if has_price_filter:
                if price_val is None:
                    continue
                if price_min is not None and price_val < float(price_min):
                    continue
                if price_max is not None and price_val > float(price_max):
                    continue
            filtered.append(dict(tbl))

        if sort_by == "price_asc":
            filtered.sort(
                key=lambda t: (
                    t.get("price") is None,
                    float(t["price"]) if t.get("price") is not None else float("inf"),
                    str(t.get("name") or ""),
                )
            )
        elif sort_by == "price_desc":
            filtered.sort(
                key=lambda t: (
                    t.get("price") is None,
                    -(float(t["price"]) if t.get("price") is not None else -1.0),
                    str(t.get("name") or ""),
                )
            )
        elif sort_by == "capacity_asc":
            filtered.sort(key=lambda t: (int(t.get("capacity") or 0), str(t.get("name") or "")))

        priced = [t for t in filtered if t.get("price") is not None]
        priced_sorted = sorted(priced, key=lambda t: float(t["price"]))
        return {
            "tables": filtered,
            "count": len(filtered),
            "priced_count": len(priced),
            "missing_price_count": missing_price_count,
            "cheapest_table": priced_sorted[0] if priced_sorted else None,
            "most_expensive_table": priced_sorted[-1] if priced_sorted else None,
        }

    def filter_tables_by_price(self, inp: FilterTablesInput) -> dict[str, Any]:
        return self._call(
            "filter_tables_by_price",
            {"price_min": inp.price_min, "price_max": inp.price_max, "min_capacity": inp.min_capacity, "table_type": inp.table_type, "sort_by": inp.sort_by, "count_in": len(inp.tables)},
            lambda: self._filter_and_sort_tables(
                inp.tables,
                price_min=inp.price_min,
                price_max=inp.price_max,
                min_capacity=inp.min_capacity,
                table_type=inp.table_type,
                features=inp.features,
                available_only=inp.available_only,
                sort_by=inp.sort_by,
            ),
        )

    def sort_tables_by_price(self, inp: FilterTablesInput) -> dict[str, Any]:
        return self.filter_tables_by_price(inp)

    def compare_tables(self, inp: CompareTablesInput) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            pool = [t for t in inp.tables if isinstance(t, Mapping)]
            if inp.table_names:
                matched: list[dict[str, Any]] = []
                for wanted in inp.table_names[:6]:
                    wk = wanted.strip().casefold()
                    hit = next(
                        (
                            dict(t)
                            for t in pool
                            if wk in str(t.get("name") or "").casefold()
                            or wk in str(t.get("display_name") or "").casefold()
                        ),
                        None,
                    )
                    if hit:
                        matched.append(hit)
            else:
                matched = [dict(t) for t in pool[:4]]

            priced = [t for t in matched if t.get("price") is not None]
            priced.sort(key=lambda t: float(t["price"]))
            cheapest = priced[0] if priced else None
            most_expensive = priced[-1] if priced else None
            diff = (
                round(float(most_expensive["price"]) - float(cheapest["price"]), 2)
                if cheapest and most_expensive and len(priced) >= 2
                else None
            )
            return {
                "tables": matched,
                "cheapest_table": cheapest,
                "most_expensive_table": most_expensive,
                "price_difference": diff,
                "pricing_missing": len(priced) == 0,
            }

        return self._call(
            "compare_tables",
            {"table_names": inp.table_names, "count_in": len(inp.tables)},
            _run,
        )

    # ------------------------------------------------------------------ #
    # 5b. check_restaurant_availability (existing Node availability logic)
    # ------------------------------------------------------------------ #
    def check_restaurant_availability(self, inp: AvailabilityInput) -> dict[str, Any]:
        args = inp.model_dump()
        return self._call(
            "check_restaurant_availability",
            args,
            lambda: self.availability.check(
                branch_slug=inp.branch_slug,
                date=inp.date,
                guests=inp.guests,
                table_type=inp.table_type,
            ),
        )

    # ------------------------------------------------------------------ #
    # 6. get_user_preferences (authenticated user's own data only)
    # ------------------------------------------------------------------ #
    def get_user_preferences(self, inp: UserPreferencesInput | None = None) -> dict[str, Any]:
        if inp is not None and not isinstance(inp, UserPreferencesInput):
            raise TypeError("get_user_preferences accepts only UserPreferencesInput")
        return self._call(
            "get_user_preferences",
            {"bound_user": True},
            lambda: self.pipeline.user_context(self._user_id),
        )

    # ------------------------------------------------------------------ #
    # 7. get_recommendation_explanation (evidence bundle, no invented facts)
    # ------------------------------------------------------------------ #
    def get_recommendation_explanation(self, inp: ExplanationInput) -> dict[str, Any]:
        args = inp.model_dump()

        def _run() -> dict[str, Any]:
            details = self.pipeline.restaurant_details(inp.restaurant_reference)
            if not details:
                return {"found": False, "restaurant": None, "details": None, "knowledge_chunks": [], "evidence_gaps": ["restaurant_not_found"]}
            card = details["restaurant"]
            gaps: list[str] = []
            chunks: list[dict[str, Any]] = []
            query = inp.preference_query or " ".join(
                part
                for part in [
                    card.get("name") or "",
                    ", ".join(card.get("cuisines") or []),
                    "ambience experience food reviews",
                ]
                if part
            )
            try:
                chunks = self.pipeline.retrieve_knowledge(
                    clean_text(query, max_length=480) or f"{card.get('name')} restaurant",
                    limit=3,
                    restaurant_id=card.get("restaurant_id"),
                    city=None,
                    min_score=self.settings.rag_min_score,
                    num_candidates=self.settings.rag_num_candidates,
                )
            except RetrievalUnavailableError:
                gaps.append("knowledge_unavailable")
            except ValueError:
                gaps.append("knowledge_query_invalid")
            if not chunks and "knowledge_unavailable" not in gaps:
                gaps.append("knowledge_empty")
            return {
                "found": True,
                "restaurant": card,
                "details": details,
                "knowledge_chunks": chunks,
                "previous_reason": inp.previous_reason,
                "matched_preferences": inp.matched_preferences,
                "ranking_mode": inp.ranking_mode,
                "recommendation_score": inp.recommendation_score,
                "evidence_gaps": gaps,
            }

        return self._call("get_recommendation_explanation", args, _run)


def build_langchain_tools(tools: ChatbotTools) -> dict[str, Any]:
    """Expose the eight tools as LangChain ``StructuredTool`` definitions.

    They are registered for controlled, inspectable tool dispatch and schema
    validation; the workflow router (not free-form model output) decides which
    ones execute, and none are given database write capability.
    """
    from langchain_core.tools import StructuredTool

    specs: list[tuple[str, str, type[BaseModel], Callable[[Any], Any]]] = [
        (
            "search_restaurants",
            "Search active BookMyTable restaurants with structured filters (city, area, cuisines, budget).",
            SearchRestaurantsInput,
            tools.search_restaurants,
        ),
        (
            "get_personalized_recommendations",
            "Rank verified candidate restaurant IDs with the existing NCF recommendation model.",
            PersonalizedRecommendationsInput,
            tools.get_personalized_recommendations,
        ),
        (
            "retrieve_restaurant_knowledge",
            "Retrieve relevant restaurant knowledge chunks from the existing Atlas Vector Search index.",
            RetrievalInput,
            tools.retrieve_restaurant_knowledge,
        ),
        (
            "get_restaurant_details",
            "Fetch verified restaurant details, menu and reviews from the application database.",
            RestaurantRefInput,
            tools.get_restaurant_details,
        ),
        (
            "get_menu_details",
            "Read a verified restaurant's menu categories and items (optionally filtered) from the application database.",
            GetMenuDetailsInput,
            tools.get_menu_details,
        ),
        (
            "check_restaurant_availability",
            "Check live table availability through the existing BookMyTable availability service.",
            AvailabilityInput,
            tools.check_restaurant_availability,
        ),
        (
            "get_user_preferences",
            "Read the authenticated user's own cuisine/city preferences derived from their live history.",
            UserPreferencesInput,
            tools.get_user_preferences,
        ),
        (
            "get_recommendation_explanation",
            "Build a grounded explanation evidence bundle for a previously recommended restaurant.",
            ExplanationInput,
            tools.get_recommendation_explanation,
        ),
    ]
    registry: dict[str, Any] = {}
    for name, description, schema, method in specs:
        def _runner(_method=method, _schema=schema, **kwargs):
            return _method(_schema(**kwargs))

        registry[name] = StructuredTool(
            name=name,
            description=description,
            args_schema=schema,
            func=_runner,
        )
    return registry


__all__ = [
    "TOOL_NAMES",
    "SearchRestaurantsInput",
    "PersonalizedRecommendationsInput",
    "RetrievalInput",
    "RestaurantRefInput",
    "GetMenuDetailsInput",
    "SearchMenuItemsInput",
    "CompareMenuItemsInput",
    "SearchTablesInput",
    "FilterTablesInput",
    "CompareTablesInput",
    "AvailabilityInput",
    "UserPreferencesInput",
    "ExplanationInput",
    "ChatbotTools",
    "build_langchain_tools",
]
