"""Pydantic contracts for structured LLM output, chat requests and API responses."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.text import (
    clean_message,
    clean_text,
    dedupe_ci,
    is_valid_date,
    normalize_time,
)
from app.recommendation.schemas import (
    BookingMenuItem,
    BookingSummaryCard,
    BudgetPreference,
    BudgetScope,
    CLEARABLE_FIELDS,
    DISCOVERY_INTENTS,
    INTENTS,
    Intent,
    MatchedPreferences,
    MenuItemCard,
    OperatingHourDay,
    Preferences,
    RecommendationCard,
    ResponseType,
    RestaurantTimingsCard,
    SourceRef,
    TableItemCard,
)


# --------------------------------------------------------------------------- #
# LLM structured output: extraction
# --------------------------------------------------------------------------- #
class LLMExtraction(BaseModel):
    """Structured interpretation produced by Gemini for one user message."""

    model_config = ConfigDict(extra="ignore")

    intent: Intent = "general_conversation"
    city: str | None = Field(default=None, max_length=80)
    area: str | None = Field(default=None, max_length=120)
    cuisines: list[str] = Field(default_factory=list, max_length=8)
    budget_max: float | None = Field(default=None, ge=0, le=1_000_000)
    budget_min: float | None = Field(default=None, ge=0, le=1_000_000)
    budget_scope: BudgetScope = "unspecified"
    party_size: int | None = Field(default=None, ge=1, le=50)
    occasion: str | None = Field(default=None, max_length=80)
    ambience: list[str] = Field(default_factory=list, max_length=8)
    food_preferences: list[str] = Field(default_factory=list, max_length=8)
    facilities: list[str] = Field(default_factory=list, max_length=8)
    menu_preferences: list[str] = Field(default_factory=list, max_length=8)
    preferred_date: str | None = None
    preferred_time: str | None = None
    restaurant_reference: str | None = Field(default=None, max_length=160)
    dish_or_keyword: str | None = Field(default=None, max_length=80)
    category: str | None = Field(default=None, max_length=80)
    price_min: float | None = Field(default=None, ge=0, le=1_000_000)
    price_max: float | None = Field(default=None, ge=0, le=1_000_000)
    sort_by: Literal["none", "price_asc", "price_desc", "recommended"] = "none"
    compare_items: list[str] = Field(default_factory=list, max_length=6)
    table_type: str | None = Field(default=None, max_length=40)
    table_features: list[str] = Field(default_factory=list, max_length=6)
    table_reference: str | None = Field(default=None, max_length=60)
    table_selection_mode: Literal["specific", "automatic", "unspecified"] = "unspecified"
    booking_action: Literal["none", "start", "update", "cancel", "add_menu", "remove_menu", "skip_menu"] = "none"
    menu_items_requested: list[dict[str, Any]] = Field(default_factory=list, max_length=10)
    query_scope: Literal["restaurant", "menu", "table", "auto"] = "auto"
    clear_preferences: list[str] = Field(default_factory=list, max_length=14)
    needs_clarification: bool = False
    clarification_question: str | None = Field(default=None, max_length=240)

    @field_validator("city", "area", "occasion", "restaurant_reference", "dish_or_keyword", "clarification_question", mode="before")
    @classmethod
    def _clean_optional(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = clean_text(value, max_length=240)
        return text or None

    @field_validator("city", "area", mode="before")
    @classmethod
    def _clean_location(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = clean_text(value, max_length=100)
        return text or None

    @field_validator("cuisines", "ambience", "food_preferences", "facilities", "menu_preferences", mode="before")
    @classmethod
    def _clean_lists(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = [part for part in value.replace(";", ",").split(",")]
        if not isinstance(value, (list, tuple)):
            return []
        return dedupe_ci([str(item) for item in value], limit=8, max_len=60)

    @field_validator("clear_preferences", mode="before")
    @classmethod
    def _clean_clear(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)):
            return []
        output: list[str] = []
        for item in value:
            key = clean_text(item, max_length=30).lower()
            if key in CLEARABLE_FIELDS and key not in output:
                output.append(key)
        return output[:14]

    @field_validator("preferred_date", mode="before")
    @classmethod
    def _clean_date(cls, value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        value = value.strip()
        return value if is_valid_date(value) else None

    @field_validator("preferred_time", mode="before")
    @classmethod
    def _clean_time(cls, value: Any) -> str | None:
        return normalize_time(value)

    @model_validator(mode="after")
    def _normalize_budget(self) -> "LLMExtraction":
        if self.budget_min is not None and self.budget_max is not None and self.budget_min > self.budget_max:
            self.budget_min, self.budget_max = self.budget_max, self.budget_min
        if self.party_size is not None:
            self.party_size = max(1, min(50, int(self.party_size)))
        return self


class LLMReason(BaseModel):
    model_config = ConfigDict(extra="ignore")
    restaurant_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("reason", mode="before")
    @classmethod
    def _clean_reason(cls, value: Any) -> str:
        return clean_text(value, max_length=280)


class LLMReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: str = Field(min_length=1, max_length=1600)
    follow_up_question: str | None = Field(default=None, max_length=220)
    follow_up_suggestions: list[str] = Field(default_factory=list, max_length=4)
    reasons: list[LLMReason] = Field(default_factory=list, max_length=10)

    @field_validator("message", mode="before")
    @classmethod
    def _clean_msg(cls, value: Any) -> str:
        text = clean_text(value, max_length=1500)
        return text or "Here is what I found on BookMyTable."

    @field_validator("follow_up_question", mode="before")
    @classmethod
    def _clean_followup(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = clean_text(value, max_length=200)
        return text or None

    @field_validator("follow_up_suggestions", mode="before")
    @classmethod
    def _clean_suggestions(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple)):
            return []
        return dedupe_ci([str(item) for item in value], limit=4, max_len=60)


class ClientContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    city: str | None = Field(default=None, max_length=80)
    area: str | None = Field(default=None, max_length=120)

    @field_validator("city", "area", mode="before")
    @classmethod
    def _clean_ctx(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = clean_text(value, max_length=100)
        return text or None


class ChatAttachment(BaseModel):
    """Structured entity attached to a chat message (e.g. via drag & drop)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["restaurant"]
    restaurant_id: str = Field(min_length=1, max_length=64)
    restaurant_name: str | None = Field(default=None, max_length=160)
    branch_id: str | None = Field(default=None, max_length=64)
    slug: str | None = Field(default=None, max_length=160)
    image: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=80)
    area: str | None = Field(default=None, max_length=120)


