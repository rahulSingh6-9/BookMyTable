"""Read-only MongoDB repository for trusted restaurant and user context data.

Every method issues a fixed, parameterised query against known collections
(no raw query strings from an LLM are ever executed). Only active, approved
discovery restaurants are exposed to the assistant.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Iterable, Mapping

from bson import ObjectId

from app.core.exceptions import RepositoryUnavailableError
from app.core.text import escape_regex, normalize_key

logger = logging.getLogger(__name__)

ACTIVE_DISCOVERY_FILTER: dict[str, Any] = {
    "status": "approved",
    "isActive": True,
    "isDeleted": False,
}

_LIST_PROJECTION = {
    "_id": 1,
    "restaurantId": 1,
    "brandId": 1,
    "name": 1,
    "slug": 1,
    "description": 1,
    "city": 1,
    "area": 1,
    "addressLine1": 1,
    "location": 1,
    "cuisines": 1,
    "tags": 1,
    "averageRating": 1,
    "totalReviews": 1,
    "ratingBreakdown": 1,
    "logo": 1,
    "coverImage": 1,
    "costForTwo": 1,
    "hasMenu": 1,
    "hasTables": 1,
    "reservationEnabled": 1,
    "popularCategories": 1,
    "featuredItems": 1,
    "isFeatured": 1,
    "discoveryRanking": 1,
}


_CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "mumbai": ("mumbai", "bombay"),
    "bombay": ("bombay", "mumbai"),
    "bengaluru": ("bengaluru", "bangalore"),
    "bangalore": ("bangalore", "bengaluru"),
    "kolkata": ("kolkata", "calcutta"),
    "calcutta": ("calcutta", "kolkata"),
    "chennai": ("chennai", "madras"),
    "madras": ("madras", "chennai"),
    "new delhi": ("new delhi", "delhi", "delhi ncr"),
    "delhi": ("delhi", "new delhi", "delhi ncr"),
    "pune": ("pune", "poona"),
    "poona": ("poona", "pune"),
    "gurugram": ("gurugram", "gurgaon"),
    "gurgaon": ("gurgaon", "gurugram"),
}


def _area_patterns(area_text: str) -> list[str]:
    """Build safe, normalized regex patterns for an area/locality lookup.

    Handles common formatting variations in MongoDB (e.g. "Bandra West",
    "Bandra (West)", "Bandra West, Mumbai", "Bandra W") without ever
    hardcoding restaurant names.
    """
    cleaned = re.sub(r"[(),]+", " ", area_text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return []
    patterns: list[str] = [re.escape(cleaned)]
    tokens = cleaned.split(" ")
    if len(tokens) >= 2:
        # Match tokens separated by spaces/punctuation/parentheses, e.g. "Bandra (West)"
        flexible = r"[\s,()\-]+".join(re.escape(tok) for tok in tokens)
        if flexible not in patterns:
            patterns.append(flexible)
        # Direction shorthand: "west"/"w" <-> "w(?:est)?", "east"/"e" <-> "e(?:ast)?", etc.
        dir_map = {
            "west": "w(?:est)?",
            "w": "w(?:est)?",
            "east": "e(?:ast)?",
            "e": "e(?:ast)?",
            "north": "n(?:orth)?",
            "n": "n(?:orth)?",
            "south": "s(?:outh)?",
            "s": "s(?:outh)?",
        }
        alt_tokens = [dir_map.get(tok.lower(), re.escape(tok)) for tok in tokens]
        alt = r"[\s,()\-]+".join(alt_tokens)
        if alt not in patterns:
            patterns.append(alt)
    return patterns


def _city_regex(city_text: str) -> str:
    cleaned = city_text.strip()
    aliases = _CITY_ALIASES.get(cleaned.lower())
    if aliases:
        return "^(?:" + "|".join(escape_regex(a) for a in aliases) + ")$"
    return f"^{escape_regex(cleaned)}$"


def _effective_item_price(item: Mapping[str, Any]) -> float | None:
    for field in ("discountedPrice", "price"):
        val = item.get(field)
        if val is not None and not isinstance(val, bool):
            try:
                num = float(val)
                if num >= 0:
                    return num
            except (TypeError, ValueError):
                continue
    return None


def _oid(value: Any) -> ObjectId | None:
    if isinstance(value, ObjectId):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{24}", value.strip()):
        try:
            return ObjectId(value.strip())
        except Exception:
            return None
    return None


def _sid(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, ObjectId):
        return str(value)
    text = str(value).strip()
    return text or None


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if item is not None and str(item).strip()]
    return []


def _stringify(values: Iterable[Any]) -> list[str]:
    out: list[str] = []
    for value in values:
        text = _sid(value)
        if text and text not in out:
            out.append(text)
    return out


class RestaurantRepository:
    """Fixed, read-only queries used by the chatbot tools."""

    def __init__(self, db) -> None:
        self.db = db
        self._city_cache: tuple[float, list[str]] | None = None
        self._city_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Collection accessors (resolved lazily so importing never connects)
    # ------------------------------------------------------------------ #
    @property
    def discovery(self):
        return self.db["discoveryrestaurants"]

    @property
    def branches(self):
        return self.db["restaurantbranches"]

    @property
    def settings(self):
        return self.db["restaurantsettings"]

    @property
    def menu_categories(self):
        return self.db["menucategories"]

    @property
    def menu_items(self):
        return self.db["menuitems"]

    @property
    def tables(self):
        return self.db["tables"]

    @property
    def reviews(self):
        return self.db["reviews"]

    @property
    def users(self):
        return self.db["users"]

    @property
    def favorites(self):
        return self.db["favorites"]

    @property
    def bookings(self):
        return self.db["bookings"]

    @property
    def interactions(self):
        return self.db["user_interactions"]

    # ------------------------------------------------------------------ #
    # Serialization
    # ------------------------------------------------------------------ #
    @staticmethod
    def serialize_card(doc: Mapping[str, Any]) -> dict[str, Any]:
        restaurant_id = _sid(doc.get("restaurantId")) or _sid(doc.get("_id")) or ""
        slug = (doc.get("slug") or "").strip() or None
        path_id = slug or restaurant_id
        has_tables = bool(doc.get("hasTables"))
        reservation_enabled = bool(doc.get("reservationEnabled"))
        booking_url = f"/restaurant/{path_id}/book" if (has_tables or reservation_enabled) and path_id else None
        description = (doc.get("description") or "").strip() or None
        cost = doc.get("costForTwo")
        try:
            cost_value = float(cost) if cost is not None and not isinstance(cost, bool) else None
        except (TypeError, ValueError):
            cost_value = None
        try:
            rating = float(doc.get("averageRating") or 0)
        except (TypeError, ValueError):
            rating = 0.0
        try:
            total_reviews = int(doc.get("totalReviews") or 0)
        except (TypeError, ValueError):
            total_reviews = 0
        return {
            "restaurant_id": restaurant_id,
            "discovery_id": _sid(doc.get("_id")),
            "name": (doc.get("name") or "Restaurant").strip(),
            "slug": slug,
            "image": (doc.get("coverImage") or doc.get("logo") or None),
            "cuisines": _as_list(doc.get("cuisines")),
            "tags": _as_list(doc.get("tags")),
            "description": description,
            "city": (doc.get("city") or "").strip() or None,
            "area": (doc.get("area") or "").strip() or None,
            "address": (doc.get("addressLine1") or doc.get("area") or "").strip() or None,
            "average_rating": round(max(0.0, min(5.0, rating)), 2),
            "total_reviews": max(0, total_reviews),
            "cost_for_two": cost_value,
            "has_tables": has_tables,
            "reservation_enabled": reservation_enabled,
            "has_menu": bool(doc.get("hasMenu")),
            "popular_categories": _as_list(doc.get("popularCategories"))[:10],
            "featured_items": _as_list(doc.get("featuredItems"))[:10],
            "is_featured": bool(doc.get("isFeatured")),
            "discovery_ranking": float(doc.get("discoveryRanking") or 0),
            "detail_url": f"/restaurant/{path_id}" if path_id else "/discover",
            "booking_url": booking_url,
        }

    @staticmethod
    def card_public(card: Mapping[str, Any]) -> dict[str, Any]:
        """Card fields safe to persist/return (drops internal helper fields)."""
        public_fields = (
            "restaurant_id",
            "discovery_id",
            "name",
            "slug",
            "image",
            "cuisines",
            "average_rating",
            "total_reviews",
            "cost_for_two",
            "city",
            "area",
            "address",
            "description",
            "has_tables",
            "reservation_enabled",
            "detail_url",
            "booking_url",
        )
        return {key: card.get(key) for key in public_fields if key in card}

    # ------------------------------------------------------------------ #
    # City canonicalization
    # ------------------------------------------------------------------ #
    def known_cities(self) -> list[str]:
        now = time.monotonic()
        cached = self._city_cache
        if cached and now - cached[0] < 300:
            return list(cached[1])
        with self._city_lock:
            cached = self._city_cache
            if cached and now - cached[0] < 300:
                return list(cached[1])
            try:
                cities = [str(c).strip() for c in self.discovery.distinct("city", ACTIVE_DISCOVERY_FILTER) if c and str(c).strip()]
            except Exception as exc:  # pragma: no cover - live DB dependent
                logger.warning("known_cities lookup failed: %s", type(exc).__name__)
                cities = []
            unique: list[str] = []
            seen: set[str] = set()
            for city in sorted(cities, key=lambda c: c.casefold()):
                key = city.casefold()
                if key not in seen:
                    seen.add(key)
                    unique.append(city)
            self._city_cache = (now, unique)
            return list(unique)

    def canonical_city(self, value: str | None) -> str | None:
        if not value:
            return None
        cleaned = str(value).strip()
        if not cleaned:
            return None
        for city in self.known_cities():
            if city.casefold() == cleaned.casefold():
                return city
        return cleaned

    # ------------------------------------------------------------------ #
    # Search
    # ------------------------------------------------------------------ #
    def search_restaurants(
        self,
        *,
        city: str | None = None,
        area: str | None = None,
        cuisines: Iterable[str] | None = None,
        budget_max: float | None = None,
        budget_min: float | None = None,
        keyword: str | None = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        """Structured candidate retrieval with hard filters.

        City, area, cuisines (any-of) and an explicit cost-for-two budget are
        hard constraints. Restaurants without a recorded costForTwo are
        excluded when a budget constraint is explicit because the price
        cannot be verified.
        """
        query: dict[str, Any] = dict(ACTIVE_DISCOVERY_FILTER)
        clauses: list[dict[str, Any]] = []
        if city and city.strip():
            clauses.append({"city": {"$regex": _city_regex(city.strip()), "$options": "i"}})
        if area and area.strip():
            area_cleaned = area.strip()
            patterns = _area_patterns(area_cleaned)
            area_or: list[dict[str, Any]] = []
            for pat in patterns:
                area_or.append({"area": {"$regex": pat, "$options": "i"}})
                area_or.append({"addressLine1": {"$regex": pat, "$options": "i"}})
            area_or.append({"tags": {"$regex": escape_regex(area_cleaned), "$options": "i"}})
            clauses.append({"$or": area_or})

        cuisine_list = [c.strip() for c in (cuisines or []) if isinstance(c, str) and c.strip()]
        if cuisine_list:
            clauses.append(
                {
                    "$or": [
                        {"cuisines": {"$regex": escape_regex(c), "$options": "i"}}
                        for c in cuisine_list[:8]
                    ]
                }
            )

        budget_filter: dict[str, Any] = {}
        if budget_max is not None:
            budget_filter["$lte"] = float(budget_max)
        if budget_min is not None and float(budget_min) > 0:
            budget_filter["$gte"] = float(budget_min)
        if budget_filter:
            budget_filter["$ne"] = None
            budget_filter["$type"] = "number"
            clauses.append({"costForTwo": budget_filter})

        if keyword and keyword.strip():
            pattern = escape_regex(keyword.strip()[:60])
            clauses.append(
                {
                    "$or": [
                        {"name": {"$regex": pattern, "$options": "i"}},
                        {"cuisines": {"$regex": pattern, "$options": "i"}},
                        {"tags": {"$regex": pattern, "$options": "i"}},
                        {"description": {"$regex": pattern, "$options": "i"}},
                        {"popularCategories": {"$regex": pattern, "$options": "i"}},
                        {"featuredItems": {"$regex": pattern, "$options": "i"}},
                    ]
                }
            )

        if clauses:
            query["$and"] = clauses

        safe_limit = max(1, min(80, int(limit)))
        try:
            cursor = (
                self.discovery.find(query, _LIST_PROJECTION)
                .sort([("averageRating", -1), ("totalReviews", -1), ("name", 1)])
                .limit(safe_limit)
            )
            docs = list(cursor)
        except Exception as exc:
            raise RepositoryUnavailableError(f"restaurant search failed: {type(exc).__name__}") from exc
        return [self.serialize_card(doc) for doc in docs]

    # ------------------------------------------------------------------ #
    # Lookups
    # ------------------------------------------------------------------ #
    def _find_active(self, query: Mapping[str, Any], *, limit: int = 5, sort: list[tuple[str, int]] | None = None) -> list[dict[str, Any]]:
        final_query = dict(ACTIVE_DISCOVERY_FILTER)
        final_query.update(dict(query))
        try:
            cursor = self.discovery.find(final_query, _LIST_PROJECTION)
            if sort:
                cursor = cursor.sort(sort)
            return list(cursor.limit(limit))
        except Exception as exc:
            raise RepositoryUnavailableError(f"restaurant lookup failed: {type(exc).__name__}") from exc

    def get_restaurant_by_id(self, restaurant_id: str) -> dict[str, Any] | None:
        """Fetch one active restaurant by branch id, discovery id or slug."""
        if not restaurant_id:
            return None
        oid = _oid(restaurant_id)
        if oid is not None:
            docs = self._find_active({"$or": [{"restaurantId": oid}, {"_id": oid}]}, limit=1)
            if docs:
                return self.serialize_card(docs[0])
        text = str(restaurant_id).strip()
        if text:
            docs = self._find_active(
                {"slug": {"$regex": f"^{escape_regex(text)}$", "$options": "i"}},
                limit=1,
            )
            if docs:
                return self.serialize_card(docs[0])
        return None

    def get_restaurant_doc_by_reference(self, reference: str) -> dict[str, Any] | None:
        """Resolve a user/LLM supplied reference (id, slug or name) safely."""
        if not reference:
            return None
        ref = str(reference).strip()
        if not ref or len(ref) > 160:
            return None
        oid = _oid(ref)
        if oid is not None:
            docs = self._find_active({"$or": [{"restaurantId": oid}, {"_id": oid}]}, limit=1)
            if docs:
                return docs[0]
        # Slug match (exact, case-insensitive)
        docs = self._find_active({"slug": {"$regex": f"^{escape_regex(ref)}$", "$options": "i"}}, limit=1)
        if docs:
            return docs[0]
        # Exact name match
        sort = [("averageRating", -1), ("totalReviews", -1), ("name", 1)]
        docs = self._find_active({"name": {"$regex": f"^{escape_regex(ref)}$", "$options": "i"}}, limit=3, sort=sort)
        if docs:
            return docs[0]
        # Substring name match (only for reasonably long references)
        if len(ref) >= 3:
            docs = self._find_active({"name": {"$regex": escape_regex(ref), "$options": "i"}}, limit=3, sort=sort)
            if docs:
                return docs[0]
        return None

    def get_restaurants_by_restaurant_ids(self, restaurant_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Batch map ``restaurantId`` -> serialized card (order independent)."""
        ids = _stringify(restaurant_ids)
        oids = [oid for oid in (_oid(value) for value in ids) if oid is not None]
        if not oids:
            return {}
        try:
            docs = list(self.discovery.find({**ACTIVE_DISCOVERY_FILTER, "restaurantId": {"$in": oids}}, _LIST_PROJECTION).limit(max(1, len(oids))))
        except Exception as exc:
            raise RepositoryUnavailableError(f"batch lookup failed: {type(exc).__name__}") from exc
        result: dict[str, dict[str, Any]] = {}
        for doc in docs:
            card = self.serialize_card(doc)
            result[card["restaurant_id"]] = card
        return result

    # ------------------------------------------------------------------ #
    # Details
    # ------------------------------------------------------------------ #
    def get_restaurant_details(self, reference: str) -> dict[str, Any] | None:
        doc = self.get_restaurant_doc_by_reference(reference)
        if not doc:
            return None
        card = self.serialize_card(doc)
        branch_oid = _oid(doc.get("restaurantId"))
        branch: dict[str, Any] | None = None
        settings: dict[str, Any] | None = None
        categories: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        reviews: list[dict[str, Any]] = []

        if branch_oid is not None:
            try:
                branch = self.branches.find_one({"_id": branch_oid})
            except Exception as exc:  # pragma: no cover - live DB dependent
                logger.warning("branch details lookup failed: %s", type(exc).__name__)
            try:
                settings = self.settings.find_one({"branch": branch_oid})
            except Exception as exc:  # pragma: no cover
                logger.warning("settings lookup failed: %s", type(exc).__name__)
            try:
                categories = list(
                    self.menu_categories.find(
                        {"branch": branch_oid, "isActive": True},
                        {"name": 1, "description": 1, "order": 1},
                    )
                    .sort("order", 1)
                    .limit(10)
                )
            except Exception as exc:  # pragma: no cover
                logger.warning("menu categories lookup failed: %s", type(exc).__name__)
            try:
                items = list(
                    self.menu_items.find(
                        {"branch": branch_oid, "isActive": True},
                        {
                            "name": 1,
                            "description": 1,
                            "price": 1,
                            "discountedPrice": 1,
                            "foodType": 1,
                            "category": 1,
                            "image": 1,
                            "isAvailable": 1,
                            "isRecommended": 1,
                            "isChefSpecial": 1,
                            "tags": 1,
                        },
                    )
                    .sort([("isRecommended", -1), ("order", 1), ("name", 1)])
                    .limit(60)
                )
            except Exception as exc:  # pragma: no cover
                logger.warning("menu items lookup failed: %s", type(exc).__name__)
            try:
                reviews = list(
                    self.reviews.find(
                        {"restaurant": {"$in": [branch_oid, str(branch_oid)]}, "status": "published"},
                        {"overallRating": 1, "review": 1, "createdAt": 1},
                    )
                    .sort("createdAt", -1)
                    .limit(3)
                )
            except Exception as exc:  # pragma: no cover
                logger.warning("reviews lookup failed: %s", type(exc).__name__)

        opening_hours: dict[str, Any] = {}
        raw_hours = (branch or {}).get("openingHours")
        if isinstance(raw_hours, Mapping):
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
                slot = raw_hours.get(day)
                if isinstance(slot, Mapping):
                    opening_hours[day] = {
                        "open": slot.get("open"),
                        "close": slot.get("close"),
                        "isClosed": bool(slot.get("isClosed", False)),
                    }

        raw_settings = settings or {}
        booking_policy = {
            "auto_accept": bool(raw_settings.get("autoAcceptBookings", True)),
            "requires_manual_confirmation": bool(raw_settings.get("requireManualConfirmation", False)),
            "min_guests": raw_settings.get("minGuestsPerBooking"),
            "max_guests": raw_settings.get("maxGuestsPerBooking"),
            "advance_booking_days": raw_settings.get("advanceBookingDays"),
            "cancellation_policy": (str(raw_settings.get("cancellationPolicy") or "").strip() or None),
            "cancellation_allowed_before_minutes": raw_settings.get("cancellationAllowedBeforeMinutes"),
            "deposit_required": bool(raw_settings.get("depositRequired", False)),
            "slot_interval_minutes": raw_settings.get("timeSlotInterval"),
            "slot_duration_minutes": raw_settings.get("slotDuration"),
        }

        menu_categories = [
            {
                "name": _clean(cat.get("name"), 80),
                "description": _clean(cat.get("description"), 160) or None,
            }
            for cat in categories
            if _clean(cat.get("name"), 80)
        ]
        category_by_id: dict[str, str] = {}
        for cat in categories:
            cat_id = _sid(cat.get("_id"))
            cat_name = _clean(cat.get("name"), 80)
            if cat_id and cat_name:
                category_by_id[cat_id] = cat_name

        menu_items = []
        for item in items:
            price = item.get("price")
            try:
                price_value = float(price) if price is not None and not isinstance(price, bool) else None
            except (TypeError, ValueError):
                price_value = None
            discounted = item.get("discountedPrice")
            try:
                discounted_value = (
                    float(discounted)
                    if discounted is not None and not isinstance(discounted, bool)
                    else None
                )
            except (TypeError, ValueError):
                discounted_value = None
            cat_id = _sid(item.get("category"))
            menu_items.append(
                {
                    "item_id": _sid(item.get("_id")),
                    "name": _clean(item.get("name"), 100),
                    "description": _clean(item.get("description"), 200) or None,
                    "price": price_value,
                    "discounted_price": discounted_value,
                    "image": (str(item.get("image") or "").strip() or None),
                    "category": category_by_id.get(cat_id) if cat_id else None,
                    "food_type": _clean(item.get("foodType"), 20) or None,
                    "is_available": bool(item.get("isAvailable", True)),
                    "is_recommended": bool(item.get("isRecommended")),
                    "is_chef_special": bool(item.get("isChefSpecial")),
                    "tags": _as_list(item.get("tags"))[:8],
                }
            )

        review_list = []
        for review in reviews:
            text = _clean(review.get("review"), 280)
            if not text:
                continue
            try:
                rating = float(review.get("overallRating") or 0)
            except (TypeError, ValueError):
                rating = 0.0
            review_list.append({"rating": round(rating, 1), "excerpt": text})

        return {
            "restaurant": self.card_public(card),
            "description": card.get("description"),
            "tags": card.get("tags", []),
            "opening_hours": opening_hours,
            "booking_policy": booking_policy,
            "menu": {"categories": menu_categories, "items": menu_items},
            "reviews": review_list,
        }

    # ------------------------------------------------------------------ #
    # Deterministic menu intelligence queries
    # ------------------------------------------------------------------ #
    def search_menu_items(
        self,
        *,
        restaurant_reference: str,
        query: str | None = None,
        category: str | None = None,
        food_types: Iterable[str] | None = None,
        price_min: float | None = None,
        price_max: float | None = None,
        available_only: bool = True,
        sort_by: str = "recommended",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Deterministic MongoDB-backed menu search, filter & sort."""
        if price_min is not None and price_max is not None and float(price_min) > float(price_max):
            raise ValueError("price_min cannot be greater than price_max")

        doc = self.get_restaurant_doc_by_reference(restaurant_reference)
        if not doc:
            return {
                "found": False,
                "restaurant": None,
                "categories": [],
                "items": [],
                "total_items": 0,
                "match_count": 0,
                "returned_items": 0,
            }

        card = self.serialize_card(doc)
        branch_oid = _oid(doc.get("restaurantId"))
        if branch_oid is None:
            return {
                "found": True,
                "restaurant": self.card_public(card),
                "categories": [],
                "items": [],
                "total_items": 0,
                "match_count": 0,
                "returned_items": 0,
            }

        try:
            categories_docs = list(
                self.menu_categories.find(
                    {"branch": branch_oid, "isActive": True},
                    {"name": 1, "description": 1, "order": 1},
                ).sort("order", 1)
            )
        except Exception as exc:
            raise RepositoryUnavailableError(f"menu category lookup failed: {type(exc).__name__}") from exc

        cat_name_by_id: dict[str, str] = {}
        cat_oids_matching: list[Any] = []
        cat_filter_key = (category or "").strip().casefold()
        for cat in categories_docs:
            cid = _sid(cat.get("_id"))
            cname = _clean(cat.get("name"), 80)
            if cid and cname:
                cat_name_by_id[cid] = cname
                if cat_filter_key and cat_filter_key in cname.casefold():
                    cat_oids_matching.append(cat.get("_id"))

        mongo_filter: dict[str, Any] = {"branch": branch_oid, "isActive": True}
        if available_only:
            mongo_filter["isAvailable"] = True

        normalized_food_types = [
            ft.strip().lower()
            for ft in (food_types or [])
            if isinstance(ft, str) and ft.strip()
        ]
        food_alias = {
            "vegetarian": "veg",
            "veg": "veg",
            "non-veg": "non_veg",
            "non_veg": "non_veg",
            "nonveg": "non_veg",
            "vegan": "vegan",
            "egg": "egg",
            "eggetarian": "egg",
            "jain": "jain",
        }
        resolved_foods = sorted({food_alias.get(ft, ft) for ft in normalized_food_types})
        if resolved_foods:
            mongo_filter["foodType"] = {"$in": resolved_foods}

        if cat_filter_key:
            if not cat_oids_matching:
                return {
                    "found": True,
                    "restaurant": self.card_public(card),
                    "categories": [v for v in cat_name_by_id.values()],
                    "items": [],
                    "total_items": 0,
                    "match_count": 0,
                    "returned_items": 0,
                }
            mongo_filter["category"] = {"$in": cat_oids_matching}

        if query and query.strip():
            pat = escape_regex(query.strip()[:80])
            mongo_filter["$or"] = [
                {"name": {"$regex": pat, "$options": "i"}},
                {"description": {"$regex": pat, "$options": "i"}},
                {"shortDescription": {"$regex": pat, "$options": "i"}},
                {"tags": {"$regex": pat, "$options": "i"}},
            ]

        projection = {
            "_id": 1,
            "name": 1,
            "description": 1,
            "shortDescription": 1,
            "price": 1,
            "discountedPrice": 1,
            "foodType": 1,
            "category": 1,
            "image": 1,
            "isAvailable": 1,
            "isRecommended": 1,
            "isChefSpecial": 1,
            "tags": 1,
            "order": 1,
        }
        try:
            raw_items = list(self.menu_items.find(mongo_filter, projection).limit(200))
        except Exception as exc:
            raise RepositoryUnavailableError(f"menu item query failed: {type(exc).__name__}") from exc

        results: list[dict[str, Any]] = []
        min_v = float(price_min) if price_min is not None else None
        max_v = float(price_max) if price_max is not None else None
        for item in raw_items:
            eff_price = _effective_item_price(item)
            if (min_v is not None or max_v is not None) and eff_price is None:
                continue
            if min_v is not None and eff_price is not None and eff_price < min_v:
                continue
            if max_v is not None and eff_price is not None and eff_price > max_v:
                continue

            raw_price = item.get("price")
            try:
                base_price = (
                    float(raw_price)
                    if raw_price is not None and not isinstance(raw_price, bool)
                    else None
                )
            except (TypeError, ValueError):
                base_price = None
            raw_disc = item.get("discountedPrice")
            try:
                disc_price = (
                    float(raw_disc)
                    if raw_disc is not None and not isinstance(raw_disc, bool)
                    else None
                )
            except (TypeError, ValueError):
                disc_price = None

            cid = _sid(item.get("category"))
            results.append(
                {
                    "item_id": _sid(item.get("_id")),
                    "name": _clean(item.get("name"), 100),
                    "image": (str(item.get("image") or "").strip() or None),
                    "category": cat_name_by_id.get(cid) if cid else None,
                    "description": _clean(
                        item.get("description") or item.get("shortDescription"), 220
                    )
                    or None,
                    "price": base_price,
                    "discounted_price": disc_price,
                    "effective_price": eff_price,
                    "currency": "INR",
                    "food_type": _clean(item.get("foodType"), 20) or None,
                    "is_available": bool(item.get("isAvailable", True)),
                    "is_recommended": bool(item.get("isRecommended")),
                    "is_chef_special": bool(item.get("isChefSpecial")),
                    "tags": _as_list(item.get("tags"))[:8],
                    "restaurant_id": card.get("restaurant_id"),
                    "restaurant_name": card.get("name"),
                    "restaurant_slug": card.get("slug"),
                }
            )

        if sort_by == "price_asc":
            results.sort(
                key=lambda x: (
                    x["effective_price"] is None,
                    x["effective_price"] if x["effective_price"] is not None else float("inf"),
                    x["name"].casefold(),
                )
            )
        elif sort_by == "price_desc":
            results.sort(
                key=lambda x: (
                    x["effective_price"] is None,
                    -(x["effective_price"] if x["effective_price"] is not None else -1.0),
                    x["name"].casefold(),
                )
            )
        else:
            results.sort(
                key=lambda x: (
                    not x["is_recommended"],
                    not x["is_chef_special"],
                    x["name"].casefold(),
                )
            )

        safe_limit = max(1, min(50, int(limit)))
        trimmed = results[:safe_limit]
        return {
            "found": True,
            "restaurant": self.card_public(card),
            "categories": list(cat_name_by_id.values()),
            "items": trimmed,
            "total_items": len(raw_items),
            "match_count": len(results),
            "returned_items": len(trimmed),
        }

    def compare_menu_items(
        self,
        *,
        restaurant_reference: str,
        item_names: Iterable[str],
    ) -> dict[str, Any]:
        """Compare specific dishes deterministically by real database prices."""
        names = [n.strip() for n in (item_names or []) if isinstance(n, str) and n.strip()]
        if len(names) < 2:
            return {
                "found": False,
                "restaurant": None,
                "items": [],
                "missing": names,
                "cheapest": None,
                "most_expensive": None,
                "price_difference": None,
            }

        all_menu = self.search_menu_items(
            restaurant_reference=restaurant_reference,
            available_only=False,
            limit=50,
        )
        if not all_menu.get("found"):
            return {
                "found": False,
                "restaurant": None,
                "items": [],
                "missing": names,
                "cheapest": None,
                "most_expensive": None,
                "price_difference": None,
            }

        pool = all_menu.get("items") or []
        matched: list[dict[str, Any]] = []
        missing: list[str] = []
        seen_ids: set[str] = set()
        for wanted in names[:6]:
            wk = wanted.casefold()
            hit = next(
                (i for i in pool if i.get("name", "").casefold() == wk),
                None,
            ) or next(
                (i for i in pool if wk in i.get("name", "").casefold()),
                None,
            )
            if hit:
                key = str(hit.get("item_id") or hit.get("name"))
                if key not in seen_ids:
                    seen_ids.add(key)
                    matched.append(hit)
            else:
                missing.append(wanted)

        priced = [i for i in matched if i.get("effective_price") is not None]
        priced.sort(key=lambda i: i["effective_price"])
        cheapest = priced[0] if priced else None
        most_expensive = priced[-1] if priced else None
        diff = (
            round(most_expensive["effective_price"] - cheapest["effective_price"], 2)
            if cheapest and most_expensive and len(priced) >= 2
            else None
        )
        return {
            "found": True,
            "restaurant": all_menu.get("restaurant"),
            "items": matched,
            "missing": missing,
            "cheapest": cheapest,
            "most_expensive": most_expensive,
            "price_difference": diff,
        }

    # ------------------------------------------------------------------ #
    # Deterministic table intelligence queries (direct MongoDB `tables`)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _serialize_table_doc(doc: Mapping[str, Any], card: Mapping[str, Any]) -> dict[str, Any]:
        price_source = str(doc.get("priceSource") or "none").strip() or "none"
        raw_override = doc.get("tablePriceOverride")
        raw_resolved = doc.get("resolvedPrice")

        def _num(val: Any) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        override_val = _num(raw_override)
        resolved_val = _num(raw_resolved)

        if override_val is not None and override_val >= 0:
            price_value: float | None = override_val
            if price_source == "none":
                price_source = "override"
        elif price_source != "none" and resolved_val is not None and resolved_val >= 0:
            price_value = resolved_val
        elif resolved_val is not None and resolved_val > 0:
            price_value = resolved_val
        else:
            price_value = None

        min_spend_raw = _num(doc.get("minimumSpend"))
        min_spend = min_spend_raw if min_spend_raw is not None and min_spend_raw > 0 else None
        features = _as_list(doc.get("features"))[:12]

        return {
            "table_id": _sid(doc.get("_id")),
            "name": _clean(doc.get("tableCode"), 60) or _clean(doc.get("displayName"), 60) or "Table",
            "display_name": _clean(doc.get("displayName"), 80) or None,
            "type": _clean(doc.get("type"), 40) or None,
            "capacity": int(doc["capacity"]) if isinstance(doc.get("capacity"), (int, float)) and not isinstance(doc.get("capacity"), bool) else None,
            "min_capacity": int(doc["minCapacity"]) if isinstance(doc.get("minCapacity"), (int, float)) and not isinstance(doc.get("minCapacity"), bool) else None,
            "max_capacity": int(doc["maxCapacity"]) if isinstance(doc.get("maxCapacity"), (int, float)) and not isinstance(doc.get("maxCapacity"), bool) else None,
            "price": price_value,
            "price_source": price_source,
            "minimum_spend": min_spend,
            "requires_deposit": bool(doc.get("requiresDeposit", False)),
            "currency": "INR",
            "floor_label": _clean(doc.get("floorLabel"), 60) or None,
            "section_label": _clean(doc.get("sectionLabel"), 60) or None,
            "features": features,
            "status": _clean(doc.get("status"), 32) or None,
            "is_available": str(doc.get("status") or "available").lower() not in {"inactive", "maintenance"},
            "available_slots": [],
            "restaurant_id": card.get("restaurant_id"),
            "restaurant_name": card.get("name"),
            "restaurant_slug": card.get("slug"),
        }

    def search_tables(
        self,
        *,
        restaurant_reference: str,
        price_min: float | None = None,
        price_max: float | None = None,
        min_capacity: int | None = None,
        table_type: str | None = None,
        features: Iterable[str] | None = None,
        sort_by: str = "price_asc",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Query the MongoDB `tables` collection directly for table pricing/discovery.

        Does NOT require date, time or party_size — intended for price-only,
        cheapest/most-expensive, and table attribute queries.
        """
        if price_min is not None and price_max is not None and float(price_min) > float(price_max):
            raise ValueError("price_min cannot be greater than price_max")

        doc = self.get_restaurant_doc_by_reference(restaurant_reference)
        if not doc:
            return {
                "found": False,
                "restaurant": None,
                "tables": [],
                "total_tables": 0,
                "priced_count": 0,
                "missing_price_count": 0,
                "cheapest_table": None,
                "most_expensive_table": None,
                "pricing_missing": True,
            }

        card = self.serialize_card(doc)
        branch_oid = _oid(doc.get("restaurantId"))
        if branch_oid is None:
            return {
                "found": True,
                "restaurant": self.card_public(card),
                "tables": [],
                "total_tables": 0,
                "priced_count": 0,
                "missing_price_count": 0,
                "cheapest_table": None,
                "most_expensive_table": None,
                "pricing_missing": True,
            }

        mongo_filter: dict[str, Any] = {
            "branch": branch_oid,
            "isActive": True,
            "isDeleted": {"$ne": True},
            "status": {"$nin": ["inactive", "maintenance"]},
        }
        if min_capacity is not None and int(min_capacity) > 0:
            mongo_filter["capacity"] = {"$gte": int(min_capacity)}
        if table_type and table_type.strip():
            mongo_filter["type"] = {"$regex": escape_regex(table_type.strip()), "$options": "i"}

        projection = {
            "_id": 1,
            "tableCode": 1,
            "displayName": 1,
            "capacity": 1,
            "minCapacity": 1,
            "maxCapacity": 1,
            "type": 1,
            "floorLabel": 1,
            "sectionLabel": 1,
            "features": 1,
            "status": 1,
            "requiresDeposit": 1,
            "minimumSpend": 1,
            "tablePriceOverride": 1,
            "priceSource": 1,
            "resolvedPrice": 1,
        }
        try:
            raw_tables = list(self.tables.find(mongo_filter, projection).limit(200))
        except Exception as exc:
            raise RepositoryUnavailableError(f"table lookup failed: {type(exc).__name__}") from exc

        feature_keys = [f.strip().casefold() for f in (features or []) if isinstance(f, str) and f.strip()]
        has_price_filter = price_min is not None or price_max is not None
        min_v = float(price_min) if price_min is not None else None
        max_v = float(price_max) if price_max is not None else None

        serialized_all = [self._serialize_table_doc(t, card) for t in raw_tables]
        filtered: list[dict[str, Any]] = []
        missing_price_count = 0
        for tbl in serialized_all:
            if feature_keys:
                combined = " ".join(
                    [str(f).casefold() for f in (tbl.get("features") or [])]
                    + [str(tbl.get("type") or "").casefold(), str(tbl.get("section_label") or "").casefold()]
                )
                if not all(fk in combined for fk in feature_keys):
                    continue
            pval = tbl.get("price")
            if pval is None:
                missing_price_count += 1
            if has_price_filter:
                if pval is None:
                    continue
                if min_v is not None and pval < min_v:
                    continue
                if max_v is not None and pval > max_v:
                    continue
            filtered.append(tbl)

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

        priced = sorted(
            [t for t in filtered if t.get("price") is not None],
            key=lambda t: (float(t["price"]), str(t.get("name") or "")),
        )
        safe_limit = max(1, min(50, int(limit)))
        return {
            "found": True,
            "restaurant": self.card_public(card),
            "tables": filtered[:safe_limit],
            "total_tables": len(raw_tables),
            "match_count": len(filtered),
            "priced_count": len(priced),
            "missing_price_count": missing_price_count,
            "cheapest_table": priced[0] if priced else None,
            "most_expensive_table": priced[-1] if priced else None,
            "pricing_missing": len(priced) == 0,
        }

    # ------------------------------------------------------------------ #
    # Authenticated user context (never accepts another user's id)
    # ------------------------------------------------------------------ #
    def get_user_context(self, user_id: str) -> dict[str, Any]:
        empty = {
            "user_id": user_id,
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
        oid = _oid(user_id)
        if oid is None:
            return empty

        language = None
        favorite_ids: list[str] = []
        booking_ids: list[str] = []
        interaction_ids: list[str] = []
        action_weights: dict[str, int] = {}
        interaction_count = 0

        try:
            user_doc = self.users.find_one({"_id": oid}, {"preferences.language": 1})
            if user_doc:
                language = ((user_doc.get("preferences") or {}).get("language") or None)
        except Exception as exc:  # pragma: no cover
            logger.warning("user lookup failed: %s", type(exc).__name__)

        try:
            for fav in self.favorites.find({"user": oid}, {"restaurantId": 1}).sort("createdAt", -1).limit(20):
                rid = _sid(fav.get("restaurantId"))
                if rid and rid not in favorite_ids:
                    favorite_ids.append(rid)
        except Exception as exc:  # pragma: no cover
            logger.warning("favorites lookup failed: %s", type(exc).__name__)

        try:
            for booking in (
                self.bookings.find(
                    {"userId": {"$in": [oid, str(oid)]}, "status": {"$nin": ["cancelled", "failed"]}},
                    {"restaurantId": 1},
                )
                .sort("createdAt", -1)
                .limit(20)
            ):
                rid = _sid(booking.get("restaurantId"))
                if rid and rid not in booking_ids:
                    booking_ids.append(rid)
        except Exception as exc:  # pragma: no cover
            logger.warning("bookings lookup failed: %s", type(exc).__name__)

        try:
            positive_actions = {
                "restaurant_view",
                "restaurant_card_click",
                "restaurant_details_open",
                "favorite_add",
                "booking_complete",
                "menu_item_view",
            }
            for event in (
                self.interactions.find(
                    {"user_id": oid},
                    {"action": 1, "restaurant_id": 1, "timestamp": 1, "createdAt": 1},
                )
                .sort([("timestamp", -1), ("createdAt", -1)])
                .limit(100)
            ):
                interaction_count += 1
                action = str(event.get("action") or "")
                rid = _sid(event.get("restaurant_id"))
                if action in positive_actions and rid and rid not in interaction_ids:
                    interaction_ids.append(rid)
                if rid and action in positive_actions:
                    action_weights[rid] = action_weights.get(rid, 0) + (2 if action in {"favorite_add", "booking_complete"} else 1)
        except Exception as exc:  # pragma: no cover
            logger.warning("interactions lookup failed: %s", type(exc).__name__)

        all_ids: list[str] = []
        for rid in booking_ids + favorite_ids + interaction_ids:
            if rid not in all_ids:
                all_ids.append(rid)

        cards: dict[str, dict[str, Any]] = {}
        if all_ids:
            try:
                oids = [o for o in (_oid(v) for v in all_ids) if o is not None]
                clauses = []
                if oids:
                    clauses.extend([{"restaurantId": {"$in": oids}}, {"_id": {"$in": oids}}])
                clauses.append({"slug": {"$in": all_ids[:60]}})
                for doc in self.discovery.find({**ACTIVE_DISCOVERY_FILTER, "$or": clauses}, _LIST_PROJECTION).limit(80):
                    card = self.serialize_card(doc)
                    cards[card["restaurant_id"]] = card
                    if card.get("slug"):
                        cards[card["slug"]] = card
                    if card.get("discovery_id"):
                        cards[card["discovery_id"]] = card
            except Exception as exc:  # pragma: no cover
                logger.warning("user history restaurant mapping failed: %s", type(exc).__name__)

        cuisine_scores: dict[str, float] = {}
        city_scores: dict[str, float] = {}

        def accumulate(ids: Iterable[str], weight: float) -> None:
            for rid in ids:
                card = cards.get(rid)
                if not card:
                    continue
                for cuisine in card.get("cuisines") or []:
                    key = str(cuisine).strip()
                    if key:
                        cuisine_scores[key] = cuisine_scores.get(key, 0.0) + weight
                city = str(card.get("city") or "").strip()
                if city:
                    city_scores[city] = city_scores.get(city, 0.0) + weight

        accumulate(booking_ids, 3.0)
        accumulate(favorite_ids, 2.0)
        accumulate(interaction_ids, 1.0)

        top_cuisines = [name for name, _ in sorted(cuisine_scores.items(), key=lambda kv: (-kv[1], kv[0].casefold()))[:5]]
        top_cities = [name for name, _ in sorted(city_scores.items(), key=lambda kv: (-kv[1], kv[0].casefold()))[:3]]

        has_history = bool(favorite_ids or booking_ids or interaction_ids)
        return {
            "user_id": user_id,
            "has_history": has_history,
            "interaction_count": interaction_count,
            "favorite_restaurant_ids": favorite_ids[:20],
            "booked_restaurant_ids": booking_ids[:20],
            "recent_restaurant_ids": interaction_ids[:20],
            "top_cuisines": top_cuisines,
            "top_cities": top_cities,
            "derived_city": top_cities[0] if top_cities else None,
            "language": language,
        }


def _clean(value: Any, max_length: int) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", str(value or ""))).strip()[:max_length]


__all__ = ["RestaurantRepository", "ACTIVE_DISCOVERY_FILTER"]
