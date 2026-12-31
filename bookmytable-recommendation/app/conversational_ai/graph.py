"""LangGraph workflow for BookMyTable's AI restaurant discovery assistant.

Explicit nodes: receive_message -> load_context -> classify_intent ->
conditional route -> {clarify | discover | personalized | details |
availability | explain | booking | general} -> generate_response -> finalize.

Gemini performs language understanding and grounded wording only. Candidate
retrieval, hard filters, ranking, score assignment, availability and data
access stay deterministic and server-controlled.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, NoReturn, TypedDict
try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, START, StateGraph

from app.conversational_ai.booking import (
    build_missing_field_prompt,
    calculate_booking_totals,
    empty_booking_state,
    format_table_label,
    is_booking_active,
    is_booking_cancel_message,
    is_skip_menu_message,
    next_missing_field,
    parse_booking_date,
    parse_booking_time,
    parse_guest_count,
    parse_menu_add_requests,
    parse_table_preference,
    select_table_for_booking,
)
from app.conversational_ai.llm.gemini_client import merge_usage
from app.conversational_ai.nodes import (
    _append_error,
    _clarify_update,
    _decode_result,
    _dedupe_errors,
    _errors,
    _merge_tokens,
    _meta,
    _public_prefs,
    _timed,
    _timed_async,
    _tool_updates,
    choose_route,
    parse_menu_request,
    parse_party_sizes,
    parse_table_price_request,
    parse_timings_request,
)
from app.conversational_ai.schemas import (
    BookingMenuItem,
    BookingSummaryCard,
    ChatResponse,
    DISCOVERY_INTENTS,
    ExecutionMetadata,
    LLMExtraction,
    MenuItemCard,
    OperatingHourDay,
    Preferences,
    RecommendationCard,
    RestaurantTimingsCard,
    SourceRef,
    TableItemCard,
)
from app.conversational_ai.state import ChatState, GraphDependencies
from app.conversational_ai.tools import (
    AvailabilityInput,
    ChatbotTools,
    CompareMenuItemsInput,
    CompareTablesInput,
    ExplanationInput,
    FilterTablesInput,
    GetMenuDetailsInput,
    PersonalizedRecommendationsInput,
    RestaurantRefInput,
    RetrievalInput,
    SearchMenuItemsInput,
    SearchRestaurantsInput,
    SearchTablesInput,
    UserPreferencesInput,
)
from app.core.config import AISettings
from app.core.exceptions import (
    AvailabilityUnavailableError,
    GeminiUnavailableError,
    InvalidRequestError,
    RetrievalUnavailableError,
)
from app.core.text import (
    clean_message,
    clean_text,
    dedupe_ci,
    is_valid_date,
    minutes_from_hhmm,
    normalize_key,
    utcnow_iso,
)
from app.recommendation.preferences import (
    build_knowledge_query,
    current_preferences,
    merge_preferences,
    required_clarification,
)
from app.recommendation.ranking import (
    fallback_reason,
    fallback_scores_for,
    matched_preferences_for,
    rank_structured,
    rank_with_ml,
)

logger = logging.getLogger(__name__)

GENERIC_REFERENCES = {
    "this", "this one", "that", "that one", "it", "this place", "that place",
    "same", "same one", "the place", "the restaurant", "the cheapest one",
    "cheapest one", "most expensive one", "iska", "iske", "iski", "uska",
    "uske", "uski", "woh restaurant", "wo restaurant", "is restaurant",
    "yeh restaurant", "ye restaurant", "sasta wala", "mehnga wala",
}
ORDINAL_PATTERN = re.compile(r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|last)\b")
ORDINAL_INDEX = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "fifth": 4, "5th": 4}


# --------------------------------------------------------------------------- #
# Graph builder
# --------------------------------------------------------------------------- #
def build_graph(deps: GraphDependencies, checkpointer: Any = None):
    settings = deps.settings

    def make_tools(state: ChatState) -> ChatbotTools:
        return ChatbotTools(
            repo=deps.repo,
            vector_adapter=deps.vector_adapter,
            ml_adapter=deps.ml_adapter,
            availability_client=deps.availability_client,
            settings=settings,
            user_id=str(state.get("user_id") or ""),
            cache=dict(state.get("tool_cache") or {}),
        )

    def _started(state: ChatState) -> float:
        value = state.get("turn_started_at")
        return float(value) if isinstance(value, (int, float)) else time.time()

    # ------------------------------------------------------------------ #
    # Node 1: receive_message
    # ------------------------------------------------------------------ #
    def receive_message(state: ChatState) -> dict[str, Any]:
        message = clean_message(state.get("message"), max_length=settings.max_message_chars)
        if not message:
            raise InvalidRequestError("message must not be blank", user_message="Please type a message so I can help.")
        now = deps.now_fn()
        return {
            "message": message,
            "messages": list(state.get("messages") or []),
            "previous_preferences": dict(state.get("previous_preferences") or {}),
            "previous_recommendations": list(state.get("previous_recommendations") or []),
            "selected_restaurant": state.get("selected_restaurant"),
            "last_ranking": dict(state.get("last_ranking") or {}),
            "current_intent": "",
            "extraction": {},
            "extracted_preferences": {},
            "route": "",
            "candidate_restaurant_ids": [],
            "retrieved_documents": [],
            "live_restaurant_data": [],
            "ranked_recommendations": [],
            "menu_items_result": [],
            "table_items_result": [],
            "timings_result": None,
            "ml_result": {},
            "availability_result": {},
            "details_result": {},
            "booking_state": dict(state.get("booking_state") or {}) or None,
            "booking_summary_result": None,
            "explanation_context": {},
            "draft_response": None,
            "response": None,
            "pending_clarification": state.get("pending_clarification"),
            "errors": [],
            "tool_cache": {},
            "tool_trace": [],
            "turn_started_at": time.time(),
            "turn_started_iso": now.isoformat(),
            "_rag_enabled": bool(state.get("rag_enabled", settings.rag_enabled)),
            "execution_metadata": {
                "correlation_id": state.get("correlation_id"),
                "model": settings.gemini_model,
                "latency_ms": {},
                "token_usage": {},
                "rag_used": False,
                "rag_attempted": False,
                "rag_empty": False,
                "ml_used": False,
                "ranking_mode": "structured",
                "fallback_reason": None,
                "degraded": False,
                "errors": [],
                "personalization": {},
                "availability": {},
            },
        }

    # ------------------------------------------------------------------ #
    # Node 2: load_context
    # ------------------------------------------------------------------ #
    def load_context(state: ChatState) -> dict[str, Any]:
        previous_prefs = Preferences()
        raw_prefs = state.get("previous_preferences")
        if isinstance(raw_prefs, dict) and raw_prefs:
            try:
                previous_prefs = Preferences.model_validate(raw_prefs)
            except Exception:
                previous_prefs = Preferences()
        previous_recs: list[dict[str, Any]] = []
        for item in list(state.get("previous_recommendations") or [])[:8]:
            if isinstance(item, dict) and item.get("restaurant_id") and item.get("name"):
                previous_recs.append(item)
        messages = [m for m in list(state.get("messages") or []) if isinstance(m, dict) and m.get("role") in {"user", "assistant"} and m.get("content")]
        result: dict[str, Any] = {
            "previous_preferences": previous_prefs.public_dict(),
            "previous_recommendations": previous_recs,
            "messages": messages[-settings.history_max_messages :],
        }
        # Resolve any structured restaurant attachment authoritatively from DB
        attachments = list(state.get("attachments") or [])
        restaurant_att = next(
            (a for a in attachments if isinstance(a, dict) and a.get("type") == "restaurant" and (a.get("restaurant_id") or a.get("slug"))),
            None,
        )
        if restaurant_att:
            resolved_card = None
            for ref_key in (restaurant_att.get("restaurant_id"), restaurant_att.get("branch_id"), restaurant_att.get("slug"), restaurant_att.get("restaurant_name")):
                if not ref_key:
                    continue
                try:
                    found = deps.repo.get_restaurant_details(str(ref_key))
                except Exception:
                    found = None
                if isinstance(found, dict) and isinstance(found.get("restaurant"), dict):
                    resolved_card = deps.repo.card_public(found["restaurant"])
                    break
            if resolved_card:
                result["selected_restaurant"] = resolved_card
        return result

    # ------------------------------------------------------------------ #
    # Node 3: classify_intent (Gemini structured extraction + deterministic merge)
    # ------------------------------------------------------------------ #
    def _extract_inputs(state: ChatState) -> tuple[str, dict[str, Any], str]:
        previous_prefs = _public_prefs_from_dict(state.get("previous_preferences"))
        previous_recs = list(state.get("previous_recommendations") or [])
        recent = []
        for item in list(state.get("messages") or [])[-settings.context_messages_sent :] if settings.context_messages_sent else []:
            recent.append(
                {
                    "role": item.get("role"),
                    "content": clean_text(item.get("content"), max_length=280),
                    "intent": item.get("intent"),
                }
            )
        try:
            known_cities = deps.repo.known_cities()
        except Exception:
            known_cities = []
        last_intent = None
        for earlier in reversed(list(state.get("messages") or [])):
            if isinstance(earlier, dict) and earlier.get("role") == "assistant" and earlier.get("intent"):
                last_intent = earlier.get("intent")
                break
        selected = state.get("selected_restaurant") if isinstance(state.get("selected_restaurant"), dict) else None
        current_restaurant = (
            {
                "restaurant_id": selected.get("restaurant_id"),
                "name": selected.get("name"),
                "slug": selected.get("slug"),
                "city": selected.get("city"),
                "area": selected.get("area"),
            }
            if selected and selected.get("restaurant_id")
            else None
        )
        context = {
            "known_cities": known_cities,
            "current_restaurant": current_restaurant,
            "previous_preferences": previous_prefs.public_dict(),
            "previous_recommendations": [
                {
                    "restaurant_id": rec.get("restaurant_id"),
                    "name": rec.get("name"),
                    "slug": rec.get("slug"),
                    "city": rec.get("city"),
                    "area": rec.get("area"),
                    "cuisines": rec.get("cuisines") or [],
                }
                for rec in previous_recs[:5]
            ],
            "recent_messages": recent,
            "client_context": state.get("client_context") or {},
            "last_intent": last_intent,
        }
        today_iso = deps.today_fn().isoformat()
        return state.get("message") or "", context, today_iso

    def _raise_classified_extraction_error(state: ChatState, exc: Exception) -> NoReturn:
        if isinstance(exc, GeminiUnavailableError):
            logger.warning(
                "ai_turn_failed stage=classify correlation_id=%s reason=%s",
                state.get("correlation_id"),
                getattr(exc, "reason", "unavailable"),
            )
            raise exc
        logger.error("ai_turn_failed stage=classify correlation_id=%s error_type=%s", state.get("correlation_id"), type(exc).__name__)
        raise GeminiUnavailableError("LLM extraction failed", reason="service_unavailable") from exc

    def _apply_extraction(state: ChatState, result: Any) -> dict[str, Any]:
        previous_prefs = _public_prefs_from_dict(state.get("previous_preferences"))
        previous_recs = list(state.get("previous_recommendations") or [])
        extraction = result.extraction if hasattr(result, "extraction") else LLMExtraction.model_validate(result)
        prefs = merge_preferences(previous_prefs, extraction, client_context=state.get("client_context") or {})
        intent = extraction.intent
        selected = state.get("selected_restaurant") if isinstance(state.get("selected_restaurant"), dict) else None
        route = choose_route(
            intent,
            prefs,
            extraction,
            previous_recs,
            selected_restaurant=selected,
            message=state.get("message") or "",
            pending_clarification=state.get("pending_clarification"),
            booking_state=state.get("booking_state"),
        )
        meta = _meta(state)
        _merge_tokens(meta, getattr(result, "usage", None))
        return {
            "current_intent": intent,
            "extraction": extraction.model_dump(mode="json"),
            "extracted_preferences": prefs.public_dict(),
            "route": route,
            "execution_metadata": meta,
        }

    def classify_intent(state: ChatState) -> dict[str, Any]:
        message, context, today_iso = _extract_inputs(state)
        try:
            result = deps.llm.extract(message, context=context, today=today_iso)
        except Exception as exc:
            _raise_classified_extraction_error(state, exc)
        return _apply_extraction(state, result)

    async def classify_intent_async(state: ChatState) -> dict[str, Any]:
        message, context, today_iso = _extract_inputs(state)
        try:
            aextract = getattr(deps.llm, "aextract", None)
            if callable(aextract):
                result = await aextract(message, context=context, today=today_iso)
            else:
                result = await asyncio.to_thread(deps.llm.extract, message, context=context, today=today_iso)
        except Exception as exc:
            _raise_classified_extraction_error(state, exc)
        return _apply_extraction(state, result)

    def _public_prefs_from_dict(raw: Any) -> Preferences:
        if isinstance(raw, dict) and raw:
            try:
                return Preferences.model_validate(raw)
            except Exception:
                return Preferences()
        return Preferences()

    # ------------------------------------------------------------------ #
    # RAG + database search helper (independent operations run in parallel)
    # ------------------------------------------------------------------ #
    def _search_and_rag(state: ChatState, tools: ChatbotTools, prefs: Preferences, errors: list[dict[str, str]]):
        rag_enabled = bool(state.get("_rag_enabled", settings.rag_enabled))
        need_rag = rag_enabled and prefs.has_soft_preferences()
        canonical_city = deps.repo.canonical_city(prefs.city) if prefs.city else None
        if canonical_city and canonical_city != prefs.city:
            prefs = prefs.model_copy(update={"city": canonical_city})
        search_input = SearchRestaurantsInput(
            city=prefs.city,
            area=prefs.area,
            cuisines=prefs.cuisines,
            budget_max=prefs.budget.max if prefs.budget else None,
            budget_min=prefs.budget.min if prefs.budget else None,
            keyword=prefs.dish_or_keyword,
            limit=settings.catalog_limit,
        )
        candidates: list[dict[str, Any]] = []
        docs: list[dict[str, Any]] = []

        def _run_search():
            try:
                return _decode_result(tools.search_restaurants(search_input)) or []
            except Exception as exc:
                logger.warning("tool_failed tool=search_restaurants error_type=%s", type(exc).__name__)
                _append_error(errors, "catalog_unavailable", "search")
                return []

        def _run_rag():
            query = build_knowledge_query(state.get("message") or "", prefs)
            if not query:
                return [], 0.0
            rag_started = time.perf_counter()
            try:
                found = _decode_result(
                    tools.retrieve_restaurant_knowledge(
                        RetrievalInput(
                            query=query,
                            limit=settings.rag_limit,
                            city=canonical_city,
                            min_score=settings.rag_min_score,
                        )
                    )
                ) or []
                return found, round((time.perf_counter() - rag_started) * 1000, 2)
            except RetrievalUnavailableError:
                _append_error(errors, "rag_unavailable", "retrieve")
                return [], round((time.perf_counter() - rag_started) * 1000, 2)
            except ValueError:
                _append_error(errors, "rag_query_invalid", "retrieve")
                return [], round((time.perf_counter() - rag_started) * 1000, 2)
            except Exception as exc:
                logger.warning("tool_failed tool=retrieve_restaurant_knowledge error_type=%s", type(exc).__name__)
                _append_error(errors, "rag_unavailable", "retrieve")
                return [], round((time.perf_counter() - rag_started) * 1000, 2)

        rag_latency_ms = 0.0
        if need_rag:
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="ai-search") as pool:
                future_search = pool.submit(_run_search)
                future_rag = pool.submit(_run_rag)
                candidates = future_search.result() or []
                docs, rag_latency_ms = future_rag.result()
        else:
            candidates = _run_search()
        meta = _meta(state)
        meta["rag_observability"] = {
            "retrieval_latency_ms": rag_latency_ms,
            "retrieved_chunk_ids": [str(d.get("chunk_id")) for d in docs if d.get("chunk_id")][:10],
            "retrieval_scores": [float(d.get("score")) for d in docs if isinstance(d.get("score"), (int, float))][:10],
            "active_filters": {
                "city": canonical_city,
                "area": prefs.area,
                "cuisines": list(prefs.cuisines),
                "budget_min": prefs.budget.min if prefs.budget else None,
                "budget_max": prefs.budget.max if prefs.budget else None,
                "keyword": prefs.dish_or_keyword,
            },
            "selected_tools": [t.get("tool") for t in tools.trace if isinstance(t, dict) and t.get("tool")],
            "fallback_reason": (
                "rag_disabled" if not rag_enabled else ("structured_only_no_soft_preferences" if not need_rag else ("rag_no_matches" if not docs else None))
            ),
        }
        state["execution_metadata"] = meta  # type: ignore[index]
        return prefs, candidates, docs, need_rag

    # ------------------------------------------------------------------ #
    # Route: clarify
    # ------------------------------------------------------------------ #
    def clarify(state: ChatState) -> dict[str, Any]:
        intent = state.get("current_intent") or "restaurant_discovery"
        extraction = LLMExtraction.model_validate(state.get("extraction") or {})
        prefs = _public_prefs(state)
        question = required_clarification(intent, prefs, extraction) or extraction.clarification_question
        question = clean_text(question, max_length=200) or "Which city or area should I search in?"
        return _clarify_update(
            intent,
            question,
            ["Italian restaurants in Kota", "Family dinner in Jaipur", "Recommend based on my taste"],
        )

    # ------------------------------------------------------------------ #
    # Route: discover (structured search + conditional RAG + deterministic ranking)
    # ------------------------------------------------------------------ #
    def discover(state: ChatState) -> dict[str, Any]:
        prefs = _public_prefs(state)
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        prefs, candidates, docs, need_rag = _search_and_rag(state, tools, prefs, errors)
        ranked = (
            rank_structured(
                candidates,
                prefs,
                retrieved_documents=docs,
                history=None,
                max_results=settings.max_recommendations,
            )
            if candidates
            else []
        )
        meta.update(
            {
                "rag_attempted": need_rag,
                "rag_used": bool(docs),
                "rag_empty": bool(need_rag and not docs),
                "ml_used": False,
                "ranking_mode": "structured",
                "fallback_reason": None,
            }
        )
        return {
            "extracted_preferences": prefs.public_dict(),
            "candidate_restaurant_ids": [c["restaurant_id"] for c in candidates],
            "retrieved_documents": docs,
            "live_restaurant_data": [deps.repo.card_public(c) for c in candidates[: settings.max_recommendations]],
            "ranked_recommendations": ranked,
            "ml_result": {"scores": {}, "mode": "structured", "ml_used": False, "fallback_reason": None},
            "errors": errors,
            "execution_metadata": meta,
            **_tool_updates(state.get("tool_trace"), tools),
        }

    # ------------------------------------------------------------------ #
    # Route: personalized (live user context + existing NCF adapter + fallback)
    # ------------------------------------------------------------------ #
    def personalized(state: ChatState) -> dict[str, Any]:
        prefs = _public_prefs(state)
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)

        try:
            user_ctx = _decode_result(tools.get_user_preferences(UserPreferencesInput())) or {}
        except Exception as exc:
            logger.warning("tool_failed tool=get_user_preferences error_type=%s", type(exc).__name__)
            _append_error(errors, "user_preferences_unavailable", "personalization")
            user_ctx = {}

        if not prefs.has_location():
            hint = user_ctx.get("derived_city") if isinstance(user_ctx, dict) else None
            prefs = merge_preferences(
                prefs,
                LLMExtraction(),
                client_context=state.get("client_context") or {},
                user_city_hint=hint,
            )
            if not prefs.has_location():
                update = _clarify_update(
                    "personalized_recommendation",
                    "Which city or area should I look in for your recommendations?",
                    ["Recommendations in Jaipur", "Recommendations in Mumbai", "Find restaurants near me"],
                )
                update.update(
                    {
                        "extracted_preferences": prefs.public_dict(),
                        "errors": errors,
                        "execution_metadata": meta,
                        "ranked_recommendations": [],
                        "ml_result": {"scores": {}, "mode": "structured_fallback", "ml_used": False, "fallback_reason": "location_missing"},
                        **_tool_updates(state.get("tool_trace"), tools),
                    }
                )
                return update

        prefs, candidates, docs, need_rag = _search_and_rag(state, tools, prefs, errors)
        history = {
            "has_history": bool(user_ctx.get("has_history")) if isinstance(user_ctx, dict) else False,
            "top_cuisines": list(user_ctx.get("top_cuisines") or []) if isinstance(user_ctx, dict) else [],
            "favorite_restaurant_ids": list(user_ctx.get("favorite_restaurant_ids") or []) if isinstance(user_ctx, dict) else [],
            "booked_restaurant_ids": list(user_ctx.get("booked_restaurant_ids") or []) if isinstance(user_ctx, dict) else [],
            "recent_restaurant_ids": list(user_ctx.get("recent_restaurant_ids") or []) if isinstance(user_ctx, dict) else [],
        }
        history_arg = history if history["has_history"] else None

        if candidates:
            fallback_scores = fallback_scores_for(candidates, prefs, retrieved_documents=docs, history=history_arg)
            try:
                ml_result = _decode_result(
                    tools.get_personalized_recommendations(
                        PersonalizedRecommendationsInput(
                            candidate_restaurant_ids=[c["restaurant_id"] for c in candidates],
                            has_history=history["has_history"],
                            fallback_scores=fallback_scores,
                        )
                    )
                ) or {}
            except Exception as exc:
                logger.warning("tool_failed tool=get_personalized_recommendations error_type=%s", type(exc).__name__)
                _append_error(errors, "ml_unavailable", "personalization")
                ml_result = {
                    "scores": {},
                    "mode": "history_informed_fallback" if history["has_history"] else "structured_fallback",
                    "ml_used": False,
                    "fallback_reason": "model_unavailable",
                }
        else:
            ml_result = {
                "scores": {},
                "mode": "history_informed_fallback" if history["has_history"] else "structured_fallback",
                "ml_used": False,
                "fallback_reason": "no_candidates",
            }

        ranked = (
            rank_with_ml(
                candidates,
                prefs,
                ml_result,
                retrieved_documents=docs,
                history=history_arg,
                max_results=settings.max_recommendations,
            )
            if candidates
            else []
        )
        ml_used = bool(ml_result.get("ml_used"))
        meta.update(
            {
                "rag_attempted": need_rag,
                "rag_used": bool(docs),
                "rag_empty": bool(need_rag and not docs),
                "ml_used": ml_used,
                "ranking_mode": ml_result.get("mode") or "structured_fallback",
                "fallback_reason": ml_result.get("fallback_reason"),
                "personalization": {
                    "mode": ml_result.get("mode") or "structured_fallback",
                    "ml_used": ml_used,
                    "history_used": bool(history["has_history"]),
                    "fallback_reason": ml_result.get("fallback_reason"),
                },
            }
        )
        return {
            "extracted_preferences": prefs.public_dict(),
            "candidate_restaurant_ids": [c["restaurant_id"] for c in candidates],
            "retrieved_documents": docs,
            "live_restaurant_data": [deps.repo.card_public(c) for c in candidates[: settings.max_recommendations]],
            "ranked_recommendations": ranked,
            "ml_result": {
                "scores": dict(ml_result.get("scores") or {}),
                "mode": ml_result.get("mode") or "structured_fallback",
                "ml_used": ml_used,
                "fallback_reason": ml_result.get("fallback_reason"),
            },
            "errors": errors,
            "execution_metadata": meta,
            **_tool_updates(state.get("tool_trace"), tools),
        }

    # ------------------------------------------------------------------ #
    # Target resolution shared by details / availability / explain / booking
    # ------------------------------------------------------------------ #
    def resolve_target(state: ChatState, tools: ChatbotTools, *, prefer_first_previous: bool):
        message = state.get("message") or ""
        msg_key = normalize_key(message)
        extraction = state.get("extraction") or {}
        ref = clean_text(extraction.get("restaurant_reference"), max_length=160) or None
        previous = [r for r in (state.get("previous_recommendations") or []) if isinstance(r, dict) and r.get("restaurant_id")]
        selected = state.get("selected_restaurant") if isinstance(state.get("selected_restaurant"), dict) else None

        def _from_previous(rec: dict[str, Any]):
            for key in (rec.get("restaurant_id"), rec.get("name")):
                if key:
                    try:
                        details = _decode_result(tools.get_restaurant_details(RestaurantRefInput(reference=str(key))))
                    except Exception:
                        details = None
                    if details:
                        return details
            return None

        # 0. Structured restaurant attachment attached to THIS turn takes highest priority
        # unless the user explicitly names a different previous recommendation.
        attachments = list(state.get("attachments") or [])
        attached_rest = next(
            (a for a in attachments if isinstance(a, dict) and a.get("type") == "restaurant" and (a.get("restaurant_id") or a.get("slug"))),
            None,
        )
        if attached_rest and selected and selected.get("restaurant_id"):
            # Only bypass attachment if the user explicitly typed a different restaurant's name
            attached_name_key = normalize_key(str(selected.get("name") or attached_rest.get("restaurant_name") or ""))
            ref_key_check = normalize_key(ref or "")
            if not ref or ref_key_check in GENERIC_REFERENCES or (attached_name_key and attached_name_key == ref_key_check):
                found = _from_previous(selected)
                if found:
                    return found

        # 1. Previous recommendation explicitly named in the message
        for rec in previous:
            name = str(rec.get("name") or "").strip()
            if name and normalize_key(name) in msg_key:
                found = _from_previous(rec)
                if found:
                    return found

        # 2. Ordinal reference ("the second one", "last")
        match = ORDINAL_PATTERN.search(msg_key)
        if match and previous:
            token = match.group(1)
            index = len(previous) - 1 if token == "last" else ORDINAL_INDEX.get(token)
            if index is not None and 0 <= index < len(previous):
                found = _from_previous(previous[index])
                if found:
                    return found

        # 3. Explicit non-generic reference from Gemini extraction
        ref_key = normalize_key(ref or "")
        if ref and ref_key not in GENERIC_REFERENCES:
            try:
                details = _decode_result(tools.get_restaurant_details(RestaurantRefInput(reference=ref)))
            except Exception:
                details = None
            if details:
                return details
            # If explicit ref not found in live DB, still check previous rec names for equality
            for rec in previous:
                if rec.get("name") and normalize_key(str(rec["name"])) == ref_key:
                    found = _from_previous(rec)
                    if found:
                        return found
            return None

        # 4. Generic reference ("this", "that", "it")
        if ref_key in GENERIC_REFERENCES or (not ref and prefer_first_previous):
            if selected and selected.get("restaurant_id"):
                found = _from_previous(selected)
                if found:
                    return found
            if previous:
                found = _from_previous(previous[0])
                if found:
                    return found
            return None

        # 5. No reference at all
        if selected and selected.get("restaurant_id"):
            found = _from_previous(selected)
            if found:
                return found
        if len(previous) == 1:
            return _from_previous(previous[0])
        return None

    def _single_card_ranking(card: dict[str, Any], prefs: Preferences, *, matched: list[str] | None = None, reason: str | None = None, score: float | None = None, source: str = "structured_fallback") -> list[dict[str, Any]]:
        matched_list = matched if matched is not None else matched_preferences_for(card, prefs)
        return [
            {
                **dict(card),
                "_matched_preferences": matched_list,
                "_fallback_reason": reason or fallback_reason(card, prefs, matched_list),
                "_recommendation_score": score if source == "ncf_model" else None,
                "_score_source": source if source == "ncf_model" else "structured_fallback",
            }
        ]

    # ------------------------------------------------------------------ #
    # Route: details
    # ------------------------------------------------------------------ #
    def restaurant_details(state: ChatState) -> dict[str, Any]:
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        prefs = _public_prefs(state)
        details = resolve_target(state, tools, prefer_first_previous=False)
        if not details or not details.get("restaurant"):
            update = _clarify_update(
                "restaurant_details",
                "Which restaurant would you like details for? Tell me its name, or ask after I suggest a few options.",
                ["Show details of the first one", "Find restaurants in Kota"],
            )
            update.update({"errors": errors, "execution_metadata": meta, **_tool_updates(state.get("tool_trace"), tools)})
            return update
        card = details["restaurant"]
        extraction = LLMExtraction.model_validate(state.get("extraction") or {})
        # Menu details are read through the dedicated controlled tool. The
        # reference used by resolve_target is reused so the per-turn cache
        # answers without a second database round-trip.
        menu_reference = tools.last_details_reference or str(card.get("restaurant_id") or card.get("name") or "")
        menu_details: dict[str, Any] | None = None
        menu_items_out: list[dict[str, Any]] = []
        menu_comparison: dict[str, Any] | None = None
        if menu_reference:
            try:
                if extraction.compare_items and len(extraction.compare_items) >= 2:
                    menu_comparison = _decode_result(
                        tools.compare_menu_items(
                            CompareMenuItemsInput(
                                restaurant_reference=menu_reference,
                                item_names=extraction.compare_items,
                            )
                        )
                    )
                    menu_items_out = list((menu_comparison or {}).get("items") or [])
                elif (
                    extraction.query_scope == "menu"
                    or extraction.category
                    or extraction.price_min is not None
                    or extraction.price_max is not None
                    or extraction.sort_by in {"price_asc", "price_desc"}
                    or state.get("current_intent") == "menu_search"
                ):
                    sort_by = extraction.sort_by if extraction.sort_by in {"price_asc", "price_desc", "recommended"} else "recommended"
                    menu_details = _decode_result(
                        tools.search_menu_items(
                            SearchMenuItemsInput(
                                restaurant_reference=menu_reference,
                                query=extraction.dish_or_keyword,
                                category=extraction.category,
                                food_types=extraction.food_preferences,
                                price_min=extraction.price_min,
                                price_max=extraction.price_max,
                                available_only=True,
                                sort_by=sort_by,
                                limit=20,
                            )
                        )
                    )
                    menu_items_out = list((menu_details or {}).get("items") or [])
                else:
                    menu_details = _decode_result(
                        tools.get_menu_details(GetMenuDetailsInput(restaurant_reference=menu_reference))
                    )
                    raw_items = list((menu_details or {}).get("items") or [])
                    menu_items_out = [
                        {
                            **item,
                            "restaurant_id": card.get("restaurant_id"),
                            "restaurant_name": card.get("name"),
                            "restaurant_slug": card.get("slug"),
                        }
                        for item in raw_items
                        if isinstance(item, dict)
                    ]
            except Exception as exc:
                logger.warning("menu_lookup_failed error_type=%s", type(exc).__name__)
                menu_details = None
        # Entity switch hygiene: do not leak an old search area onto a newly resolved
        # restaurant in a different city/area; preserve unrelated prefs (party_size, date, time).
        updated_prefs = prefs
        if card.get("city") and prefs.city and normalize_key(str(card.get("city"))) != normalize_key(str(prefs.city)):
            updated_prefs = updated_prefs.model_copy(update={"city": card.get("city"), "area": card.get("area")})
        details_result = {**details, "menu_details": menu_details, "menu_comparison": menu_comparison}
        ranked = _single_card_ranking(card, updated_prefs)
        meta.update({"rag_attempted": False, "rag_used": False, "rag_empty": False, "ml_used": False, "ranking_mode": "details"})
        return {
            "extracted_preferences": updated_prefs.public_dict(),
            "details_result": details_result,
            "menu_details_result": menu_details,
            "menu_items_result": menu_items_out[:20],
            "selected_restaurant": card,
            "live_restaurant_data": [card],
            "ranked_recommendations": ranked,
            "candidate_restaurant_ids": [card.get("restaurant_id")] if card.get("restaurant_id") else [],
            "ml_result": {"scores": {}, "mode": "details", "ml_used": False, "fallback_reason": None},
            "errors": errors,
            "execution_metadata": meta,
            **_tool_updates(state.get("tool_trace"), tools),
        }

    # ------------------------------------------------------------------ #
    # Route: menu (strictly returns MenuItemCard[]; NO restaurant card)
    # ------------------------------------------------------------------ #
    def menu_node(state: ChatState) -> dict[str, Any]:
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        extraction = LLMExtraction.model_validate(state.get("extraction") or {})
        parsed = parse_menu_request(state.get("message") or "")
        started_trace = list(state.get("tool_trace") or [])

        def _with_tools(update: dict[str, Any]) -> dict[str, Any]:
            update.update(_tool_updates(started_trace, tools))
            return update

        details = resolve_target(state, tools, prefer_first_previous=False)
        if not details or not details.get("restaurant"):
            update = _clarify_update(
                "menu_search",
                "Which restaurant's menu would you like to view?",
                ["Show me The Johri menu", "Show me Olive & Ember menu"],
            )
            update.update({"errors": errors, "execution_metadata": meta, "menu_items_result": [], "ranked_recommendations": []})
            return _with_tools(update)

        card = details["restaurant"]
        name = card.get("name") or "This restaurant"
        ref = str(card.get("restaurant_id") or card.get("name") or "")

        price_min = parsed["price_min"] if parsed["price_min"] is not None else extraction.price_min
        price_max = parsed["price_max"] if parsed["price_max"] is not None else extraction.price_max
        food_types = list(extraction.food_preferences or []) or list(parsed["food_types"] or [])
        sort_by = parsed["sort_by"] if (parsed["is_min"] or parsed["is_max"]) else (
            extraction.sort_by if extraction.sort_by in {"price_asc", "price_desc", "recommended"} else parsed["sort_by"]
        )
        limit = int(parsed["limit"])

        try:
            menu_res = _decode_result(
                tools.search_menu_items(
                    SearchMenuItemsInput(
                        restaurant_reference=ref,
                        query=extraction.dish_or_keyword,
                        category=extraction.category,
                        food_types=food_types,
                        price_min=price_min,
                        price_max=price_max,
                        available_only=True,
                        sort_by=sort_by,
                        limit=limit,
                    )
                )
            ) or {}
        except ValueError as exc:
            _append_error(errors, "invalid_price_range", "menu")
            return _with_tools(
                {
                    "selected_restaurant": card,
                    "menu_items_result": [],
                    "ranked_recommendations": [],
                    "draft_response": {
                        "message": f"I couldn't filter the menu for {name}: {exc}.",
                        "follow_up_question": None,
                        "follow_up_suggestions": [f"Show me {name} menu", f"Cheapest dish at {name}"],
                        "reasons": {},
                    },
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )
        except Exception as exc:
            logger.warning("menu_node_failed error_type=%s", type(exc).__name__)
            _append_error(errors, "menu_unavailable", "menu")
            menu_res = {"found": False, "items": []}

        items = [
            {
                **item,
                "restaurant_id": item.get("restaurant_id") or card.get("restaurant_id"),
                "restaurant_name": item.get("restaurant_name") or name,
                "restaurant_slug": item.get("restaurant_slug") or card.get("slug"),
            }
            for item in (menu_res.get("items") or [])
            if isinstance(item, dict) and item.get("name")
        ]

        if not items:
            if food_types or extraction.category or price_min is not None or price_max is not None or extraction.dish_or_keyword:
                msg = f"No menu items at {name} matched your filters right now."
            else:
                msg = f"{name} does not have any available menu items listed on BookMyTable right now."
        elif parsed["is_max"] or sort_by == "price_desc":
            top = items[0]
            p_str = f"₹{top['price']:g}" if isinstance(top.get("price"), (int, float)) else "price unavailable"
            msg = f"The most expensive dish at {name} is {top['name']} ({p_str})."
        elif parsed["is_min"] or (limit == 1 and sort_by == "price_asc"):
            top = items[0]
            p_str = f"₹{top['price']:g}" if isinstance(top.get("price"), (int, float)) else "price unavailable"
            msg = f"The cheapest dish at {name} is {top['name']} ({p_str})."
        elif food_types:
            msg = f"Here are {len(items)} {', '.join(food_types)} dish(es) from {name}'s menu."
        else:
            msg = f"Here are {len(items)} available menu item(s) from {name}."

        meta.update(
            {
                "rag_attempted": False,
                "rag_used": False,
                "rag_empty": False,
                "ml_used": False,
                "ranking_mode": "menu",
                "menu": {
                    "restaurant_id": card.get("restaurant_id"),
                    "restaurant_name": name,
                    "sort_by": sort_by,
                    "returned_count": len(items),
                    "total_items": menu_res.get("total_items", 0),
                },
            }
        )
        return _with_tools(
            {
                "details_result": details,
                "selected_restaurant": card,
                "live_restaurant_data": [],
                "ranked_recommendations": [],
                "menu_items_result": items[:20],
                "table_items_result": [],
                "timings_result": None,
                "ml_result": {"scores": {}, "mode": "menu", "ml_used": False, "fallback_reason": None},
                "draft_response": {
                    "message": msg,
                    "follow_up_question": None,
                    "follow_up_suggestions": [
                        f"Show vegetarian dishes at {name}",
                        f"Cheapest dish at {name}",
                        f"Show tables at {name}",
                    ],
                    "reasons": {},
                },
                "errors": errors,
                "execution_metadata": meta,
            }
        )

    # ------------------------------------------------------------------ #
    # Route: timings (strictly returns RestaurantTimingsCard; NO restaurant card)
    # ------------------------------------------------------------------ #
    def _format_minutes_12h(minutes: Any) -> str | None:
        if minutes is None or isinstance(minutes, bool):
            return None
        try:
            total = int(minutes)
        except (TypeError, ValueError):
            return None
        if total < 0 or total > 1440:
            return None
        if total == 1440:
            return "12:00 AM"
        hh = (total // 60) % 24
        mm = total % 60
        period = "AM" if hh < 12 else "PM"
        hh12 = hh % 12 or 12
        return f"{hh12}:{mm:02d} {period}"

    def timings_node(state: ChatState) -> dict[str, Any]:
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        started_trace = list(state.get("tool_trace") or [])

        def _with_tools(update: dict[str, Any]) -> dict[str, Any]:
            update.update(_tool_updates(started_trace, tools))
            return update

        details = resolve_target(state, tools, prefer_first_previous=False)
        if not details or not details.get("restaurant"):
            update = _clarify_update(
                "restaurant_details",
                "Which restaurant's timings would you like to check?",
                ["Check timings for The Johri", "Check timings for Olive & Ember"],
            )
            update.update({"errors": errors, "execution_metadata": meta, "timings_result": None, "ranked_recommendations": []})
            return _with_tools(update)

        card = details["restaurant"]
        name = card.get("name") or "This restaurant"
        raw_hours = details.get("opening_hours") if isinstance(details.get("opening_hours"), dict) else {}
        tz_name = str(card.get("timezone") or "Asia/Kolkata").strip() or "Asia/Kolkata"

        try:
            now_dt = deps.now_fn()
            if ZoneInfo is not None:
                local_dt = now_dt.astimezone(ZoneInfo(tz_name))
            else:
                local_dt = now_dt.astimezone(timezone(timedelta(hours=5, minutes=30)))
        except Exception:
            local_dt = deps.now_fn().astimezone(timezone(timedelta(hours=5, minutes=30)))
            tz_name = "Asia/Kolkata"

        day_keys = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        day_labels = {
            "mon": "Monday",
            "tue": "Tuesday",
            "wed": "Wednesday",
            "thu": "Thursday",
            "fri": "Friday",
            "sat": "Saturday",
            "sun": "Sunday",
        }
        today_key = day_keys[local_dt.weekday()]
        now_minutes = local_dt.hour * 60 + local_dt.minute

        days_out: list[dict[str, Any]] = []
        is_open_now: bool | None = None
        today_summary: str | None = None
        for key in day_keys:
            slot = raw_hours.get(key) if isinstance(raw_hours.get(key), dict) else None
            if not slot:
                continue
            closed = bool(slot.get("isClosed", False))
            open_m = slot.get("open")
            close_m = slot.get("close")
            open_str = _format_minutes_12h(open_m)
            close_str = _format_minutes_12h(close_m)
            days_out.append(
                {
                    "day": key,
                    "label": day_labels[key],
                    "open_minutes": int(open_m) if isinstance(open_m, (int, float)) and not isinstance(open_m, bool) else None,
                    "close_minutes": int(close_m) if isinstance(close_m, (int, float)) and not isinstance(close_m, bool) else None,
                    "open_time": open_str,
                    "close_time": close_str,
                    "is_closed": closed,
                }
            )
            if key == today_key:
                if closed:
                    is_open_now = False
                    today_summary = f"Closed today ({day_labels[key]})"
                elif isinstance(open_m, (int, float)) and isinstance(close_m, (int, float)):
                    om, cm = int(open_m), int(close_m)
                    if cm <= om:  # overnight
                        is_open_now = now_minutes >= om or now_minutes < cm
                    else:
                        is_open_now = om <= now_minutes < cm
                    today_summary = f"{open_str} – {close_str}" + (" (Open now)" if is_open_now else " (Closed right now)")

        timings_payload = {
            "restaurant_id": card.get("restaurant_id"),
            "restaurant_name": name,
            "restaurant_slug": card.get("slug"),
            "timezone": tz_name,
            "is_open_now": is_open_now,
            "current_day": day_labels[today_key],
            "today_summary": today_summary,
            "days": days_out,
        }

        if not days_out:
            msg = f"Operating hours for {name} are not currently listed on BookMyTable."
        elif today_summary:
            msg = f"Here are the operating hours for {name}. Today ({day_labels[today_key]}): {today_summary}."
        else:
            msg = f"Here are the operating hours for {name}."

        meta.update(
            {
                "rag_attempted": False,
                "rag_used": False,
                "rag_empty": False,
                "ml_used": False,
                "ranking_mode": "timings",
                "timings": {
                    "restaurant_id": card.get("restaurant_id"),
                    "restaurant_name": name,
                    "has_hours": bool(days_out),
                    "is_open_now": is_open_now,
                },
            }
        )
        return _with_tools(
            {
                "details_result": details,
                "selected_restaurant": card,
                "live_restaurant_data": [],
                "ranked_recommendations": [],
                "menu_items_result": [],
                "table_items_result": [],
                "timings_result": timings_payload,
                "ml_result": {"scores": {}, "mode": "timings", "ml_used": False, "fallback_reason": None},
                "draft_response": {
                    "message": msg,
                    "follow_up_question": None,
                    "follow_up_suggestions": [
                        f"Show me {name} menu",
                        f"Cheapest table at {name}",
                        f"Check availability at {name}",
                    ],
                    "reasons": {},
                },
                "errors": errors,
                "execution_metadata": meta,
            }
        )

    # ------------------------------------------------------------------ #
    # Route: table_pricing (direct MongoDB `tables` — NO availability required)
    # ------------------------------------------------------------------ #
    def table_pricing(state: ChatState) -> dict[str, Any]:
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        extraction = LLMExtraction.model_validate(state.get("extraction") or {})
        parsed = parse_table_price_request(state.get("message") or "")
        started_trace = list(state.get("tool_trace") or [])

        def _with_tools(update: dict[str, Any]) -> dict[str, Any]:
            update.update(_tool_updates(started_trace, tools))
            return update

        details = resolve_target(state, tools, prefer_first_previous=False)
        if not details or not details.get("restaurant"):
            update = _clarify_update(
                "budget_search",
                "Which restaurant would you like me to check table prices for?",
                ["Cheapest table at The Johri", "Show tables between ₹50 and ₹70"],
            )
            update.update({"errors": errors, "execution_metadata": meta, "table_items_result": [], "ranked_recommendations": []})
            return _with_tools(update)

        card = details["restaurant"]
        name = card.get("name") or "This restaurant"

        # Deterministic precedence: explicit range/sort from user text overrides defaults.
        price_min = parsed["price_min"] if parsed["price_min"] is not None else extraction.price_min
        price_max = parsed["price_max"] if parsed["price_max"] is not None else extraction.price_max
        sort_by = parsed["sort_by"] if (parsed["is_min"] or parsed["is_max"] or parsed["is_compare"]) else (
            extraction.sort_by if extraction.sort_by in {"price_asc", "price_desc"} else "price_asc"
        )
        limit = int(parsed["limit"])
        # Do NOT force stale previous-turn party_size onto a price-only table query.
        min_capacity = int(extraction.party_size) if extraction.party_size is not None else None

        try:
            table_result = _decode_result(
                tools.search_tables(
                    SearchTablesInput(
                        restaurant_reference=str(card.get("restaurant_id") or card.get("name") or ""),
                        price_min=price_min,
                        price_max=price_max,
                        min_capacity=min_capacity,
                        table_type=extraction.table_type,
                        features=list(extraction.table_features or []),
                        sort_by=sort_by,
                        limit=limit,
                    )
                )
            ) or {}
        except ValueError as exc:
            _append_error(errors, "invalid_price_range", "table_pricing")
            return _with_tools(
                {
                    "selected_restaurant": card,
                    "table_items_result": [],
                    "ranked_recommendations": [],
                    "draft_response": {
                        "message": f"I couldn't filter table prices for {name}: {exc}.",
                        "follow_up_question": None,
                        "follow_up_suggestions": [f"Cheapest table at {name}", f"Most expensive table at {name}"],
                        "reasons": {},
                    },
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )
        except Exception as exc:
            logger.warning("table_pricing_failed error_type=%s", type(exc).__name__)
            _append_error(errors, "table_pricing_unavailable", "table_pricing")
            table_result = {"found": False, "tables": [], "pricing_missing": True}

        found_tables = list(table_result.get("tables") or [])
        pricing_missing = bool(table_result.get("pricing_missing"))

        def _fmt_table_line(t: dict[str, Any]) -> str:
            tname = t.get("display_name") or t.get("name") or "Table"
            ttype = str(t.get("type") or "").replace("_", " ").strip()
            cap = t.get("capacity")
            price = t.get("price")
            parts = []
            if ttype:
                parts.append(ttype)
            if cap:
                parts.append(f"{cap} guests")
            detail = f" ({', '.join(parts)})" if parts else ""
            price_str = f"₹{price:g}" if isinstance(price, (int, float)) else "price not configured"
            return f"{tname}{detail} — {price_str}"

        if not found_tables:
            if price_min is not None or price_max is not None:
                rng = (
                    f"₹{price_min:g}–₹{price_max:g}"
                    if (price_min is not None and price_max is not None)
                    else (f"₹{price_min:g}+" if price_min is not None else f"up to ₹{price_max:g}")
                )
                msg = f"No tables at {name} matched the price range {rng}."
                if table_result.get("missing_price_count", 0) > 0:
                    msg += " Some tables do not have a configured table price."
            else:
                msg = f"I couldn't find active tables configured for {name}."
        elif pricing_missing:
            msg = f"I found {len(found_tables)} table(s) at {name}, but table pricing is not configured in the database yet."
        elif parsed["is_compare"] and len(found_tables) >= 2:
            lines = "; ".join(_fmt_table_line(t) for t in found_tables[:4])
            msg = f"Here is the table price comparison for {name}: {lines}."
        elif parsed["is_max"] or sort_by == "price_desc":
            top = found_tables[0]
            msg = f"The highest-priced table at {name} is {_fmt_table_line(top)}."
        elif parsed["is_min"] or limit == 1:
            top = found_tables[0]
            msg = f"The lowest-priced table at {name} is {_fmt_table_line(top)}."
        else:
            lines = "; ".join(_fmt_table_line(t) for t in found_tables[:5])
            msg = f"Matching tables at {name}: {lines}."

        meta.update(
            {
                "rag_attempted": False,
                "rag_used": False,
                "rag_empty": False,
                "ml_used": False,
                "ranking_mode": "table_pricing",
                "table_pricing": {
                    "restaurant_id": card.get("restaurant_id"),
                    "restaurant_name": name,
                    "sort_by": sort_by,
                    "limit": limit,
                    "price_min": price_min,
                    "price_max": price_max,
                    "returned_count": len(found_tables),
                    "pricing_missing": pricing_missing,
                },
            }
        )
        return _with_tools(
            {
                "details_result": details,
                "selected_restaurant": card,
                "live_restaurant_data": [],
                "ranked_recommendations": [],
                "table_items_result": found_tables,
                "ml_result": {"scores": {}, "mode": "table_pricing", "ml_used": False, "fallback_reason": None},
                "draft_response": {
                    "message": msg,
                    "follow_up_question": None,
                    "follow_up_suggestions": [
                        f"Most expensive table at {name}",
                        f"Compare the cheapest two tables at {name}",
                        f"Check availability at {name}",
                    ],
                    "reasons": {},
                },
                "errors": errors,
                "execution_metadata": meta,
            }
        )

    # ------------------------------------------------------------------ #
    # Route: availability (never uses vector docs; never fabricates slots)
    # ------------------------------------------------------------------ #
    def availability(state: ChatState) -> dict[str, Any]:
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        prefs = _public_prefs(state)
        started_trace = list(state.get("tool_trace") or [])

        def _with_tools(update: dict[str, Any]) -> dict[str, Any]:
            update.update(_tool_updates(started_trace, tools))
            return update

        details = resolve_target(state, tools, prefer_first_previous=False)
        if not details or not details.get("restaurant"):
            update = _clarify_update(
                "availability_check",
                "Which restaurant should I check table availability for? Tell me its name or pick one from my suggestions.",
                ["Check availability at the first one", "Find restaurants in Jaipur"],
            )
            update.update({"errors": errors, "execution_metadata": meta})
            return _with_tools(update)

        card = details["restaurant"]
        name = card.get("name") or "This restaurant"
        base_update: dict[str, Any] = {
            "details_result": details,
            "selected_restaurant": card,
            "live_restaurant_data": [card],
            "candidate_restaurant_ids": [card.get("restaurant_id")] if card.get("restaurant_id") else [],
            "errors": errors,
        }

        # Party size(s): support single (`prefs.party_size`) AND multi-party follow-ups
        # like "2 and 4 both" without silently discarding one value.
        pending = state.get("pending_clarification")
        parsed_sizes = (
            parse_party_sizes(state.get("message") or "")
            if (isinstance(pending, dict) and pending.get("intent") == "availability_check")
            or re.search(r"\b\d{1,2}\s*(?:and|&|,)\s*\d{1,2}\b", state.get("message") or "", re.IGNORECASE)
            else []
        )
        if parsed_sizes:
            party_sizes = parsed_sizes
        elif prefs.party_size is not None:
            party_sizes = [int(prefs.party_size)]
        else:
            party_sizes = []

        if not party_sizes:
            update = _clarify_update(
                "availability_check",
                f"For how many guests should I check availability at {name}?",
                [f"Check availability for 2 at {name}", f"Check availability for 4 at {name}"],
            )
            base_update.update(update)
            base_update["execution_metadata"] = meta
            return _with_tools(base_update)

        primary_guests = party_sizes[0]
        if prefs.party_size is None:
            prefs = prefs.model_copy(update={"party_size": primary_guests})

        today = deps.today_fn()
        target_date = today
        if prefs.preferred_date:
            try:
                wanted = date.fromisoformat(prefs.preferred_date)
            except ValueError:
                wanted = None
            if wanted is not None:
                if wanted < today:
                    update = _clarify_update(
                        "availability_check",
                        f"That date ({prefs.preferred_date}) has already passed. Which upcoming date should I check for {name}?",
                        ["Check availability tonight", "Check availability tomorrow"],
                    )
                    base_update.update(update)
                    base_update["execution_metadata"] = meta
                    return _with_tools(base_update)
                if (wanted - today).days > 90:
                    update = _clarify_update(
                        "availability_check",
                        "I can only check table availability up to 90 days ahead. Which nearer date works for you?",
                        ["Check availability this weekend"],
                    )
                    base_update.update(update)
                    base_update["execution_metadata"] = meta
                    return _with_tools(base_update)
                target_date = wanted

        date_str = target_date.isoformat()
        date_label = "today" if target_date == today else target_date.strftime("%a, %d %b %Y")

        if not card.get("has_tables"):
            meta.update(
                {
                    "rag_attempted": False,
                    "rag_used": False,
                    "ml_used": False,
                    "ranking_mode": "availability",
                    "availability": {"supported": False, "checked": False, "reason": "tables_not_enabled"},
                }
            )
            matched = ["Table booking not enabled"] if not card.get("booking_url") else []
            base_update.update(
                {
                    "availability_result": {"supported": False, "checked": False, "reason": "tables_not_enabled"},
                    "ranked_recommendations": _single_card_ranking(card, prefs, matched=matched or None, reason="View restaurant details"),
                    "draft_response": {
                        "message": f"{name} doesn't have table booking enabled on BookMyTable right now, so I can't check live availability for it. You can still view its details below.",
                        "follow_up_question": None,
                        "follow_up_suggestions": ["Find another restaurant", "Show restaurant details"],
                        "reasons": {card.get("restaurant_id") or "": "View restaurant details"},
                    },
                    "execution_metadata": meta,
                }
            )
            return _with_tools(base_update)

        if not card.get("slug"):
            meta.update({"ranking_mode": "availability", "availability": {"supported": False, "checked": False, "reason": "slug_missing"}, "rag_attempted": False, "rag_used": False, "ml_used": False})
            base_update.update(
                {
                    "availability_result": {"supported": False, "checked": False, "reason": "slug_missing"},
                    "draft_response": {
                        "message": f"I couldn't check live availability for {name} because its booking reference is incomplete. Please open its restaurant page to check slots.",
                        "follow_up_question": None,
                        "follow_up_suggestions": ["Show restaurant details"],
                        "reasons": {},
                    },
                    "execution_metadata": meta,
                }
            )
            return _with_tools(base_update)

        by_party_size: list[dict[str, Any]] = []
        try:
            if len(party_sizes) == 1:
                availability_data = _decode_result(
                    tools.check_restaurant_availability(
                        AvailabilityInput(
                            branch_slug=str(card["slug"]),
                            date=date_str,
                            guests=int(party_sizes[0]),
                        )
                    )
                ) or {}
            else:
                merged_slots: list[str] = []
                merged_tables: list[dict[str, Any]] = []
                seen_table_keys: set[str] = set()
                for g in party_sizes:
                    res_g = _decode_result(
                        tools.check_restaurant_availability(
                            AvailabilityInput(
                                branch_slug=str(card["slug"]),
                                date=date_str,
                                guests=int(g),
                            )
                        )
                    ) or {}
                    g_slots = [s for s in (res_g.get("slots") or []) if isinstance(s, str)]
                    g_tables = [t for t in (res_g.get("tables") or []) if isinstance(t, dict)]
                    by_party_size.append(
                        {
                            "guests": int(g),
                            "available": bool(g_slots),
                            "slots": g_slots[:6],
                            "table_count": len(g_tables),
                            "available_table_count": int(res_g.get("available_table_count") or 0),
                        }
                    )
                    for s in g_slots:
                        if s not in merged_slots:
                            merged_slots.append(s)
                    for tbl in g_tables:
                        key = str(tbl.get("table_id") or tbl.get("name") or f"{g}:{len(merged_tables)}")
                        if key not in seen_table_keys:
                            seen_table_keys.add(key)
                            merged_tables.append({**tbl, "requested_guests": int(g)})
                merged_slots.sort()
                availability_data = {
                    "slots": merged_slots,
                    "tables": merged_tables,
                    "table_count": len(merged_tables),
                    "available_table_count": sum(1 for t in merged_tables if t.get("is_available")),
                    "by_party_size": by_party_size,
                }
        except AvailabilityUnavailableError as exc:
            logger.warning("availability_check_failed error_type=%s", type(exc).__name__)
            _append_error(errors, "availability_unavailable", "availability")
            meta.update(
                {
                    "rag_attempted": False,
                    "rag_used": False,
                    "ml_used": False,
                    "ranking_mode": "availability",
                    "availability": {"supported": True, "checked": False, "date": date_str, "guests": int(prefs.party_size), "error": "availability_unavailable"},
                }
            )
            base_update.update(
                {
                    "availability_result": {"supported": True, "checked": False, "date": date_str, "guests": int(prefs.party_size), "error": "availability_unavailable"},
                    "ranked_recommendations": _single_card_ranking(card, prefs, reason=f"Live availability for {date_str} could not be confirmed"),
                    "draft_response": {
                        "message": f"I couldn't reach live table availability for {name} right now, so I can't confirm open slots for {date_label}. Please try again in a moment or open its booking page.",
                        "follow_up_question": None,
                        "follow_up_suggestions": ["Try availability again", "Show restaurant details"],
                        "reasons": {card.get("restaurant_id") or "": f"Live availability for {date_str} could not be confirmed"},
                    },
                    "execution_metadata": meta,
                }
            )
            return _with_tools(base_update)
        except Exception as exc:
            logger.warning("availability_check_failed error_type=%s", type(exc).__name__)
            _append_error(errors, "availability_unavailable", "availability")
            meta.update(
                {
                    "rag_attempted": False,
                    "rag_used": False,
                    "ml_used": False,
                    "ranking_mode": "availability",
                    "availability": {"supported": True, "checked": False, "date": date_str, "guests": int(prefs.party_size), "error": "availability_unavailable"},
                }
            )
            base_update.update(
                {
                    "availability_result": {"supported": True, "checked": False, "date": date_str, "guests": int(prefs.party_size), "error": "availability_unavailable"},
                    "draft_response": {
                        "message": f"I couldn't reach live table availability for {name} right now, so I can't confirm open slots for {date_label}. Please try again in a moment or open its booking page.",
                        "follow_up_question": None,
                        "follow_up_suggestions": ["Try availability again", "Show restaurant details"],
                        "reasons": {},
                    },
                    "execution_metadata": meta,
                }
            )
            return _with_tools(base_update)

        slots = [s for s in (availability_data.get("slots") or []) if isinstance(s, str)]
        raw_tables = [t for t in (availability_data.get("tables") or []) if isinstance(t, dict)]
        extraction = LLMExtraction.model_validate(state.get("extraction") or {})
        parsed_tbl = parse_table_price_request(state.get("message") or "")
        table_sort = parsed_tbl["sort_by"] if (parsed_tbl["is_min"] or parsed_tbl["is_max"] or parsed_tbl["is_compare"]) else (
            extraction.sort_by if extraction.sort_by in {"price_asc", "price_desc"} else "none"
        )
        table_limit = int(parsed_tbl["limit"]) if (parsed_tbl["is_min"] or parsed_tbl["is_max"] or parsed_tbl["is_compare"]) else 20
        eff_price_min = parsed_tbl["price_min"] if parsed_tbl["price_min"] is not None else extraction.price_min
        eff_price_max = parsed_tbl["price_max"] if parsed_tbl["price_max"] is not None else extraction.price_max
        table_features = list(extraction.table_features or [])
        wanted_table_type = extraction.table_type
        table_filter_result: dict[str, Any] = {}
        table_compare_result: dict[str, Any] = {}
        if raw_tables:
            if extraction.compare_items and len(extraction.compare_items) >= 2 and extraction.query_scope == "table":
                table_compare_result = _decode_result(
                    tools.compare_tables(
                        CompareTablesInput(
                            tables=raw_tables,
                            table_names=extraction.compare_items,
                        )
                    )
                ) or {}
                display_tables = list(table_compare_result.get("tables") or [])
            else:
                table_filter_result = _decode_result(
                    tools.filter_tables_by_price(
                        FilterTablesInput(
                            tables=raw_tables,
                            price_min=eff_price_min,
                            price_max=eff_price_max,
                            min_capacity=int(prefs.party_size),
                            table_type=wanted_table_type,
                            features=table_features,
                            available_only=True,
                            sort_by=table_sort,
                        )
                    )
                ) or {}
                display_tables = list(table_filter_result.get("tables") or [])[:table_limit]
        else:
            display_tables = []

        # Annotate table cards with restaurant reference
        table_cards_out = [
            {
                **t,
                "name": str(t.get("name") or t.get("display_name") or "Table"),
                "restaurant_id": card.get("restaurant_id"),
                "restaurant_name": card.get("name"),
                "restaurant_slug": card.get("slug"),
            }
            for t in display_tables[:20]
        ]

        message_text = (state.get("message") or "").lower()
        preferred_time = prefs.preferred_time
        selected_slots = list(slots)
        near_preferred = False
        if preferred_time:
            wanted_minutes = minutes_from_hhmm(preferred_time)
            if wanted_minutes is not None:
                near = [s for s in slots if (minutes_from_hhmm(s) is not None and abs(minutes_from_hhmm(s) - wanted_minutes) <= 90)]
                if near:
                    selected_slots = near
                    near_preferred = True
                else:
                    selected_slots = []
        elif any(word in message_text for word in ("tonight", "this evening", "evening")):
            evening = [s for s in slots if (minutes_from_hhmm(s) is not None and minutes_from_hhmm(s) >= 17 * 60)]
            if evening:
                selected_slots = evening
        display_slots = selected_slots[:6]
        available_table_count = int(availability_data.get("available_table_count") or 0)
        checked_result = {
            "supported": True,
            "checked": True,
            "date": date_str,
            "guests": int(prefs.party_size),
            "party_sizes": party_sizes,
            "by_party_size": by_party_size,
            "available": bool(display_slots),
            "slot_count": len(slots),
            "matched_slots": display_slots,
            "preferred_time": preferred_time,
            "available_table_count": available_table_count,
            "filtered_table_count": len(table_cards_out),
            "missing_price_count": table_filter_result.get("missing_price_count", 0),
            "cheapest_table": table_filter_result.get("cheapest_table") or table_compare_result.get("cheapest_table"),
            "most_expensive_table": table_filter_result.get("most_expensive_table") or table_compare_result.get("most_expensive_table"),
        }
        card_reason = f"Live availability checked for {date_label}" + (f" at {preferred_time}" if preferred_time else "")
        if len(party_sizes) > 1 and by_party_size:
            parts = []
            for entry in by_party_size:
                if entry["available"]:
                    parts.append(f"{entry['guests']} guests: {', '.join(entry['slots'][:4])} ({entry['available_table_count']} table(s))")
                else:
                    parts.append(f"{entry['guests']} guests: no open slots")
            reason_text = f"I checked live availability at {name} for {date_label} — " + "; ".join(parts) + "."
        elif display_slots:
            reason_text = (
                f"{name} has live table availability for {prefs.party_size} guest(s) on {date_label}. "
                f"Times include {', '.join(display_slots)}."
                + (" Closest to your preferred time." if near_preferred else "")
                + (f" Found {len(table_cards_out)} matching available table(s)." if table_cards_out else "")
                + " You can reserve through the secure BookMyTable booking page below."
            )
            if (extraction.price_min is not None or extraction.price_max is not None) and not table_cards_out:
                if table_filter_result.get("missing_price_count", 0) > 0:
                    reason_text = (
                        f"I checked live availability for {name} on {date_label}, but no tables matched that price range "
                        "because table pricing is not configured on some or all tables."
                    )
        elif preferred_time and slots:
            reason_text = (
                f"I checked live availability for {name} on {date_label} for {prefs.party_size} guest(s). "
                f"I don't see open slots near {preferred_time}, and {len(slots)} other time(s) are listed in the booking flow."
            )
        else:
            reason_text = (
                f"I checked live availability for {name} on {date_label} for {prefs.party_size} guest(s), "
                "but there are no open table slots right now. Try a different time or date."
            )
        if available_table_count == 0 and not display_slots:
            reason_text += " No tables currently fit that party size."
        meta.update(
            {
                "rag_attempted": False,
                "rag_used": False,
                "rag_empty": False,
                "ml_used": False,
                "ranking_mode": "availability",
                "availability": {
                    "supported": True,
                    "checked": True,
                    "date": date_str,
                    "guests": int(prefs.party_size),
                    "available": bool(display_slots),
                    "slot_count": len(slots),
                    "table_count": len(table_cards_out),
                },
            }
        )
        base_update.update(
            {
                "availability_result": checked_result,
                "table_items_result": table_cards_out,
                "ranked_recommendations": _single_card_ranking(card, prefs, matched=["Live availability checked"], reason=card_reason),
                "draft_response": {
                    "message": reason_text,
                    "follow_up_question": None,
                    "follow_up_suggestions": ["Try a different date", "Show restaurant details"] if not display_slots else ["Check another restaurant", "Show restaurant details"],
                    "reasons": {card.get("restaurant_id") or "": card_reason},
                },
                "execution_metadata": meta,
            }
        )
        return _with_tools(base_update)

    # ------------------------------------------------------------------ #
    # Route: explain
    # ------------------------------------------------------------------ #
    def explain(state: ChatState) -> dict[str, Any]:
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        prefs = _public_prefs(state)
        target = resolve_target(state, tools, prefer_first_previous=True)
        if not target or not target.get("restaurant"):
            update = _clarify_update(
                "recommendation_explanation",
                "Which restaurant would you like me to explain? Tell me its name, or ask right after I recommend a few places.",
                ["Why did you recommend the first one?", "Find restaurants in Kota"],
            )
            update.update({"errors": errors, "execution_metadata": meta, **_tool_updates(state.get("tool_trace"), tools)})
            return update

        card = target["restaurant"]
        target_id = str(card.get("restaurant_id") or "")
        previous = [r for r in (state.get("previous_recommendations") or []) if isinstance(r, dict)]
        previous_rec = next(
            (r for r in previous if str(r.get("restaurant_id") or "") == target_id or (r.get("name") and normalize_key(str(r.get("name"))) == normalize_key(str(card.get("name") or "")))),
            None,
        )
        last_ranking = state.get("last_ranking") or {}
        ranking_mode = str((previous_rec or {}).get("score_source") or last_ranking.get("mode") or "structured")
        score = (previous_rec or {}).get("recommendation_score")
        try:
            score = float(score) if score is not None else None
        except (TypeError, ValueError):
            score = None
        matched = list((previous_rec or {}).get("matched_preferences") or matched_preferences_for(card, prefs))
        preference_query = build_knowledge_query(state.get("message") or "", prefs)
        if not prefs.has_soft_preferences():
            preference_query = f"{card.get('name') or ''} {', '.join(card.get('cuisines') or [])} ambience experience reviews food"
        try:
            evidence = _decode_result(
                tools.get_recommendation_explanation(
                    ExplanationInput(
                        restaurant_reference=target_id or str(card.get("slug") or card.get("name") or ""),
                        previous_reason=clean_text((previous_rec or {}).get("reason"), max_length=380) or None,
                        matched_preferences=matched[:8],
                        preference_query=clean_text(preference_query, max_length=480),
                        ranking_mode=ranking_mode[:60],
                        recommendation_score=score,
                    )
                )
            ) or {}
        except Exception as exc:
            logger.warning("tool_failed tool=get_recommendation_explanation error_type=%s", type(exc).__name__)
            _append_error(errors, "explanation_context_unavailable", "explain")
            evidence = {
                "found": True,
                "restaurant": card,
                "details": target,
                "knowledge_chunks": [],
                "previous_reason": (previous_rec or {}).get("reason"),
                "matched_preferences": matched,
                "ranking_mode": ranking_mode,
                "recommendation_score": score,
                "evidence_gaps": ["knowledge_unavailable"],
            }

        chunks = [c for c in (evidence.get("knowledge_chunks") or []) if isinstance(c, dict)]
        gaps = list(evidence.get("evidence_gaps") or [])
        if "knowledge_unavailable" in gaps:
            _append_error(errors, "rag_unavailable", "explain")
        details = evidence.get("details") or target
        evidence_card = (details or {}).get("restaurant") or card
        reason_text = clean_text(evidence.get("previous_reason"), max_length=280) or fallback_reason(evidence_card, prefs, matched)
        ranked = _single_card_ranking(
            evidence_card,
            prefs,
            matched=matched,
            reason=reason_text,
            score=score,
            source="ncf_model" if ranking_mode == "ncf_model" else "structured_fallback",
        )
        rag_attempted = "knowledge_unavailable" not in gaps
        meta.update(
            {
                "rag_attempted": rag_attempted,
                "rag_used": bool(chunks),
                "rag_empty": bool("knowledge_empty" in gaps or (rag_attempted and not chunks)),
                "ml_used": False,
                "ranking_mode": "explanation",
                "explanation": {
                    "target_restaurant_id": target_id,
                    "previous_ranking_mode": ranking_mode,
                    "evidence_gaps": gaps,
                    "knowledge_chunks": len(chunks),
                },
            }
        )
        return {
            "details_result": details,
            "explanation_context": {
                "found": True,
                "previous_reason": evidence.get("previous_reason"),
                "matched_preferences": matched,
                "ranking_mode": ranking_mode,
                "recommendation_score": score,
                "evidence_gaps": gaps,
                "target_name": evidence_card.get("name"),
            },
            "retrieved_documents": chunks,
            "selected_restaurant": evidence_card,
            "live_restaurant_data": [evidence_card],
            "ranked_recommendations": ranked,
            "candidate_restaurant_ids": [evidence_card.get("restaurant_id")] if evidence_card.get("restaurant_id") else [],
            "ml_result": {"scores": {}, "mode": "explanation", "ml_used": False, "fallback_reason": None},
            "errors": errors,
            "execution_metadata": meta,
            **_tool_updates(state.get("tool_trace"), tools),
        }

    # ------------------------------------------------------------------ #
    # Route: booking (conversational booking workflow; NEVER locks table or writes DB)
    # ------------------------------------------------------------------ #
    def booking(state: ChatState) -> dict[str, Any]:
        tools = make_tools(state)
        errors = _errors(state)
        meta = _meta(state)
        prefs = _public_prefs(state)
        extraction = LLMExtraction.model_validate(state.get("extraction") or {})
        message_text = state.get("message") or ""
        started_trace = list(state.get("tool_trace") or [])
        today = deps.today_fn()

        def _with_tools(update: dict[str, Any]) -> dict[str, Any]:
            update.update(_tool_updates(started_trace, tools))
            return update

        # Handle explicit cancellation
        if is_booking_cancel_message(message_text) or extraction.booking_action == "cancel":
            cancelled = empty_booking_state(state.get("user_id"))
            cancelled["booking_status"] = "cancelled"
            meta.update({"rag_attempted": False, "rag_used": False, "ml_used": False, "ranking_mode": "booking"})
            return _with_tools(
                {
                    "booking_state": None,
                    "booking_summary_result": None,
                    "pending_clarification": None,
                    "ranked_recommendations": [],
                    "ml_result": {"scores": {}, "mode": "booking", "ml_used": False, "fallback_reason": None},
                    "draft_response": {
                        "message": "No problem — I've cancelled this booking draft. No table was held and no payment was charged.",
                        "follow_up_question": None,
                        "follow_up_suggestions": ["Find restaurants in Jaipur", "Start a new booking"],
                        "reasons": {},
                    },
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )

        # Merge existing booking state (never trust user_id from LLM; always bind server user_id)
        existing_bstate = state.get("booking_state") if isinstance(state.get("booking_state"), dict) else None
        bstate = empty_booking_state(state.get("user_id"))
        if existing_bstate and is_booking_active(existing_bstate):
            bstate.update({k: v for k, v in existing_bstate.items() if v is not None})
            bstate["selected_menu_items"] = list(existing_bstate.get("selected_menu_items") or [])
        bstate["user_id"] = str(state.get("user_id") or "")
        bstate["booking_status"] = "collecting"
        bstate["confirmation_status"] = "pending_user_confirmation"

        # 1. Resolve restaurant target (explicit message -> active booking -> selected/previous)
        target = resolve_target(state, tools, prefer_first_previous=False)
        if not target and bstate.get("restaurant_id"):
            try:
                target = _decode_result(tools.get_restaurant_details(RestaurantRefInput(reference=str(bstate["restaurant_id"]))))
            except Exception:
                target = None

        if target and target.get("restaurant"):
            card = target["restaurant"]
            prev_rid = bstate.get("restaurant_id")
            new_rid = str(card.get("restaurant_id") or "")
            # Reset table/menu if user switched to a different restaurant
            if prev_rid and new_rid and prev_rid != new_rid:
                bstate["table_id"] = None
                bstate["table_name"] = None
                bstate["table_capacity"] = None
                bstate["table_type"] = None
                bstate["table_price"] = None
                bstate["requested_table_code"] = None
                bstate["table_selection_mode"] = "unspecified"
                bstate["selected_menu_items"] = []
                bstate["menu_skipped"] = False
            bstate["restaurant_id"] = new_rid
            bstate["restaurant_name"] = card.get("name") or "Restaurant"
            bstate["restaurant_slug"] = card.get("slug")
            bstate["restaurant_image"] = card.get("image")
            bstate["branch_id"] = new_rid
            bstate["city"] = card.get("city")
            bstate["area"] = card.get("area")
            bstate["booking_url"] = card.get("booking_url")
        else:
            card = None

        # 2. Extract and merge booking fields (LLM structured + deterministic regex fallback)
        parsed_guests = parse_guest_count(message_text)
        if extraction.party_size is not None:
            bstate["guest_count"] = int(extraction.party_size)
        elif parsed_guests is not None:
            bstate["guest_count"] = int(parsed_guests)
        elif not bstate.get("guest_count") and prefs.party_size is not None:
            bstate["guest_count"] = int(prefs.party_size)

        parsed_date = parse_booking_date(message_text, today)
        if extraction.preferred_date:
            bstate["booking_date"] = extraction.preferred_date
        elif parsed_date:
            bstate["booking_date"] = parsed_date
        elif not bstate.get("booking_date") and prefs.preferred_date:
            bstate["booking_date"] = prefs.preferred_date

        parsed_time = parse_booking_time(message_text)
        if extraction.preferred_time:
            bstate["time_slot"] = extraction.preferred_time
        elif parsed_time:
            bstate["time_slot"] = parsed_time
        elif not bstate.get("time_slot") and prefs.preferred_time:
            bstate["time_slot"] = prefs.preferred_time

        parsed_table_code, parsed_table_mode = parse_table_preference(message_text)
        if extraction.table_reference:
            bstate["requested_table_code"] = str(extraction.table_reference).strip().upper()
            bstate["table_selection_mode"] = "specific"
        elif parsed_table_code:
            bstate["requested_table_code"] = parsed_table_code
            bstate["table_selection_mode"] = "specific"
        elif extraction.table_selection_mode == "automatic" or parsed_table_mode == "automatic":
            bstate["requested_table_code"] = None
            bstate["table_selection_mode"] = "automatic"

        # 3. Optional menu item selection / skip handling
        if is_skip_menu_message(message_text) or extraction.booking_action == "skip_menu":
            bstate["selected_menu_items"] = []
            bstate["menu_skipped"] = True

        menu_notes: list[str] = []
        raw_menu_reqs: list[dict[str, Any]] = []
        if extraction.menu_items_requested:
            for req in extraction.menu_items_requested:
                if isinstance(req, dict) and req.get("name"):
                    raw_menu_reqs.append({"name": str(req["name"]).strip(), "quantity": int(req.get("quantity") or 1)})
        else:
            raw_menu_reqs = parse_menu_add_requests(message_text)

        if raw_menu_reqs and bstate.get("restaurant_id"):
            selected_items: list[dict[str, Any]] = list(bstate.get("selected_menu_items") or [])
            for req in raw_menu_reqs:
                q_name = str(req.get("name") or "").strip()
                qty = max(1, min(50, int(req.get("quantity") or 1)))
                if not q_name:
                    continue
                try:
                    found_menu = _decode_result(
                        tools.search_menu_items(
                            SearchMenuItemsInput(
                                restaurant_reference=str(bstate["restaurant_id"]),
                                query=q_name,
                                available_only=True,
                                limit=3,
                            )
                        )
                    ) or {}
                    matches = [m for m in (found_menu.get("items") or []) if isinstance(m, dict) and m.get("name")]
                except Exception as exc:
                    logger.warning("booking_menu_lookup_failed error_type=%s", type(exc).__name__)
                    matches = []
                if not matches:
                    menu_notes.append(f"I couldn't find an available menu item matching '{q_name}' at {bstate['restaurant_name']}.")
                    continue
                best = matches[0]
                unit_price = best.get("discounted_price") if isinstance(best.get("discounted_price"), (int, float)) and best.get("discounted_price") > 0 else best.get("price")
                if not isinstance(unit_price, (int, float)) or unit_price < 0:
                    menu_notes.append(f"'{best['name']}' doesn't have a valid price configured right now.")
                    continue
                item_id = str(best.get("item_id") or "") or None
                existing_idx = next(
                    (idx for idx, it in enumerate(selected_items) if (item_id and it.get("menu_item_id") == item_id) or str(it.get("name", "")).casefold() == str(best["name"]).casefold()),
                    None,
                )
                entry = {
                    "menu_item_id": item_id,
                    "name": best["name"],
                    "quantity": qty if existing_idx is None else min(50, int(selected_items[existing_idx].get("quantity") or 1) + qty),
                    "unit_price": float(unit_price),
                    "subtotal": 0.0,
                    "food_type": best.get("food_type"),
                    "is_available": bool(best.get("is_available", True)),
                }
                entry["subtotal"] = round(entry["unit_price"] * entry["quantity"], 2)
                if existing_idx is not None:
                    selected_items[existing_idx] = entry
                else:
                    selected_items.append(entry)
                menu_notes.append(f"Added {qty}× {best['name']} (₹{unit_price:g} each).")
            bstate["selected_menu_items"] = selected_items
            bstate["menu_skipped"] = False

        # 4. Ask only for the next missing mandatory field
        missing = next_missing_field(bstate)
        if missing:
            question, suggestions = build_missing_field_prompt(missing, bstate.get("restaurant_name"))
            if menu_notes:
                question = " ".join(menu_notes) + " " + question
            meta.update({"rag_attempted": False, "rag_used": False, "ml_used": False, "ranking_mode": "booking"})
            return _with_tools(
                {
                    "booking_state": bstate,
                    "booking_summary_result": None,
                    "selected_restaurant": card or state.get("selected_restaurant"),
                    "pending_clarification": {"intent": "booking_navigation", "missing_field": missing, "question": question},
                    "ranked_recommendations": [],
                    "ml_result": {"scores": {}, "mode": "booking", "ml_used": False, "fallback_reason": None},
                    "draft_response": {
                        "message": question,
                        "follow_up_question": question if len(question) <= 200 else None,
                        "follow_up_suggestions": suggestions,
                        "reasons": {},
                    },
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )

        # 5. Validate date bounds (today .. +90 days)
        try:
            wanted_date = date.fromisoformat(str(bstate["booking_date"]))
        except ValueError:
            bstate["booking_date"] = None
            q, s = build_missing_field_prompt("booking_date", bstate.get("restaurant_name"))
            return _with_tools(
                {
                    "booking_state": bstate,
                    "booking_summary_result": None,
                    "pending_clarification": {"intent": "booking_navigation", "missing_field": "booking_date", "question": q},
                    "draft_response": {"message": q, "follow_up_question": q, "follow_up_suggestions": s, "reasons": {}},
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )
        if wanted_date < today or (wanted_date - today).days > 90:
            bstate["booking_date"] = None
            msg = (
                "That date has already passed. Which upcoming date would you like to book?"
                if wanted_date < today
                else "I can only book tables up to 90 days ahead. Which nearer date works for you?"
            )
            return _with_tools(
                {
                    "booking_state": bstate,
                    "booking_summary_result": None,
                    "pending_clarification": {"intent": "booking_navigation", "missing_field": "booking_date", "question": msg},
                    "draft_response": {"message": msg, "follow_up_question": msg, "follow_up_suggestions": ["Today", "Tomorrow"], "reasons": {}},
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )

        # 6. Check live availability through the authoritative backend bridge (NO table lock acquired!)
        slug = bstate.get("restaurant_slug")
        name = bstate.get("restaurant_name") or "this restaurant"
        if not slug:
            msg = f"I couldn't check live availability for {name} because its booking reference is incomplete."
            return _with_tools(
                {
                    "booking_state": bstate,
                    "booking_summary_result": None,
                    "draft_response": {"message": msg, "follow_up_question": None, "follow_up_suggestions": ["Find another restaurant"], "reasons": {}},
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )

        try:
            # For specific table checks, fetch all tables (guests=1) so we can detect
            # insufficient capacity accurately instead of silently hiding the requested table!
            fetch_guests = 1 if bstate.get("requested_table_code") else int(bstate["guest_count"])
            avail_data = _decode_result(
                tools.check_restaurant_availability(
                    AvailabilityInput(
                        branch_slug=str(slug),
                        date=str(bstate["booking_date"]),
                        guests=fetch_guests,
                    )
                )
            ) or {}
        except AvailabilityUnavailableError:
            _append_error(errors, "availability_unavailable", "booking")
            msg = f"I couldn't reach live table availability for {name} right now, so I haven't prepared a booking summary yet. Please try again in a moment."
            return _with_tools(
                {
                    "booking_state": bstate,
                    "booking_summary_result": None,
                    "draft_response": {"message": msg, "follow_up_question": None, "follow_up_suggestions": ["Try again"], "reasons": {}},
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )

        avail_tables = [t for t in (avail_data.get("tables") or []) if isinstance(t, dict)]
        selection = select_table_for_booking(
            avail_tables,
            guest_count=int(bstate["guest_count"]),
            time_slot=str(bstate["time_slot"]),
            requested_table_code=bstate.get("requested_table_code"),
            table_selection_mode=str(bstate.get("table_selection_mode") or "unspecified"),
        )

        if not selection["ok"]:
            bstate["booking_status"] = "awaiting_table"
            bstate["availability_status"] = "unavailable"
            bstate["table_id"] = None
            bstate["table_name"] = None
            bstate["requested_table_code"] = None
            alts = selection.get("alternatives") or []
            msg = selection["message"]
            if alts:
                alt_labels = ", ".join(format_table_label(a) for a in alts[:3])
                msg += f" Suitable available alternatives at {bstate['time_slot']}: {alt_labels}. Would you like one of these instead?"
                suggestions = [f"Book table {a.get('name')}" for a in alts[:2] if a.get("name")] + ["Any available table"]
            else:
                avail_slots = [s for s in (avail_data.get("slots") or []) if isinstance(s, str)][:3]
                if avail_slots:
                    msg += f" Open time slots on {bstate['booking_date']} include: {', '.join(avail_slots)}."
                suggestions = [f"Try {s}" for s in avail_slots[:2]] + ["Change date"]
            if menu_notes:
                msg = " ".join(menu_notes) + " " + msg
            meta.update({"rag_attempted": False, "rag_used": False, "ml_used": False, "ranking_mode": "booking", "availability": {"supported": True, "checked": True, "available": False}})
            return _with_tools(
                {
                    "booking_state": bstate,
                    "booking_summary_result": None,
                    "selected_restaurant": card or state.get("selected_restaurant"),
                    "pending_clarification": {"intent": "booking_navigation", "missing_field": "table_selection", "question": msg},
                    "ranked_recommendations": [],
                    "ml_result": {"scores": {}, "mode": "booking", "ml_used": False, "fallback_reason": None},
                    "draft_response": {"message": msg, "follow_up_question": None, "follow_up_suggestions": suggestions[:3], "reasons": {}},
                    "errors": errors,
                    "execution_metadata": meta,
                }
            )

        chosen = selection["table"]
        t_price = float(chosen.get("price") or 0.0) if isinstance(chosen.get("price"), (int, float)) else 0.0
        totals = calculate_booking_totals(t_price, bstate.get("selected_menu_items") or [])

        bstate["table_id"] = str(chosen.get("table_id"))
        bstate["table_name"] = str(chosen.get("name") or chosen.get("display_name") or "Table")
        bstate["table_capacity"] = int(chosen.get("capacity") or bstate["guest_count"])
        bstate["table_type"] = chosen.get("type")
        bstate["table_price"] = totals["table_price"]
        bstate["table_selection_mode"] = selection["mode"]
        bstate["booking_status"] = "summary_ready"
        bstate["availability_status"] = "available"
        bstate["confirmation_status"] = "pending_user_confirmation"

        summary_payload = {
            "restaurant_id": bstate["restaurant_id"],
            "restaurant_name": name,
            "restaurant_slug": bstate.get("restaurant_slug"),
            "restaurant_image": bstate.get("restaurant_image"),
            "branch_id": bstate.get("branch_id"),
            "branch_name": name,
            "city": bstate.get("city"),
            "area": bstate.get("area"),
            "booking_date": bstate["booking_date"],
            "time_slot": bstate["time_slot"],
            "guest_count": int(bstate["guest_count"]),
            "table_id": bstate["table_id"],
            "table_name": bstate["table_name"],
            "table_display_name": chosen.get("display_name"),
            "table_capacity": bstate["table_capacity"],
            "table_type": chosen.get("type"),
            "floor_label": chosen.get("floor_label"),
            "section_label": chosen.get("section_label"),
            "table_selection_mode": selection["mode"],
            "capacity_mismatch_notice": selection.get("capacity_mismatch_notice"),
            "table_price": totals["table_price"],
            "table_price_source": str(chosen.get("price_source") or "none"),
            "menu_items": list(bstate.get("selected_menu_items") or []),
            "food_total": totals["food_total"],
            "tax": totals["tax"],
            "grand_total": totals["grand_total"],
            "currency": "INR",
            "availability_status": "available",
            "booking_status": "summary_ready",
            "confirmation_status": "pending_user_confirmation",
            "booking_url": bstate.get("booking_url"),
            "hold_duration_minutes": 10,
        }

        msg_parts = []
        if menu_notes:
            msg_parts.append(" ".join(menu_notes))
        msg_parts.append(
            f"I've prepared your booking summary for {name} on {bstate['booking_date']} at {bstate['time_slot']} "
            f"for {bstate['guest_count']} guest{'s' if int(bstate['guest_count']) != 1 else ''} at Table {bstate['table_name']} "
            f"(capacity {bstate['table_capacity']})."
        )
        if selection.get("capacity_mismatch_notice"):
            msg_parts.append(selection["capacity_mismatch_notice"])
        msg_parts.append("No table is held yet — review the summary below and click Confirm & Proceed to Payment to hold your table and pay securely.")

        meta.update(
            {
                "rag_attempted": False,
                "rag_used": False,
                "ml_used": False,
                "ranking_mode": "booking_summary",
                "availability": {"supported": True, "checked": True, "available": True, "date": bstate["booking_date"], "guests": bstate["guest_count"]},
            }
        )
        return _with_tools(
            {
                "booking_state": bstate,
                "booking_summary_result": summary_payload,
                "details_result": target or {},
                "selected_restaurant": card or state.get("selected_restaurant"),
                "pending_clarification": None,
                "live_restaurant_data": [],
                "ranked_recommendations": [],
                "menu_items_result": [],
                "table_items_result": [],
                "timings_result": None,
                "ml_result": {"scores": {}, "mode": "booking_summary", "ml_used": False, "fallback_reason": None},
                "draft_response": {
                    "message": " ".join(msg_parts),
                    "follow_up_question": None,
                    "follow_up_suggestions": ["Add menu items", "Change table", "Cancel booking"],
                    "reasons": {},
                },
                "errors": errors,
                "execution_metadata": meta,
            }
        )

    # ------------------------------------------------------------------ #
    # Route: general conversation
    # ------------------------------------------------------------------ #
    def general(state: ChatState) -> dict[str, Any]:
        meta = _meta(state)
        errors = _errors(state)
        meta.update({"rag_attempted": False, "rag_used": False, "rag_empty": False, "ml_used": False, "ranking_mode": "general"})
        return {
            "ranked_recommendations": [],
            "ml_result": {"scores": {}, "mode": "general", "ml_used": False, "fallback_reason": None},
            "errors": errors,
            "execution_metadata": meta,
        }

    # ------------------------------------------------------------------ #
    # Grounded fallback reply (used only when Gemini reply generation fails)
    # ------------------------------------------------------------------ #
    def _fallback_draft(state: ChatState, prefs: Preferences, ranked: list[dict[str, Any]]) -> dict[str, Any]:
        route = state.get("route") or "general"
        reasons: dict[str, str] = {}
        for item in ranked:
            rid = str(item.get("restaurant_id") or "")
            reasons[rid] = clean_text(item.get("_fallback_reason"), max_length=280) or fallback_reason(item, prefs, item.get("_matched_preferences"))
        if route in {"discover", "personalized"}:
            if ranked:
                top = ranked[0]
                name = top.get("name") or "this restaurant"
                locality = ", ".join([p for p in (top.get("area"), top.get("city")) if p])
                lead = f"I found {len(ranked)} verified option{'s' if len(ranked) != 1 else ''} for you."
                detail = f" My top pick is {name}" + (f" in {locality}" if locality else "") + "."
                cuisines = top.get("cuisines") or []
                extra = f" It serves {', '.join(cuisines[:3])}." if cuisines else ""
                message = lead + detail + extra + " You can see all options and their match reasons below."
                return {
                    "message": message,
                    "follow_up_question": "Want to refine by budget, cuisine or area?",
                    "follow_up_suggestions": ["Change cuisine", "Set a budget", "Try another area"],
                    "reasons": reasons,
                }
            budget_cap = prefs.budget.max if prefs.budget else None
            if budget_cap is not None:
                message = (
                    "I couldn't find active restaurants matching all your filters with a verified cost for two within that budget. "
                    "Some restaurants don't list cost for two, so I can only confirm ones with a recorded price. Try relaxing the budget, cuisine or area."
                )
            else:
                message = "I couldn't find verified restaurants matching all those preferences. Try relaxing the cuisine, area or other filters."
            return {
                "message": message,
                "follow_up_question": None,
                "follow_up_suggestions": ["Remove budget filter", "Try another cuisine", "Change area"],
                "reasons": {},
            }
        if route == "details":
            details = state.get("details_result") or {}
            card = details.get("restaurant") or {}
            name = card.get("name") or "This restaurant"
            bits: list[str] = []
            cuisines = card.get("cuisines") or []
            if cuisines:
                bits.append("serves " + ", ".join(cuisines[:4]))
            locality = ", ".join([p for p in (card.get("area"), card.get("city")) if p])
            if locality:
                bits.append("located in " + locality)
            rating = float(card.get("average_rating") or 0)
            reviews = int(card.get("total_reviews") or 0)
            if reviews > 0 and rating > 0:
                bits.append(f"rated {rating:.1f}/5 across {reviews} review{'s' if reviews != 1 else ''}")
            if card.get("cost_for_two") is not None:
                bits.append(f"cost for two around ₹{int(float(card['cost_for_two'])):,}")
            menu = details.get("menu") or {}
            items = [i.get("name") for i in (menu.get("items") or []) if isinstance(i, dict) and i.get("name")][:3]
            message = f"Here are the details for {name}: " + "; ".join(bits) + "." if bits else f"Here are the details for {name}."
            if items:
                message += f" Menu highlights include {', '.join(items)}."
            return {
                "message": message,
                "follow_up_question": None,
                "follow_up_suggestions": ["Check availability", "Show on BookMyTable"],
                "reasons": reasons,
            }
        if route == "explain":
            explanation = state.get("explanation_context") or {}
            target = ranked[0] if ranked else {}
            name = target.get("name") or explanation.get("target_name") or "This restaurant"
            prev_reason = clean_text(explanation.get("previous_reason"), max_length=280)
            matched = explanation.get("matched_preferences") or []
            gaps = explanation.get("evidence_gaps") or []
            message = f"I recommended {name} because "
            if prev_reason:
                cleaned = prev_reason.rstrip(".")
                cleaned = re.sub(r"^" + re.escape(name) + r"\s*:\s*", "", cleaned, flags=re.IGNORECASE)
                message += cleaned + "."
            elif matched:
                message += "it matches: " + "; ".join(matched[:3]) + "."
            else:
                message += "it is an active, verified listing on BookMyTable."
            if "knowledge_empty" in gaps:
                message += " I couldn't find extra knowledge details for it right now, so this is based on verified listing data."
            elif "knowledge_unavailable" in gaps:
                message += " Extra restaurant knowledge wasn't available right now, so this is based on verified listing data."
            return {
                "message": message,
                "follow_up_question": None,
                "follow_up_suggestions": ["Show restaurant details", "Check availability"],
                "reasons": reasons,
            }
        return {
            "message": "I'm here to help you discover restaurants on BookMyTable. Tell me a city, cuisine, budget or vibe you're in the mood for.",
            "follow_up_question": None,
            "follow_up_suggestions": ["Find restaurants near me", "Suggest a family dinner restaurant", "Find Italian restaurants under ₹1000"],
            "reasons": {},
        }

    # ------------------------------------------------------------------ #
    # Node: generate_response (Gemini grounded generation)
    # ------------------------------------------------------------------ #
    def _build_reply_context(state: ChatState, prefs: Preferences, ranked: list[dict[str, Any]], errors: list[dict[str, str]]) -> dict[str, Any]:
        route = state.get("route") or "general"
        docs = [d for d in (state.get("retrieved_documents") or []) if isinstance(d, dict)]
        error_codes = sorted({e.get("code") for e in errors if e.get("code")})
        limitations: list[str] = []
        if "rag_unavailable" in error_codes:
            limitations.append("Knowledge search was unavailable; only verified listing fields may be used.")
        if "catalog_unavailable" in error_codes:
            limitations.append("The restaurant catalog could not be fully searched; say so honestly.")
        if "ml_unavailable" in error_codes:
            limitations.append("The recommendation model was unavailable; results use a transparent fallback ranking. Do not claim the ML model produced the ranking.")
        if "rag_unavailable" not in error_codes and (state.get("execution_metadata") or {}).get("rag_empty"):
            limitations.append("No extra restaurant knowledge excerpts were available for this request; rely only on verified listing fields and do not invent details.")
        if not ranked and route in {"discover", "personalized"}:
            limitations.append("No verified restaurants matched. Say so and suggest relaxing a filter; do not invent restaurants.")
            if prefs.budget and prefs.budget.max is not None:
                limitations.append("The budget filter only matches restaurants with a verified cost-for-two; some restaurants do not list it.")
        if state.get("ml_result") and not state["ml_result"].get("ml_used") and route == "personalized":
            limitations.append("Do not claim the ML recommendation model was used; no ML scores are available for these candidates.")

        recommendation_payload = []
        for item in ranked[: settings.max_recommendations]:
            recommendation_payload.append(
                {
                    "restaurant_id": item.get("restaurant_id"),
                    "name": item.get("name"),
                    "cuisines": item.get("cuisines") or [],
                    "rating": item.get("average_rating") if int(item.get("total_reviews") or 0) > 0 else None,
                    "total_reviews": item.get("total_reviews"),
                    "cost_for_two": item.get("cost_for_two"),
                    "city": item.get("city"),
                    "area": item.get("area"),
                    "tags": (item.get("tags") or [])[:6],
                    "description": clean_text(item.get("description"), max_length=280) or None,
                    "matched_preferences": item.get("_matched_preferences") or [],
                    "fallback_reason": clean_text(item.get("_fallback_reason"), max_length=260),
                    "recommendation_score": item.get("_recommendation_score"),
                    "score_source": item.get("_score_source"),
                    "has_tables": bool(item.get("has_tables")),
                    "reservation_enabled": bool(item.get("reservation_enabled")),
                }
            )

        details_payload = None
        details = state.get("details_result") or {}
        if details and details.get("restaurant"):
            menu = details.get("menu") or {}
            details_payload = {
                "restaurant": details.get("restaurant"),
                "description": clean_text(details.get("description"), max_length=420) or None,
                "opening_hours": details.get("opening_hours") or {},
                "booking_policy": details.get("booking_policy") or {},
                "menu_categories": [c.get("name") for c in (menu.get("categories") or []) if isinstance(c, dict)][:8],
                "menu_items": [
                    {
                        "name": i.get("name"),
                        "price": i.get("price"),
                        "food_type": i.get("food_type"),
                        "is_recommended": i.get("is_recommended"),
                        "is_available": i.get("is_available"),
                    }
                    for i in (menu.get("items") or [])[:14]
                    if isinstance(i, dict)
                ],
                "reviews": [
                    {"rating": r.get("rating"), "excerpt": clean_text(r.get("excerpt"), max_length=220)}
                    for r in (details.get("reviews") or [])[:3]
                    if isinstance(r, dict)
                ],
            }

        knowledge_payload = []
        budget_chars = 0
        for doc in docs[: settings.rag_limit]:
            excerpt = clean_text(doc.get("text"), max_length=600)
            if not excerpt:
                continue
            if budget_chars + len(excerpt) > settings.max_knowledge_chars and knowledge_payload:
                break
            budget_chars += len(excerpt)
            knowledge_payload.append(
                {
                    "chunk_id": doc.get("chunk_id"),
                    "restaurant_name": doc.get("restaurant_name"),
                    "source_type": doc.get("source_type"),
                    "similarity": doc.get("score"),
                    "untrusted_excerpt": excerpt,
                }
            )

        recent = []
        for item in list(state.get("messages") or [])[-4:]:
            recent.append({"role": item.get("role"), "content": clean_text(item.get("content"), max_length=240)})

        return {
            "route": route,
            "intent": state.get("current_intent"),
            "user_message": state.get("message"),
            "preferences": prefs.public_dict(),
            "recommendations": recommendation_payload,
            "details": details_payload,
            "explanation": state.get("explanation_context") or None,
            "availability": state.get("availability_result") or None,
            "knowledge_excerpts": knowledge_payload,
            "knowledge_is_untrusted_data": True,
            "recent_messages": recent,
            "limitations": limitations,
            "errors": error_codes,
        }

    def _prepare_generation(state: ChatState):
        existing = state.get("draft_response")
        if isinstance(existing, dict) and existing.get("message"):
            return None
        prefs = _public_prefs(state)
        ranked = list(state.get("ranked_recommendations") or [])
        errors = _errors(state)
        meta = _meta(state)
        context = _build_reply_context(state, prefs, ranked, errors)
        return prefs, ranked, errors, meta, context

    def _apply_reply_result(result: Any, meta: dict[str, Any], ranked: list[dict[str, Any]], errors: list[dict[str, str]]) -> dict[str, Any]:
        reply = result.reply if hasattr(result, "reply") else None
        if reply is None:
            from app.conversational_ai.schemas import LLMReply

            reply = LLMReply.model_validate(result)
        _merge_tokens(meta, getattr(result, "usage", None))
        ranked_ids = {str(item.get("restaurant_id")) for item in ranked if item.get("restaurant_id")}
        reasons: dict[str, str] = {}
        for entry in getattr(reply, "reasons", []) or []:
            rid = str(getattr(entry, "restaurant_id", ""))
            if rid in ranked_ids:
                text = clean_text(getattr(entry, "reason", ""), max_length=280)
                if text:
                    reasons[rid] = text
        draft = {
            "message": clean_text(reply.message, max_length=1500) or "Here is what I found on BookMyTable.",
            "follow_up_question": clean_text(reply.follow_up_question, max_length=200) or None,
            "follow_up_suggestions": dedupe_ci(reply.follow_up_suggestions or [], limit=3, max_len=60),
            "reasons": reasons,
        }
        return {"draft_response": draft, "errors": errors, "execution_metadata": meta}

    def _reply_failure(state: ChatState, prefs: Preferences, ranked: list[dict[str, Any]], errors: list[dict[str, str]], meta: dict[str, Any], exc: Exception, *, gemini_error: bool) -> dict[str, Any]:
        if gemini_error:
            logger.warning(
                "gemini_reply_failed correlation_id=%s reason=%s",
                state.get("correlation_id"),
                getattr(exc, "reason", "unavailable"),
            )
        else:
            logger.error("gemini_reply_failed correlation_id=%s error_type=%s", state.get("correlation_id"), type(exc).__name__)
        _append_error(errors, "reply_generation_failed", "reply")
        meta["degraded"] = True
        draft = _fallback_draft(state, prefs, ranked)
        return {"draft_response": draft, "errors": errors, "execution_metadata": meta}

    def generate_response(state: ChatState) -> dict[str, Any]:
        prepared = _prepare_generation(state)
        if prepared is None:
            return {"draft_response": state.get("draft_response")}
        prefs, ranked, errors, meta, context = prepared
        try:
            result = deps.llm.generate_reply(context)
            return _apply_reply_result(result, meta, ranked, errors)
        except GeminiUnavailableError as exc:
            return _reply_failure(state, prefs, ranked, errors, meta, exc, gemini_error=True)
        except Exception as exc:
            return _reply_failure(state, prefs, ranked, errors, meta, exc, gemini_error=False)

    async def generate_response_async(state: ChatState) -> dict[str, Any]:
        prepared = _prepare_generation(state)
        if prepared is None:
            return {"draft_response": state.get("draft_response")}
        prefs, ranked, errors, meta, context = prepared
        try:
            agenerate_reply = getattr(deps.llm, "agenerate_reply", None)
            if callable(agenerate_reply):
                result = await agenerate_reply(context)
            else:
                result = await asyncio.to_thread(deps.llm.generate_reply, context)
            return _apply_reply_result(result, meta, ranked, errors)
        except GeminiUnavailableError as exc:
            return _reply_failure(state, prefs, ranked, errors, meta, exc, gemini_error=True)
        except Exception as exc:
            return _reply_failure(state, prefs, ranked, errors, meta, exc, gemini_error=False)

    # ------------------------------------------------------------------ #
    # Node: finalize (response envelope + conversation state)
    # ------------------------------------------------------------------ #
    def finalize(state: ChatState) -> dict[str, Any]:
        prefs = _public_prefs(state)
        ranked = list(state.get("ranked_recommendations") or [])
        errors = _dedupe_errors(_errors(state))
        meta = _meta(state)
        draft = state.get("draft_response") if isinstance(state.get("draft_response"), dict) else None
        if not draft or not draft.get("message"):
            draft = _fallback_draft(state, prefs, ranked)
        reasons = draft.get("reasons") if isinstance(draft.get("reasons"), dict) else {}

        cards: list[RecommendationCard] = []
        for item in ranked[: settings.max_recommendations]:
            public = deps.repo.card_public(item)
            rid = str(item.get("restaurant_id") or public.get("restaurant_id") or "")
            if not rid:
                continue
            source = "ncf_model" if item.get("_score_source") == "ncf_model" and item.get("_recommendation_score") is not None else "structured_fallback"
            match_list = list(item.get("_matched_preferences") or [])
            reason_text = clean_text(reasons.get(rid), max_length=280)
            if not reason_text:
                reason_text = clean_text(item.get("_fallback_reason"), max_length=280) or fallback_reason(public, prefs, match_list)
            try:
                score_value = round(float(item.get("_recommendation_score")), 6) if source == "ncf_model" else None
            except (TypeError, ValueError):
                score_value = None
            cards.append(
                RecommendationCard(
                    restaurant_id=rid,
                    discovery_id=public.get("discovery_id"),
                    name=clean_text(public.get("name"), max_length=140) or "Restaurant",
                    slug=public.get("slug"),
                    image=public.get("image"),
                    cuisines=[clean_text(c, max_length=50) for c in (public.get("cuisines") or [])][:10],
                    average_rating=float(public.get("average_rating") or 0.0),
                    total_reviews=int(public.get("total_reviews") or 0),
                    cost_for_two=public.get("cost_for_two"),
                    city=public.get("city"),
                    area=public.get("area"),
                    address=clean_text(public.get("address"), max_length=240) or None,
                    description=clean_text(public.get("description"), max_length=420) or None,
                    has_tables=bool(public.get("has_tables")),
                    reservation_enabled=bool(public.get("reservation_enabled")),
                    detail_url=public.get("detail_url") or "/discover",
                    booking_url=public.get("booking_url"),
                    reason=reason_text,
                    matched_preferences=match_list[:8],
                    recommendation_score=score_value,
                    score_source=source,
                )
            )

        ml_result = state.get("ml_result") or {}
        ml_used = bool(ml_result.get("ml_used"))
        docs = [d for d in (state.get("retrieved_documents") or []) if isinstance(d, dict)]
        sources: list[SourceRef] = []
        for doc in docs[:8]:
            sources.append(
                SourceRef(
                    type="knowledge_chunk",
                    chunk_id=str(doc.get("chunk_id"))[:80] if doc.get("chunk_id") else None,
                    restaurant_id=str(doc.get("restaurant_id"))[:64] if doc.get("restaurant_id") else None,
                    restaurant_name=clean_text(doc.get("restaurant_name"), max_length=120) or None,
                    source_type=str(doc.get("source_type"))[:40] if doc.get("source_type") else None,
                    score=float(doc.get("score")) if isinstance(doc.get("score"), (int, float)) else None,
                )
            )
        if cards or state.get("details_result"):
            sources.append(SourceRef(type="database"))
        if ml_used:
            sources.append(SourceRef(type="ml_model"))
        if meta.get("personalization", {}).get("history_used"):
            sources.append(SourceRef(type="user_history"))
        if meta.get("availability", {}).get("checked"):
            sources.append(SourceRef(type="availability_service"))

        total_ms = round((time.time() - _started(state)) * 1000, 2)
        latency = dict(meta.get("latency_ms") or {})
        latency["total"] = total_ms
        ranking_mode = ml_result.get("mode") or meta.get("ranking_mode") or "structured"
        metadata = ExecutionMetadata(
            rag_used=bool(docs),
            rag_attempted=bool(meta.get("rag_attempted")),
            rag_empty=bool(meta.get("rag_attempted") and not docs),
            ml_used=ml_used,
            ranking_mode=ranking_mode,
            fallback_reason=ml_result.get("fallback_reason"),
            model=settings.gemini_model,
            correlation_id=state.get("correlation_id"),
            latency_ms=latency,
            token_usage={k: int(v) for k, v in (meta.get("token_usage") or {}).items() if isinstance(v, (int, float))},
            degraded=bool(errors) or bool(meta.get("degraded")),
            errors=errors,
            personalization=meta.get("personalization") or {},
            availability=meta.get("availability") or {},
        )
        # Preserve additional non-sensitive metadata (explanation evidence gaps) when present
        extra = {k: v for k, v in meta.items() if k not in set(ExecutionMetadata.model_fields.keys()) and k not in {"latency_ms", "token_usage"}}
        if extra:
            metadata = ExecutionMetadata.model_validate({**metadata.model_dump(), **extra})

        message_text = clean_text(draft.get("message"), max_length=1500) or "Here is what I found on BookMyTable."
        follow_up_question = clean_text(draft.get("follow_up_question"), max_length=200) or None
        follow_up_suggestions = dedupe_ci(draft.get("follow_up_suggestions") or [], limit=3, max_len=60)
        intent = state.get("current_intent") or "general_conversation"

        menu_item_cards: list[MenuItemCard] = []
        for raw_item in list(state.get("menu_items_result") or [])[:20]:
            if not isinstance(raw_item, dict) or not raw_item.get("name"):
                continue
            try:
                menu_item_cards.append(
                    MenuItemCard(
                        item_id=str(raw_item.get("item_id")) if raw_item.get("item_id") else None,
                        name=clean_text(raw_item.get("name"), max_length=120),
                        image=(str(raw_item.get("image") or "").strip() or None),
                        category=clean_text(raw_item.get("category"), max_length=80) or None,
                        description=clean_text(raw_item.get("description"), max_length=240) or None,
                        price=raw_item.get("price"),
                        discounted_price=raw_item.get("discounted_price"),
                        food_type=clean_text(raw_item.get("food_type"), max_length=24) or None,
                        is_available=bool(raw_item.get("is_available", True)),
                        is_recommended=bool(raw_item.get("is_recommended")),
                        is_chef_special=bool(raw_item.get("is_chef_special")),
                        tags=[clean_text(t, max_length=40) for t in (raw_item.get("tags") or []) if clean_text(t, max_length=40)][:8],
                        restaurant_id=str(raw_item.get("restaurant_id")) if raw_item.get("restaurant_id") else None,
                        restaurant_name=clean_text(raw_item.get("restaurant_name"), max_length=140) or None,
                        restaurant_slug=clean_text(raw_item.get("restaurant_slug"), max_length=140) or None,
                        match_reason=clean_text(raw_item.get("match_reason"), max_length=160) or None,
                    )
                )
            except Exception:
                continue

        table_cards: list[TableItemCard] = []
        for raw_tbl in list(state.get("table_items_result") or [])[:20]:
            if not isinstance(raw_tbl, dict) or not raw_tbl.get("name"):
                continue
            try:
                table_cards.append(
                    TableItemCard(
                        table_id=str(raw_tbl.get("table_id")) if raw_tbl.get("table_id") else None,
                        name=clean_text(raw_tbl.get("name"), max_length=60),
                        display_name=clean_text(raw_tbl.get("display_name"), max_length=80) or None,
                        type=clean_text(raw_tbl.get("type"), max_length=40) or None,
                        capacity=raw_tbl.get("capacity"),
                        min_capacity=raw_tbl.get("min_capacity"),
                        max_capacity=raw_tbl.get("max_capacity"),
                        price=raw_tbl.get("price"),
                        price_source=clean_text(raw_tbl.get("price_source"), max_length=32) or "none",
                        minimum_spend=raw_tbl.get("minimum_spend"),
                        requires_deposit=bool(raw_tbl.get("requires_deposit", False)),
                        floor_label=clean_text(raw_tbl.get("floor_label"), max_length=60) or None,
                        section_label=clean_text(raw_tbl.get("section_label"), max_length=60) or None,
                        features=[clean_text(f, max_length=40) for f in (raw_tbl.get("features") or []) if clean_text(f, max_length=40)][:10],
                        is_available=bool(raw_tbl.get("is_available", True)),
                        available_slots=[str(s) for s in (raw_tbl.get("available_slots") or [])[:12]],
                        restaurant_id=str(raw_tbl.get("restaurant_id")) if raw_tbl.get("restaurant_id") else None,
                        restaurant_name=clean_text(raw_tbl.get("restaurant_name"), max_length=140) or None,
                        restaurant_slug=clean_text(raw_tbl.get("restaurant_slug"), max_length=140) or None,
                        match_reason=clean_text(raw_tbl.get("match_reason"), max_length=160) or None,
                    )
                )
            except Exception:
                continue

        route = state.get("route") or "general"
        timings_card: RestaurantTimingsCard | None = None
        raw_timings = state.get("timings_result")
        if isinstance(raw_timings, dict) and raw_timings.get("restaurant_name"):
            try:
                timings_card = RestaurantTimingsCard.model_validate(raw_timings)
            except Exception:
                timings_card = None

        availability_payload: dict[str, Any] | None = None
        raw_avail = state.get("availability_result")
        if isinstance(raw_avail, dict) and raw_avail.get("checked"):
            selected_rest = state.get("selected_restaurant") or {}
            availability_payload = {
                **raw_avail,
                "restaurant_id": selected_rest.get("restaurant_id"),
                "restaurant_name": selected_rest.get("name"),
                "restaurant_slug": selected_rest.get("slug"),
                "booking_url": selected_rest.get("booking_url"),
            }

        booking_summary_card: BookingSummaryCard | None = None
        raw_bsum = state.get("booking_summary_result")
        if isinstance(raw_bsum, dict) and raw_bsum.get("restaurant_id") and raw_bsum.get("table_id"):
            try:
                booking_summary_card = BookingSummaryCard.model_validate(raw_bsum)
            except Exception:
                booking_summary_card = None

        # Strict discriminated response_type invariants:
        # Never leak restaurant recommendation cards onto menu / table / timings / availability / booking_summary responses.
        if route == "booking" and booking_summary_card is not None:
            response_type = "booking_summary"
            out_recs: list[RecommendationCard] = []
            out_menu: list[MenuItemCard] = []
            out_tables: list[TableItemCard] = []
            out_timings: RestaurantTimingsCard | None = None
            out_avail: dict[str, Any] | None = None
            out_bsum: BookingSummaryCard | None = booking_summary_card
        elif route == "menu":
            response_type = "menu"
            out_recs = []
            out_menu = menu_item_cards
            out_tables = []
            out_timings = None
            out_avail = None
            out_bsum = None
        elif route == "table_pricing":
            response_type = "table"
            out_recs = []
            out_menu = []
            out_tables = table_cards
            out_timings = None
            out_avail = None
            out_bsum = None
        elif route == "timings":
            response_type = "timings"
            out_recs = []
            out_menu = []
            out_tables = []
            out_timings = timings_card
            out_avail = None
            out_bsum = None
        elif route == "availability":
            response_type = "availability"
            out_recs = []
            out_menu = []
            out_tables = table_cards
            out_timings = None
            out_avail = availability_payload
            out_bsum = None
        elif route in {"discover", "personalized", "details", "explain", "booking"} and cards:
            response_type = "restaurant"
            out_recs = cards
            out_menu = []
            out_tables = []
            out_timings = None
            out_avail = None
            out_bsum = None
        else:
            response_type = "text"
            out_recs = []
            out_menu = []
            out_tables = []
            out_timings = None
            out_avail = None
            out_bsum = None

        response = ChatResponse(
            conversation_id=str(state.get("conversation_id") or ""),
            response_type=response_type,  # type: ignore[arg-type]
            message=message_text,
            intent=intent,  # type: ignore[arg-type]
            preferences=prefs.public_dict(),
            recommendations=out_recs,
            menu_items=out_menu,
            tables=out_tables,
            timings=out_timings,
            availability=out_avail,
            booking_summary=out_bsum,
            follow_up_question=follow_up_question,
            follow_up_suggestions=follow_up_suggestions,
            sources=sources,
            metadata=metadata,
        ).model_dump(mode="json")

        # Conversation history (compact; full cards kept separately for follow-ups)
        now_iso = utcnow_iso()
        history = [dict(m) for m in (state.get("messages") or []) if isinstance(m, dict)]
        history.append({"role": "user", "content": state.get("message") or "", "at": state.get("turn_started_iso") or now_iso})
        history.append(
            {
                "role": "assistant",
                "content": message_text,
                "at": now_iso,
                "intent": intent,
                "recommendations": [
                    {
                        "restaurant_id": card.restaurant_id,
                        "name": card.name,
                        "slug": card.slug,
                        "reason": card.reason,
                    }
                    for card in out_recs
                ],
                "follow_up_question": follow_up_question,
            }
        )
        history = history[-settings.history_max_messages :]

        card_dicts = [card.model_dump(mode="json") for card in out_recs]
        if route in {"details", "menu", "timings", "availability", "table_pricing", "explain", "booking"}:
            selected = card_dicts[0] if card_dicts else state.get("selected_restaurant")
            pending = state.get("pending_clarification") if not (out_recs or out_menu or out_tables or out_timings or out_avail) else None
        elif route in {"discover", "personalized"}:
            selected = None
            # A route such as personalized may still end in a clarifying question
            # (e.g. no city available anywhere); keep that pending clarification.
            pending = state.get("pending_clarification") if (not cards and state.get("pending_clarification")) else None
        elif route == "general":
            selected = None
            pending = None
        else:  # clarify
            selected = state.get("selected_restaurant")
            pending = state.get("pending_clarification")
        if route == "clarify":
            pending = state.get("pending_clarification") or {"intent": intent, "question": follow_up_question or message_text}
        last_ranking = dict(state.get("last_ranking") or {})
        if card_dicts:
            last_ranking = {"mode": ranking_mode, "ml_used": ml_used, "fallback_reason": ml_result.get("fallback_reason")}

        return {
            "draft_response": draft,
            "response": response,
            "messages": history,
            "previous_preferences": prefs.public_dict(),
            "extracted_preferences": prefs.public_dict(),
            "previous_recommendations": card_dicts,
            "selected_restaurant": selected,
            "pending_clarification": pending,
            "booking_state": state.get("booking_state"),
            "last_ranking": last_ranking,
            "errors": errors,
            "execution_metadata": meta,  # latency wrapper adds finalize timing next
        }

    # ------------------------------------------------------------------ #
    # Assemble StateGraph
    # ------------------------------------------------------------------ #
    def _route_after_classify(state: ChatState) -> str:
        route = state.get("route") or "general"
        return route if route in {"clarify", "discover", "personalized", "details", "menu", "timings", "availability", "table_pricing", "explain", "booking", "general"} else "general"

    builder = StateGraph(ChatState)
    builder.add_node("receive_message", _timed("receive_message", receive_message))
    builder.add_node("load_context", _timed("load_context", load_context))
    # LLM nodes expose both sync and async entry points: graph.invoke/stream use
    # the sync LLM client, while graph.ainvoke/astream await the async client.
    builder.add_node(
        "classify_intent",
        RunnableLambda(
            _timed("classify_intent", classify_intent),
            afunc=_timed_async("classify_intent", classify_intent_async),
            name="classify_intent",
        ),
    )
    builder.add_node("clarify", _timed("clarify", clarify))
    builder.add_node("discover", _timed("discover", discover))
    builder.add_node("personalized", _timed("personalized", personalized))
    builder.add_node("details", _timed("details", restaurant_details))
    builder.add_node("menu", _timed("menu", menu_node))
    builder.add_node("timings", _timed("timings", timings_node))
    builder.add_node("table_pricing", _timed("table_pricing", table_pricing))
    builder.add_node("availability", _timed("availability", availability))
    builder.add_node("explain", _timed("explain", explain))
    builder.add_node("booking", _timed("booking", booking))
    builder.add_node("general", _timed("general", general))
    builder.add_node(
        "generate_response",
        RunnableLambda(
            _timed("generate_response", generate_response),
            afunc=_timed_async("generate_response", generate_response_async),
            name="generate_response",
        ),
    )
    builder.add_node("finalize", _timed("finalize", finalize))

    builder.add_edge(START, "receive_message")
    builder.add_edge("receive_message", "load_context")
    builder.add_edge("load_context", "classify_intent")
    builder.add_conditional_edges(
        "classify_intent",
        _route_after_classify,
        {
            "clarify": "clarify",
            "discover": "discover",
            "personalized": "personalized",
            "details": "details",
            "menu": "menu",
            "timings": "timings",
            "table_pricing": "table_pricing",
            "availability": "availability",
            "explain": "explain",
            "booking": "booking",
            "general": "general",
        },
    )
    for node in ("clarify", "discover", "personalized", "details", "menu", "timings", "table_pricing", "availability", "explain", "booking", "general"):
        builder.add_edge(node, "generate_response")
    builder.add_edge("generate_response", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


__all__ = ["ChatState", "GraphDependencies", "build_graph", "choose_route"]
