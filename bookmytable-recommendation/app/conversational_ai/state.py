"""Conversation state and dependency contracts for the primary LangGraph agent."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, TypedDict

from app.core.config import AISettings


class ChatState(TypedDict, total=False):
    # Inputs
    message: str
    conversation_id: str
    user_id: str
    correlation_id: str
    client_context: dict[str, Any]
    attachments: list[dict[str, Any]]
    rag_enabled: bool

    # Conversation memory (persisted)
    messages: list[dict[str, Any]]
    previous_preferences: dict[str, Any]
    previous_recommendations: list[dict[str, Any]]
    selected_restaurant: dict[str, Any] | None
    pending_clarification: dict[str, Any] | None
    booking_state: dict[str, Any] | None
    last_ranking: dict[str, Any]

    # Turn working state
    current_intent: str
    extraction: dict[str, Any]
    extracted_preferences: dict[str, Any]
    route: str
    candidate_restaurant_ids: list[str]
    retrieved_documents: list[dict[str, Any]]
    live_restaurant_data: list[dict[str, Any]]
    ranked_recommendations: list[dict[str, Any]]
    menu_items_result: list[dict[str, Any]]
    table_items_result: list[dict[str, Any]]
    timings_result: dict[str, Any] | None
    ml_result: dict[str, Any]
    availability_result: dict[str, Any]
    booking_summary_result: dict[str, Any] | None
    details_result: dict[str, Any]
    explanation_context: dict[str, Any]
    draft_response: dict[str, Any] | None
    response: dict[str, Any] | None

    # Diagnostics
    errors: list[dict[str, str]]
    tool_cache: dict[str, Any]
    tool_trace: list[dict[str, Any]]
    execution_metadata: dict[str, Any]
    turn_started_at: float
    turn_started_iso: str
    _rag_enabled: bool


@dataclass
class GraphDependencies:
    settings: AISettings
    repo: Any
    llm: Any
    vector_adapter: Any
    ml_adapter: Any
    availability_client: Any
    today_fn: Callable[[], date] = date.today
    now_fn: Callable[[], datetime] = field(default_factory=lambda: (lambda: datetime.now(timezone.utc)))


__all__ = ["ChatState", "GraphDependencies"]
