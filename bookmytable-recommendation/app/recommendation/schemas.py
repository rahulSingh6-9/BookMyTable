"""Pydantic contracts for recommendation preferences, grounded cards and sources."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------- #
# Intents / shared literals
# --------------------------------------------------------------------------- #
Intent = Literal[
    "restaurant_discovery",
    "personalized_recommendation",
    "cuisine_search",
    "budget_search",
    "ambience_search",
    "menu_search",
    "restaurant_details",
    "availability_check",
    "recommendation_explanation",
    "preference_refinement",
    "booking_navigation",
    "general_conversation",
]

INTENTS: tuple[str, ...] = (
    "restaurant_discovery",
    "personalized_recommendation",
    "cuisine_search",
    "budget_search",
    "ambience_search",
    "menu_search",
    "restaurant_details",
    "availability_check",
    "recommendation_explanation",
    "preference_refinement",
    "booking_navigation",
    "general_conversation",
)

DISCOVERY_INTENTS = {
    "restaurant_discovery",
    "cuisine_search",
    "budget_search",
    "ambience_search",
    "menu_search",
    "preference_refinement",
}

CLEARABLE_FIELDS = {
    "city",
    "area",
    "cuisines",
    "budget",
    "party_size",
    "occasion",
    "ambience",
    "food_preferences",
    "facilities",
    "menu_preferences",
    "date",
    "time",
    "all",
}

BudgetScope = Literal["total", "per_person", "for_two", "unspecified"]


# --------------------------------------------------------------------------- #
# Preferences and grounded recommendation contracts
# --------------------------------------------------------------------------- #
class BudgetPreference(BaseModel):
    """Budget normalised to a cost-for-two ceiling when party size is known.

    ``stated_max`` keeps exactly what the user said (e.g. ₹1500 for four
    people) and ``max`` is the cost-for-two ceiling used for filtering:
      * total budget for N guests -> stated * 2 / N
      * per-person budget -> stated * 2
      * "for two" / unspecified -> stated (BookMyTable cards show cost for two)
    """

    min: float | None = Field(default=None, ge=0, le=1_000_000)
    max: float | None = Field(default=None, ge=0, le=1_000_000)
    currency: str = "INR"
    stated_max: float | None = Field(default=None, ge=0, le=1_000_000)
    stated_min: float | None = Field(default=None, ge=0, le=1_000_000)
    scope: BudgetScope = "unspecified"


class Preferences(BaseModel):
    model_config = ConfigDict(extra="ignore")

    city: str | None = None
    area: str | None = None
    cuisines: list[str] = Field(default_factory=list, max_length=8)
    budget: BudgetPreference | None = None
    party_size: int | None = Field(default=None, ge=1, le=50)
    occasion: str | None = None
    ambience: list[str] = Field(default_factory=list, max_length=8)
    food_preferences: list[str] = Field(default_factory=list, max_length=8)
    facilities: list[str] = Field(default_factory=list, max_length=8)
    menu_preferences: list[str] = Field(default_factory=list, max_length=8)
    preferred_date: str | None = None
    preferred_time: str | None = None
    dish_or_keyword: str | None = None

    def soft_terms(self) -> list[str]:
        terms: list[str] = []
        terms.extend(self.ambience)
        terms.extend(self.food_preferences)
        terms.extend(self.facilities)
        terms.extend(self.menu_preferences)
        if self.occasion:
            terms.append(self.occasion)
        if self.dish_or_keyword:
            terms.append(self.dish_or_keyword)
        return terms

    def has_soft_preferences(self) -> bool:
        return bool(self.soft_terms())

    def has_location(self) -> bool:
        return bool(self.city or self.area)

    def public_dict(self) -> dict[str, Any]:
        return {
            "city": self.city,
            "area": self.area,
            "cuisines": list(self.cuisines),
            "budget": self.budget.model_dump() if self.budget else None,
            "party_size": self.party_size,
            "occasion": self.occasion,
            "ambience": list(self.ambience),
            "food_preferences": list(self.food_preferences),
            "facilities": list(self.facilities),
            "menu_preferences": list(self.menu_preferences),
            "preferred_date": self.preferred_date,
            "preferred_time": self.preferred_time,
            "dish_or_keyword": self.dish_or_keyword,
        }


class MatchedPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restaurant_id: str
    matched_preferences: list[str] = Field(default_factory=list, max_length=8)


class SourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["knowledge_chunk", "ml_model", "database", "availability_service", "user_history"]
    chunk_id: str | None = None
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    source_type: str | None = None
    score: float | None = None


class RecommendationCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    restaurant_id: str
    discovery_id: str | None = None
    name: str
    slug: str | None = None
    image: str | None = None
    cuisines: list[str] = Field(default_factory=list)
    average_rating: float = 0.0
    total_reviews: int = 0
    cost_for_two: float | None = None
    city: str | None = None
    area: str | None = None
    address: str | None = None
    description: str | None = None
    has_tables: bool = False
    reservation_enabled: bool = False
    detail_url: str
    booking_url: str | None = None
    reason: str
    matched_preferences: list[str] = Field(default_factory=list)
    recommendation_score: float | None = None
    score_source: Literal["ncf_model", "structured_fallback"] = "structured_fallback"


class MenuItemCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str | None = None
    name: str
    image: str | None = None
    category: str | None = None
    description: str | None = None
    price: float | None = None
    discounted_price: float | None = None
    currency: str = "INR"
    food_type: str | None = None
    is_available: bool = True
    is_recommended: bool = False
    is_chef_special: bool = False
    tags: list[str] = Field(default_factory=list)
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    restaurant_slug: str | None = None
    match_reason: str | None = None


class TableItemCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table_id: str | None = None
    name: str
    display_name: str | None = None
    type: str | None = None
    capacity: int | None = None
    min_capacity: int | None = None
    max_capacity: int | None = None
    price: float | None = None
    price_source: str = "none"
    minimum_spend: float | None = None
    requires_deposit: bool = False
    currency: str = "INR"
    floor_label: str | None = None
    section_label: str | None = None
    features: list[str] = Field(default_factory=list)
    is_available: bool = True
    available_slots: list[str] = Field(default_factory=list)
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    restaurant_slug: str | None = None
    match_reason: str | None = None


ResponseType = Literal["restaurant", "menu", "table", "timings", "availability", "booking_summary", "text"]


class BookingMenuItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    menu_item_id: str | None = None
    name: str
    quantity: int = Field(default=1, ge=1, le=50)
    unit_price: float = Field(default=0.0, ge=0)
    subtotal: float = Field(default=0.0, ge=0)
    food_type: str | None = None
    is_available: bool = True


class BookingSummaryCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    restaurant_id: str
    restaurant_name: str
    restaurant_slug: str | None = None
    restaurant_image: str | None = None
    branch_id: str | None = None
    branch_name: str | None = None
    city: str | None = None
    area: str | None = None
    booking_date: str
    time_slot: str
    guest_count: int = Field(ge=1, le=50)
    table_id: str
    table_name: str
    table_display_name: str | None = None
    table_capacity: int = Field(ge=1)
    table_type: str | None = None
    floor_label: str | None = None
    section_label: str | None = None
    table_selection_mode: Literal["specific", "automatic"] = "automatic"
    capacity_mismatch_notice: str | None = None
    table_price: float = Field(default=0.0, ge=0)
    table_price_source: str = "none"
    menu_items: list[BookingMenuItem] = Field(default_factory=list)
    food_total: float = Field(default=0.0, ge=0)
    tax: float = Field(default=0.0, ge=0)
    grand_total: float = Field(default=0.0, ge=0)
    currency: str = "INR"
    availability_status: Literal["available", "unavailable", "unknown"] = "available"
    booking_status: str = "summary_ready"
    confirmation_status: Literal["pending_user_confirmation", "confirmed", "cancelled"] = "pending_user_confirmation"
    booking_url: str | None = None
    hold_duration_minutes: int = 10


class OperatingHourDay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    label: str
    open_minutes: int | None = None
    close_minutes: int | None = None
    open_time: str | None = None
    close_time: str | None = None
    is_closed: bool = False


class RestaurantTimingsCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    restaurant_id: str | None = None
    restaurant_name: str
    restaurant_slug: str | None = None
    timezone: str = "Asia/Kolkata"
    is_open_now: bool | None = None
    current_day: str | None = None
    today_summary: str | None = None
    days: list[OperatingHourDay] = Field(default_factory=list)


__all__ = [
    "Intent",
    "INTENTS",
    "DISCOVERY_INTENTS",
    "CLEARABLE_FIELDS",
    "BudgetScope",
    "BudgetPreference",
    "Preferences",
    "MatchedPreferences",
    "SourceRef",
    "RecommendationCard",
    "MenuItemCard",
    "TableItemCard",
    "ResponseType",
    "OperatingHourDay",
    "RestaurantTimingsCard",
]