class ChatRequest(BaseModel):
    """Body for POST /ai/chat. Identity is never accepted in the body."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,64}$")
    message: str = Field(min_length=1, max_length=2000)
    client_context: ClientContext | None = None
    attachments: list[ChatAttachment] = Field(default_factory=list, max_length=3)

    @field_validator("message", mode="before")
    @classmethod
    def _clean_message(cls, value: Any) -> str:
        text = clean_message(value, max_length=2000)
        if not text:
            raise ValueError("message must not be blank")
        return text


# --------------------------------------------------------------------------- #
# Conversation management / message actions
# --------------------------------------------------------------------------- #
MESSAGE_ID_PATTERN = r"^[A-Za-z0-9_-]{4,64}$"


def _clean_required_text(value: Any, *, max_length: int, label: str) -> str:
    text = clean_text(value, max_length=max_length)
    if not text:
        raise ValueError(f"{label} must not be blank")
    return text


class RenameConversationRequest(BaseModel):
    """Body for PATCH /ai/conversations/{id}. Title only; identity is a header."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, value: Any) -> str:
        return _clean_required_text(value, max_length=80, label="title")


class EditMessageRequest(BaseModel):
    """Body for POST /ai/conversations/{id}/messages/{message_id}/edit."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000)

    @field_validator("message", mode="before")
    @classmethod
    def _clean_message(cls, value: Any) -> str:
        text = clean_message(value, max_length=2000)
        if not text:
            raise ValueError("message must not be blank")
        return text


class RegenerateMessageRequest(BaseModel):
    """Body for POST /ai/conversations/{id}/messages/{message_id}/regenerate.

    The action needs no client input: the user prompt and prior history already
    live on the server. Strict ``extra="forbid"`` still blocks identity spoofing.
    """

    model_config = ConfigDict(extra="forbid")


class MessageFeedbackRequest(BaseModel):
    """Body for PUT /ai/conversations/{id}/messages/{message_id}/feedback."""

    model_config = ConfigDict(extra="forbid")

    rating: Literal["up", "down"]
    reason: str | None = Field(default=None, max_length=300)

    @field_validator("reason", mode="before")
    @classmethod
    def _clean_reason(cls, value: Any) -> str | None:
        if value is None:
            return None
        return clean_text(value, max_length=300) or None

    @model_validator(mode="after")
    def _normalize_reason(self) -> "MessageFeedbackRequest":
        # A reason is only meaningful for negative feedback.
        if self.rating == "up":
            self.reason = None
        return self


class MessageFeedback(BaseModel):
    """Persisted feedback attached to an assistant message."""

    model_config = ConfigDict(extra="forbid")

    rating: Literal["up", "down"]
    reason: str | None = Field(default=None, max_length=300)
    at: str | None = None


class MessageFeedbackResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str
    message_id: str
    rating: Literal["up", "down"]
    reason: str | None = None
    updated_at: str | None = None


class ExecutionMetadata(BaseModel):
    model_config = ConfigDict(extra="allow")

    rag_used: bool = False
    rag_attempted: bool = False
    rag_empty: bool = False
    ml_used: bool = False
    ranking_mode: str = "structured_fallback"
    fallback_reason: str | None = None
    model: str | None = None
    correlation_id: str | None = None
    latency_ms: dict[str, float] = Field(default_factory=dict)
    token_usage: dict[str, int] = Field(default_factory=dict)
    degraded: bool = False
    errors: list[dict[str, str]] = Field(default_factory=list)
    personalization: dict[str, Any] = Field(default_factory=dict)
    availability: dict[str, Any] = Field(default_factory=dict)


class ChatResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str
    response_type: ResponseType = "text"
    message: str
    intent: Intent
    preferences: dict[str, Any]
    recommendations: list[RecommendationCard] = Field(default_factory=list)
    menu_items: list[MenuItemCard] = Field(default_factory=list)
    tables: list[TableItemCard] = Field(default_factory=list)
    timings: RestaurantTimingsCard | None = None
    availability: dict[str, Any] | None = None
    booking_summary: BookingSummaryCard | None = None
    follow_up_question: str | None = None
    follow_up_suggestions: list[str] = Field(default_factory=list)
    sources: list[SourceRef] = Field(default_factory=list)
    metadata: ExecutionMetadata
    # Server-assigned ids for the persisted user + assistant messages of this
    # turn (optional so older callers/tests that omit them still validate).
    user_message_id: str | None = None
    assistant_message_id: str | None = None


class ConversationMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Server-assigned message id (always present on stored/returned messages;
    # defaults to "" so legacy payloads without ids remain constructible).
    id: str = Field(default="", max_length=64)
    role: Literal["user", "assistant"]
    content: str
    at: str
    intent: str | None = None
    response_type: ResponseType | None = None
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    menu_items: list[dict[str, Any]] = Field(default_factory=list)
    tables: list[dict[str, Any]] = Field(default_factory=list)
    timings: dict[str, Any] | None = None
    availability: dict[str, Any] | None = None
    booking_summary: dict[str, Any] | None = None
    follow_up_question: str | None = None
    follow_up_suggestions: list[str] = Field(default_factory=list)
    preferences: dict[str, Any] | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] | None = None
    feedback: MessageFeedback | None = None


class ConversationDetail(BaseModel):
    model_config = ConfigDict(extra="allow")
    conversation_id: str
    title: str
    created_at: str
    updated_at: str
    expires_at: str
    preferences: dict[str, Any] = Field(default_factory=dict)
    messages: list[ConversationMessage] = Field(default_factory=list)


class ConversationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str
    title: str
    preview: str = ""
    message_count: int = 0
    created_at: str
    updated_at: str
    expires_at: str


class ConversationList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversations: list[ConversationSummary] = Field(default_factory=list)
    total: int = 0
    query: str | None = None


class DeleteConversationResult(BaseModel):
    conversation_id: str
    deleted: bool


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
    "LLMExtraction",
    "LLMReason",
    "LLMReply",
    "ClientContext",
    "ChatRequest",
    "MESSAGE_ID_PATTERN",
    "RenameConversationRequest",
    "EditMessageRequest",
    "RegenerateMessageRequest",
    "MessageFeedbackRequest",
    "MessageFeedback",
    "MessageFeedbackResult",
    "ExecutionMetadata",
    "ChatResponse",
    "ConversationMessage",
    "ConversationDetail",
    "ConversationSummary",
    "ConversationList",
    "DeleteConversationResult",
]
