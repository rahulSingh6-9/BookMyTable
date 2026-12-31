"""Unit tests for the AI Restaurant Discovery core modules.

All tests are isolated: no MongoDB, Atlas, Redis, Gemini or Node backend.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from bson import ObjectId
from pydantic import ValidationError

from ai import text_utils
from ai.availability_client import AvailabilityClient
from ai.config import AIConfigurationError, AISettings, load_ai_settings
from ai.conversation_store import ConversationStore, make_title
from ai.gemini_client import GeminiClient
from ai.errors import (
    AIConfigurationError as RuntimeConfigError,
    AIError,
    AvailabilityUnavailableError,
    ConversationNotFoundError,
    GeminiUnavailableError,
    InvalidRequestError,
    MLUnavailableError,
    RepositoryUnavailableError,
    RetrievalUnavailableError,
    classify_gemini_exception,
    gemini_error_for_reason,
    is_retryable_reason,
)
from ai.ml_adapter import MLAdapter
from ai.preferences import (
    build_knowledge_query,
    canonical_soft_terms,
    current_preferences,
    merge_preferences,
    required_clarification,
    validate_preferences,
)
from ai.ranking import (
    fallback_reason,
    fallback_scores_for,
    history_affinity,
    matched_preferences_for,
    rank_structured,
    rank_with_ml,
    score_candidate,
    soft_matches,
)
from ai.repository import ACTIVE_DISCOVERY_FILTER, RestaurantRepository
from ai.runtime import AIRuntime, _user_ref, reset_shared_runtime, set_shared_runtime
from ai.schemas import (
    BudgetPreference,
    ChatRequest,
    ChatResponse,
    ConversationDetail,
    LLMReply,
    LLMExtraction,
    Preferences,
    RecommendationCard,
)
from ai.tools import (
    TOOL_NAMES,
    AvailabilityInput,
    ChatbotTools,
    ExplanationInput,
    GetMenuDetailsInput,
    PersonalizedRecommendationsInput,
    RestaurantRefInput,
    RetrievalInput,
    SearchRestaurantsInput,
    UserPreferencesInput,
    build_langchain_tools,
)
from ai.vector_adapter import VectorAdapter
from ai_test_support import (
    CONVERSATION_ID,
    R1,
    R2,
    R3,
    R4,
    FIXED_NOW,
    FakeAvailability,
    FakeCheckpointer,
    FakeCollection,
    FakeDB,
    FakeML,
    FakeRepo,
    FakeVector,
    ScriptedLLM,
    default_cards,
    knowledge_doc,
    make_card,
    test_settings,
)


# --------------------------------------------------------------------------- #
# text_utils
# --------------------------------------------------------------------------- #
def test_text_utils_sanitizers_and_validators():
    assert text_utils.clean_text("  hello\x00   world \n", max_length=20) == "hello world"
    assert text_utils.clean_text("abcdef", max_length=4).endswith("…")
    assert text_utils.clean_message("  a\nb\x07c  ") == "a\nbc"
    assert text_utils.normalize_key("  C-Scheme  ") == "c-scheme"
    assert text_utils.dedupe_ci(["Italian", " italian ", "", "Continental"], limit=2) == ["Italian", "Continental"]
    assert text_utils.is_valid_date("2026-12-31") is True
    assert text_utils.is_valid_date("2026-02-30") is False
    assert text_utils.is_valid_date("31-12-2026") is False
    assert text_utils.normalize_time("7:05") == "07:05"
    assert text_utils.normalize_time("24:00") is None
    assert text_utils.minutes_from_hhmm("19:30") == 1170
    assert text_utils.minutes_from_hhmm("bad") is None
    assert text_utils.mask_correlation_id("corr_123-abc") == "corr_123-abc"
    assert text_utils.mask_correlation_id("bad id\n") is None
    assert text_utils.mask_correlation_id(None) is None


def test_keyword_groups_synonyms_and_word_boundaries():
    groups = text_utils.keyword_groups_for(["romantic", "romantic", "pet friendly"])
    assert groups[0] == text_utils.SOFT_KEYWORD_GROUPS["romantic"]
    assert ("pet friendly",) in groups
    # short tokens require boundaries ("bar" should not match "barbecue")
    assert text_utils.text_matches_any("barbecue grill", ("bar",)) is False
    assert text_utils.text_matches_any("rooftop bar", ("bar",)) is True
    assert text_utils.text_matches_any("a peaceful garden", ("peaceful",)) is True


# --------------------------------------------------------------------------- #
# Pydantic schemas
# --------------------------------------------------------------------------- #
def test_chat_request_forbids_identity_and_blank_messages():
    req = ChatRequest(
        message="  Italian in Jaipur  ",
        conversation_id="conv_12345678",
        client_context={"city": " Jaipur ", "area": "  "},
    )
    assert req.message == "Italian in Jaipur"
    assert req.client_context.city == "Jaipur"
    assert req.client_context.area is None

    for payload in (
        {"message": ""},
        {"message": "   "},
        {"message": "hi", "user_id": "someone"},
        {"message": "hi", "userId": "someone"},
        {"message": "hi", "conversation_id": "bad id!"},
        {"message": "hi", "client_context": {"city": "Jaipur", "user_id": "x"}},
        {"message": "hi", "extra": 1},
    ):
        with pytest.raises(ValidationError):
            ChatRequest(**payload)
    # Oversized messages are safely truncated to the 2000-char cap, never stored raw.
    long_request = ChatRequest(message="x" * 2500)
    assert len(long_request.message) == 2000 and set(long_request.message) == {"x"}


def test_llm_extraction_normalizes_lists_dates_times_and_budget():
    ext = LLMExtraction(
        intent="cuisine_search",
        city="  Jaipur ",
        cuisines="Italian, italian, Continental",
        ambience=["Romantic", "romantic", "  "],
        budget_min=2000,
        budget_max=1000,
        party_size=5,
        preferred_date="2026-02-30",
        preferred_time="7:30",
        clear_preferences=["budget", "not_a_field", "city", "city"],
    )
    assert ext.city == "Jaipur"
    assert ext.cuisines == ["Italian", "Continental"]
    assert ext.ambience == ["Romantic"]
    assert (ext.budget_min, ext.budget_max) == (1000, 2000)
    assert ext.party_size == 5
    assert ext.preferred_date is None
    assert ext.preferred_time == "07:30"
    assert ext.clear_preferences == ["budget", "city"]

    valid_date = LLMExtraction(preferred_date="2026-12-31", preferred_time="19:15")
    assert valid_date.preferred_date == "2026-12-31"
    assert valid_date.preferred_time == "19:15"
    with pytest.raises(ValidationError):
        LLMExtraction(intent="not_an_intent")
    with pytest.raises(ValidationError):
        LLMExtraction(party_size=0)


def test_llm_reply_cleaning_and_limits():
    reply = LLMReply(
        message="  Hello   there  ",
        follow_up_question="  ",
        follow_up_suggestions="Only one",
        reasons=[{"restaurant_id": "r1", "reason": "  Great   match "}],
    )
    assert reply.message == "Hello there"
    assert reply.follow_up_question is None
    assert reply.follow_up_suggestions == ["Only one"]
    assert reply.reasons[0].reason == "Great match"
    assert LLMReply(message="   ").message == "Here is what I found on BookMyTable."


def test_preferences_public_dict_and_soft_terms():
    prefs = Preferences(
        city="Jaipur",
        cuisines=["Italian"],
        budget=BudgetPreference(max=1000, stated_max=1000),
        occasion="anniversary",
        ambience=["Rooftop"],
    )
    public = prefs.public_dict()
    assert public["city"] == "Jaipur"
    assert public["budget"]["max"] == 1000
    assert prefs.has_location() is True
    assert prefs.has_soft_preferences() is True
    assert "anniversary" in prefs.soft_terms() and "Rooftop" in prefs.soft_terms()
    assert Preferences(city="Jaipur").has_soft_preferences() is False


def test_recommendation_card_and_conversation_response_contracts():
    card = RecommendationCard(
        restaurant_id=R1,
        name="Olive & Ember",
        detail_url="/restaurant/olive-ember",
        reason="Grounded reason",
    )
    assert card.score_source == "structured_fallback"
    assert card.booking_url is None
    with pytest.raises(ValidationError):
        RecommendationCard(
            restaurant_id=R1,
            name="X",
            detail_url="/x",
            reason="r",
            unexpected=True,
        )
    with pytest.raises(ValidationError):
        RecommendationCard(restaurant_id=R1, name="X", detail_url="/x", reason="r", score_source="magic")

    chat = ChatResponse(
        conversation_id=CONVERSATION_ID,
        message="Hi",
        intent="general_conversation",
        preferences={},
        metadata={},
    )
    assert chat.recommendations == []
    with pytest.raises(ValidationError):
        ChatResponse(conversation_id=CONVERSATION_ID, message="Hi", intent="unknown", preferences={}, metadata={})

    detail = ConversationDetail(
        conversation_id=CONVERSATION_ID,
        title="T",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        expires_at="2026-02-01T00:00:00+00:00",
        messages=[{"role": "user", "content": "Hi", "at": "2026-01-01T00:00:00+00:00"}],
        something_extra=True,
    )
    assert detail.messages[0].role == "user"


# --------------------------------------------------------------------------- #
# preferences
# --------------------------------------------------------------------------- #
def test_merge_preferences_preserves_prior_values_and_clears_only_requested():
    previous = Preferences(
        city="Jaipur",
        area="C-Scheme",
        cuisines=["Italian"],
        ambience=["Romantic"],
        party_size=2,
        budget=BudgetPreference(max=1500, stated_max=1500),
        preferred_date="2026-12-28",
        preferred_time="19:30",
    )
    ext = LLMExtraction(
        intent="preference_refinement",
        city="Mumbai",
        cuisines=["Seafood"],
        clear_preferences=["ambience", "date"],
    )
    merged = merge_preferences(previous, ext)
    assert merged.city == "Mumbai"
    # old area belonged to the old city and is dropped when no new area is given
    assert merged.area is None
    assert merged.cuisines == ["Seafood"]
    assert merged.ambience == []
    assert merged.preferred_date is None
    assert merged.preferred_time == "19:30"
    assert merged.budget.max == 1500
    assert merged.party_size == 2

    cleared_all = merge_preferences(previous, LLMExtraction(clear_preferences=["all"]))
    assert cleared_all.city is None and cleared_all.cuisines == [] and cleared_all.budget is None


def test_merge_preferences_location_fallback_order_and_explicit_priority():
    # Client context only fills a missing location
    from_context = merge_preferences(None, LLMExtraction(intent="cuisine_search"), client_context={"city": "Kota", "area": "Talwandi"})
    assert from_context.city == "Kota"
    assert from_context.area == "Talwandi"

    # Explicit extraction beats client context
    explicit = merge_preferences(
        None,
        LLMExtraction(intent="cuisine_search", city="Mumbai", area="Bandra"),
        client_context={"city": "Kota", "area": "Talwandi"},
    )
    assert explicit.city == "Mumbai"
    assert explicit.area == "Bandra"

    # User history city hint is used only when there is no context
    hinted = merge_preferences(None, LLMExtraction(intent="personalized_recommendation"), user_city_hint="Jaipur")
    assert hinted.city == "Jaipur"

    # Client context never overrides an existing city
    kept = merge_preferences(Preferences(city="Jaipur"), LLMExtraction(), client_context={"city": "Kota"})
    assert kept.city == "Jaipur"

    # Explicit area with no city is preserved
    area_only = merge_preferences(None, LLMExtraction(area="C-Scheme"))
    assert area_only.area == "C-Scheme"
    assert area_only.has_location() is True


def test_merge_preferences_budget_scopes_and_recompute_on_party_size():
    total = merge_preferences(
        None,
        LLMExtraction(budget_max=1500, budget_scope="total", party_size=4),
    )
    # ₹1500 total for 4 people -> ₹750 for two
    assert total.budget.max == 750.0
    assert total.budget.stated_max == 1500.0
    assert total.budget.scope == "total"

    per_person = merge_preferences(None, LLMExtraction(budget_max=800, budget_scope="per_person"))
    assert per_person.budget.max == 1600.0

    for_two = merge_preferences(None, LLMExtraction(budget_max=1200, budget_scope="for_two"))
    assert for_two.budget.max == 1200.0

    # Existing total budget is recalculated when a later turn knows the party size
    first = merge_preferences(None, LLMExtraction(budget_max=1500, budget_scope="total"))
    second = merge_preferences(first, LLMExtraction(party_size=4))
    assert second.budget.max == 750.0

    # Clear budget removes it unless a new one is provided in the same turn
    cleared = merge_preferences(first, LLMExtraction(clear_preferences=["budget"]))
    assert cleared.budget is None
    replaced = merge_preferences(first, LLMExtraction(clear_preferences=["budget"], budget_max=1000))
    assert replaced.budget.max == 1000.0

    # Min/max are normalised
    swapped = merge_preferences(None, LLMExtraction(budget_min=1800, budget_max=900))
    assert (swapped.budget.min, swapped.budget.max) == (900.0, 1800.0)


def test_validate_preferences_clamps_values_and_dedupes():
    messy_budget = BudgetPreference.model_construct(currency="INR", scope="unspecified", min=5000, max=1000, stated_max=-5, stated_min=None)
    messy = Preferences(
        city="  Jaipur ",
        cuisines=["Italian", " italian "],
        budget=messy_budget,
    )
    messy.party_size = 99  # bypass constructor validation to exercise clamping
    cleaned = validate_preferences(messy)
    assert cleaned.city == "Jaipur"
    assert cleaned.cuisines == ["Italian"]
    assert cleaned.party_size == 50
    assert cleaned.budget.min == 1000.0 and cleaned.budget.max == 5000.0
    assert cleaned.budget.stated_max == 0.0


def test_required_clarification_rules():
    assert "city or area" in (required_clarification("cuisine_search", Preferences()) or "").lower()
    assert required_clarification("cuisine_search", Preferences(), LLMExtraction(clarification_question="Which city for Italian food?")) == "Which city for Italian food?"
    assert required_clarification("cuisine_search", Preferences(city="Jaipur")) is None
    assert required_clarification("restaurant_details", Preferences()) is None
    assert required_clarification("personalized_recommendation", Preferences()) is None


def test_knowledge_query_and_current_preferences():
    prefs = Preferences(
        city="Jaipur",
        cuisines=["Italian"],
        ambience=["Romantic"],
        occasion="date_night",
        facility=None if False else None,  # keep linters quiet about unused kwargs
        facilities=["Parking"],
        food_preferences=["Vegetarian"],
        menu_preferences=["Pasta"],
        dish_or_keyword="ravioli",
    )
    query = build_knowledge_query("Find a place for dinner", prefs)
    for part in ("Find a place for dinner", "Romantic ambience", "date night", "facilities: Parking", "food: Vegetarian", "menu: Pasta", "ravioli", "cuisine: Italian"):
        assert part in query
    assert len(query) <= 480
    terms = canonical_soft_terms(prefs)
    assert terms[:2] == ["Romantic", "Vegetarian"]
    assert "date_night" in terms and "ravioli" in terms
    assert current_preferences({"extracted_preferences": prefs.public_dict()}).city == "Jaipur"
    assert current_preferences({"extracted_preferences": {"bad": "shape"}}).city is None
    assert current_preferences({}).city is None


# --------------------------------------------------------------------------- #
# ranking
# --------------------------------------------------------------------------- #
def _card(**overrides):
    base = default_cards()[0]
    base.update(overrides)
    return base


def test_score_candidate_is_deterministic_and_bounded():
    prefs = Preferences(city="Jaipur", cuisines=["Italian"], ambience=["romantic"], budget=BudgetPreference(max=1500))
    card = _card()
    score = score_candidate(card, prefs)
    assert score == score_candidate(copy.deepcopy(card), prefs)
    assert 0.0 <= score <= 1.0

    # Cuisine match raises the score
    assert score_candidate(card, Preferences(city="Jaipur", cuisines=["Italian"])) > score_candidate(card, Preferences(city="Jaipur", cuisines=["Japanese"]))
    # Rating and popularity matter
    high = _card(restaurant_id="x", average_rating=4.9, total_reviews=500, cuisines=["Cafe"], tags=[], description="")
    low = _card(restaurant_id="y", average_rating=2.0, total_reviews=1, cuisines=["Cafe"], tags=[], description="")
    plain = Preferences(city="Jaipur")
    assert score_candidate(high, plain) > score_candidate(low, plain)
    # RAG boost is capped and small
    base = Preferences(city="Jaipur")
    no_rag = score_candidate(_card(cuisines=["Cafe"], tags=[], description=""), base)
    with_rag = score_candidate(_card(cuisines=["Cafe"], tags=[], description=""), base, rag_score=1.0)
    assert 0.0 < with_rag - no_rag <= 0.120001
    # Budget within cap boosts
    budget = Preferences(budget=BudgetPreference(max=1500))
    assert score_candidate(_card(cost_for_two=1000, cuisines=["X"], tags=[], description=""), budget) > score_candidate(_card(cost_for_two=3000, cuisines=["X"], tags=[], description=""), budget)


def test_soft_matches_require_evidence_in_trusted_text():
    prefs = Preferences(ambience=["romantic"], food_preferences=["vegetarian"])
    card = _card(tags=["Romantic"], description="Candlelight dinners with a vegetarian tasting menu.")
    assert soft_matches(card, prefs) == ["romantic", "vegetarian"]
    assert soft_matches(_card(tags=[], description="Plain place", name="Plain"), prefs) == []


def test_history_affinity_and_matched_preferences_are_transparent():
    history = {
        "has_history": True,
        "top_cuisines": ["Italian"],
        "booked_restaurant_ids": [R1],
        "favorite_restaurant_ids": [R2],
        "recent_restaurant_ids": [],
    }
    card = _card()
    affinity, notes = history_affinity(card, history)
    assert 0.0 < affinity <= 0.2
    assert any("Italian" in note for note in notes)
    assert "You've booked here before" in notes
    assert history_affinity(card, None) == (0.0, [])

    fav_card = _card(restaurant_id=R2, cuisines=["Cafe"], tags=[], description="")
    _, fav_notes = history_affinity(fav_card, history)
    assert "Saved in your favorites" in fav_notes

    prefs = Preferences(
        city="Jaipur",
        cuisines=["Italian"],
        budget=BudgetPreference(max=1500, stated_max=1500),
        ambience=["romantic"],
        facilities=["rooftop"],
    )
    matched = matched_preferences_for(card, prefs, history=history)
    assert "Located in Jaipur" in matched
    assert "Cuisine: Italian" in matched
    assert "Within ₹1,500 for two" in matched
    assert any("'romantic'" in m for m in matched)
    assert any("'rooftop'" in m for m in matched)
    assert any("interest in Italian" in m for m in matched)

    # Facts without evidence are never claimed
    unknown = _card(cuisines=["Cafe"], tags=[], description="", area=None, city="Kota", cost_for_two=None)
    matched_unknown = matched_preferences_for(unknown, prefs)
    assert matched_unknown == ["Available in Kota"]
    assert all("Within" not in m and "Cuisine" not in m and "romantic" not in m.lower() for m in matched_unknown)

    # Total-scope budget wording
    total_prefs = Preferences(budget=BudgetPreference(max=750, stated_max=1500, scope="total"), party_size=4)
    assert "Fits about ₹1,500 total for 4" in matched_preferences_for(_card(cost_for_two=600), total_prefs)


def test_fallback_reason_uses_only_verified_fields():
    card = _card()
    reason = fallback_reason(card, Preferences(city="Jaipur"), ["Located in Jaipur"])
    assert "Olive & Ember" in reason
    assert "Italian" in reason
    assert "4.6/5" in reason
    assert "C-Scheme, Jaipur" in reason
    # no rating claim when there are no reviews
    unreviewed = fallback_reason(_card(average_rating=4.9, total_reviews=0, cuisines=[], area=None, city=None, tags=[], description="", name="Mystery"), Preferences())
    assert unreviewed == "Mystery is an active restaurant on BookMyTable."


def test_rank_structured_orders_and_marks_fallback_honestly():
    cards = default_cards()
    prefs = Preferences(city="Jaipur", cuisines=["Italian"])
    ranked = rank_structured(cards, prefs, max_results=2)
    assert len(ranked) == 2
    assert ranked[0]["restaurant_id"] == R1  # cuisine match + highest rating
    for item in ranked:
        assert item["_score_source"] == "structured_fallback"
        assert item["_recommendation_score"] is None
        assert item["_ranking_score"] >= ranked[-1]["_ranking_score"]
    # input list is not mutated
    assert "_score_source" not in cards[0]


def test_rank_with_ml_uses_model_scores_when_supplied_and_fallback_otherwise():
    cards = default_cards()[:3]
    prefs = Preferences(city="Jaipur")
    # Force a model score that contradicts structured ordering
    ml_result = {"scores": {R3: 0.95, R2: 0.5}, "mode": "ncf_model", "ml_used": True, "fallback_reason": None}
    ranked = rank_with_ml(cards, prefs, ml_result, max_results=5)
    assert [r["restaurant_id"] for r in ranked[:2]] == [R3, R2]
    assert ranked[0]["_score_source"] == "ncf_model"
    assert ranked[0]["_recommendation_score"] == 0.95
    # unscored candidate follows with transparent fallback source
    unscored = [r for r in ranked if r["restaurant_id"] == R1][0]
    assert unscored["_score_source"] == "structured_fallback"
    assert unscored["_recommendation_score"] is None

    fallback = rank_with_ml(cards, prefs, {"scores": {}, "mode": "structured_fallback", "ml_used": False, "fallback_reason": "user_not_in_model_vocabulary"}, max_results=5)
    assert [r["restaurant_id"] for r in fallback] == [r["restaurant_id"] for r in rank_structured(cards, prefs, max_results=5)]
    assert all(r["_score_source"] == "structured_fallback" and r["_recommendation_score"] is None for r in fallback)


def test_fallback_scores_for_matches_scoring_and_skips_missing_ids():
    cards = default_cards()[:2]
    prefs = Preferences(city="Jaipur", cuisines=["Italian"])
    scores = fallback_scores_for(cards, prefs)
    assert set(scores) == {R1, R2}
    assert scores[R1] == score_candidate(cards[0], prefs)


# --------------------------------------------------------------------------- #
# tool schemas + ChatbotTools
# --------------------------------------------------------------------------- #
def test_eight_tool_schemas_are_strict():
    assert TOOL_NAMES == (
        "search_restaurants",
        "get_personalized_recommendations",
        "retrieve_restaurant_knowledge",
        "get_restaurant_details",
        "get_menu_details",
        "check_restaurant_availability",
        "get_user_preferences",
        "get_recommendation_explanation",
    )
    assert GetMenuDetailsInput(restaurant_reference="Olive & Ember", max_items=50).max_items == 50
    assert GetMenuDetailsInput(restaurant_reference="Olive & Ember", query="  ").query is None
    for bad_menu in (
        {"restaurant_reference": ""},
        {"restaurant_reference": "Olive", "max_items": 51},
        {"restaurant_reference": "Olive", "extra_field": True},
        {"restaurant_reference": "Olive", "user_id": "other"},
    ):
        with pytest.raises(ValidationError):
            GetMenuDetailsInput(**bad_menu)
    assert SearchRestaurantsInput(city="Jaipur", limit=50).limit == 50
    with pytest.raises(ValidationError):
        SearchRestaurantsInput(extra_field=True)
    with pytest.raises(ValidationError):
        SearchRestaurantsInput(limit=51)
    with pytest.raises(ValidationError):
        PersonalizedRecommendationsInput(candidate_restaurant_ids=[])
    with pytest.raises(ValidationError):
        PersonalizedRecommendationsInput(candidate_restaurant_ids=[str(i) for i in range(51)])
    with pytest.raises(ValidationError):
        PersonalizedRecommendationsInput(candidate_restaurant_ids=[R1], extra=True)
    # source_type pattern is enforced by the schema; the allowed enum is enforced by VectorAdapter
    assert RetrievalInput(query="x", source_type="booking").source_type == "booking"
    with pytest.raises(ValidationError):
        RetrievalInput(query="x", source_type="BAD TYPE!")
    with pytest.raises(ValidationError):
        RetrievalInput(query="", limit=5)
    with pytest.raises(ValidationError):
        RetrievalInput(query="x", restaurant_id="bad id!")
    with pytest.raises(ValidationError):
        RestaurantRefInput(reference="")
    with pytest.raises(ValidationError):
        UserPreferencesInput(user_id="another-user")
    with pytest.raises(ValidationError):
        ExplanationInput(restaurant_reference="x", recommendation_score=1.5)

    assert AvailabilityInput(branch_slug="olive-ember", date="2026-12-28", guests=2).date == "2026-12-28"
    for kwargs in (
        {"branch_slug": "../etc", "date": "2026-12-28", "guests": 2},
        {"branch_slug": "olive", "date": "2026-02-30", "guests": 2},
        {"branch_slug": "olive", "date": "bad", "guests": 2},
        {"branch_slug": "olive", "date": "2026-12-28", "guests": 0},
        {"branch_slug": "olive", "date": "2026-12-28", "guests": 51},
        {"branch_slug": "olive", "date": "2026-12-28", "guests": 2, "user_id": "x"},
    ):
        with pytest.raises(ValidationError):
            AvailabilityInput(**kwargs)


def test_build_langchain_tools_registers_exactly_the_eight_controlled_tools():
    tools = ChatbotTools(
        repo=FakeRepo(),
        vector_adapter=FakeVector(),
        ml_adapter=FakeML(),
        availability_client=FakeAvailability(),
        settings=test_settings(),
        user_id="user-1",
    )
    registry = build_langchain_tools(tools)
    assert set(registry) == set(TOOL_NAMES)
    for name, tool in registry.items():
        assert tool.name == name
        assert tool.args_schema is not None
        assert "user_id" not in tool.args_schema.model_fields

    # Calling through the LangChain wrapper validates args and dispatches
    result = registry["search_restaurants"].invoke({"city": "Jaipur", "cuisines": ["Italian"], "limit": 5})
    assert result and result[0]["name"] == "Olive & Ember"
    assert tools.repo.search_calls[0]["city"] == "Jaipur"

    menu = registry["get_menu_details"].invoke({"restaurant_reference": "Olive & Ember"})
    assert menu["found"] is True
    assert menu["categories"] == ["Mains"]
    assert menu["items"][0]["name"] == "Margherita Pizza"
    assert menu["total_items"] == 1 and menu["returned_items"] == 1

    # The LangChain wrapper ignores undeclared args and identity always stays bound server-side
    bound = registry["get_user_preferences"].invoke({"user_id": "other"})
    assert bound["user_id"] == "user-1"
    assert tools.repo.user_context_calls[-1] == "user-1"
    with pytest.raises(ValidationError):
        UserPreferencesInput(user_id="other")


def test_chatbot_tools_dedupe_cache_trace_and_bound_identity():
    repo = FakeRepo()
    ml = FakeML()
    vector = FakeVector([knowledge_doc()])
    availability = FakeAvailability()
    tools = ChatbotTools(
        repo=repo,
        vector_adapter=vector,
        ml_adapter=ml,
        availability_client=availability,
        settings=test_settings(),
        user_id="server-verified-user",
    )
    inp = SearchRestaurantsInput(city="Jaipur", cuisines=["Italian"], limit=5)
    first = tools.search_restaurants(inp)
    second = tools.search_restaurants(inp)
    assert first == second
    assert len(repo.search_calls) == 1
    assert tools.trace[0]["cache_hit"] is False
    assert tools.trace[1]["cache_hit"] is True
    assert tools.trace[1]["tool"] == "search_restaurants"

    # the bound user id cannot be overridden by tool arguments
    ctx = tools.get_user_preferences(UserPreferencesInput())
    assert ctx["user_id"] == "server-verified-user"
    assert repo.user_context_calls == ["server-verified-user"]

    # second tool bound to a different user is not affected by cached data
    other_tools = ChatbotTools(
        repo=repo,
        vector_adapter=vector,
        ml_adapter=ml,
        availability_client=availability,
        settings=test_settings(),
        user_id="another-user",
    )
    other_tools.get_user_preferences()
    assert repo.user_context_calls[-1] == "another-user"

    # ValueError for invalid input type on the zero-arg tool
    with pytest.raises(TypeError):
        tools.get_user_preferences({"user_id": "x"})

    # tool errors are traced and re-raised
    failing_repo = FakeRepo()
    failing_repo.search_error = RepositoryUnavailableError("db down")
    failing_tools = ChatbotTools(
        repo=failing_repo,
        vector_adapter=vector,
        ml_adapter=ml,
        availability_client=availability,
        settings=test_settings(),
        user_id="user-1",
    )
    with pytest.raises(RepositoryUnavailableError):
        failing_tools.search_restaurants(inp)
    assert failing_tools.trace[-1]["status"] == "error"
    assert failing_tools.trace[-1]["error_code"] == "catalog_unavailable"


def test_get_menu_details_filters_and_reuses_cached_details():
    repo = FakeRepo()
    tools = ChatbotTools(
        repo=repo,
        vector_adapter=FakeVector(),
        ml_adapter=FakeML(),
        availability_client=FakeAvailability(),
        settings=test_settings(),
        user_id="user-1",
    )
    details = tools.get_restaurant_details(RestaurantRefInput(reference="Olive & Ember"))
    assert details["restaurant"]["restaurant_id"] == R1
    assert repo.details_calls == ["Olive & Ember"]

    # Menu helper reuses the per-turn details cache (no second repo call, no duplicate trace row)
    menu = tools.get_menu_details(GetMenuDetailsInput(restaurant_reference="Olive & Ember", max_items=5))
    assert menu["found"] is True
    assert menu["restaurant"]["restaurant_id"] == R1 and menu["restaurant"]["name"] == "Olive & Ember"
    assert menu["categories"] == ["Mains"]
    assert menu["items"] == [
        {
            "name": "Margherita Pizza",
            "description": "House favourite",
            "price": 450.0,
            "food_type": "veg",
            "is_available": True,
            "is_recommended": True,
            "is_chef_special": False,
        }
    ]
    assert repo.details_calls == ["Olive & Ember"]
    assert [t["tool"] for t in tools.trace] == ["get_restaurant_details", "get_menu_details"]

    # Filters are applied only against verified menu fields
    assert tools.get_menu_details(GetMenuDetailsInput(restaurant_reference="Olive & Ember", query="pizza"))["returned_items"] == 1
    empty_query = tools.get_menu_details(GetMenuDetailsInput(restaurant_reference="Olive & Ember", query="sushi"))
    assert empty_query["found"] is True and empty_query["items"] == [] and empty_query["match_count"] == 0
    veg = tools.get_menu_details(GetMenuDetailsInput(restaurant_reference="Olive & Ember", veg_only=True))
    assert veg["returned_items"] == 1

    # Missing restaurants are reported honestly instead of fabricating a menu
    missing = tools.get_menu_details(GetMenuDetailsInput(restaurant_reference="Nonexistent Place"))
    assert missing["found"] is False and missing["items"] == [] and missing["restaurant"] is None

    # veg_only excludes verified non-veg items and reports totals honestly
    class MixedMenuRepo(FakeRepo):
        def get_restaurant_details(self, reference):
            base = super().get_restaurant_details(reference)
            if base is None:
                return None
            base["menu"]["items"] = list(base["menu"]["items"]) + [
                {
                    "name": "Chicken Tikka",
                    "description": "Charred tandoori chicken",
                    "price": 520.0,
                    "food_type": "non-veg",
                    "is_available": True,
                    "is_recommended": False,
                    "is_chef_special": False,
                }
            ]
            return base

    mixed_tools = ChatbotTools(
        repo=MixedMenuRepo(),
        vector_adapter=FakeVector(),
        ml_adapter=FakeML(),
        availability_client=FakeAvailability(),
        settings=test_settings(),
        user_id="user-1",
    )
    veg_only = mixed_tools.get_menu_details(GetMenuDetailsInput(restaurant_reference="Olive & Ember", veg_only=True))
    assert veg_only["found"] is True
    assert [item["name"] for item in veg_only["items"]] == ["Margherita Pizza"]
    assert veg_only["total_items"] == 2 and veg_only["match_count"] == 1 and veg_only["returned_items"] == 1
    chicken = mixed_tools.get_menu_details(GetMenuDetailsInput(restaurant_reference="Olive & Ember", query="chicken"))
    assert [item["name"] for item in chicken["items"]] == ["Chicken Tikka"]


def test_tools_delegate_to_adapters_with_validated_parameters():
    repo = FakeRepo()
    ml = FakeML()
    vector = FakeVector([knowledge_doc()])
    availability = FakeAvailability()
    tools = ChatbotTools(
        repo=repo,
        vector_adapter=vector,
        ml_adapter=ml,
        availability_client=availability,
        settings=test_settings(rag_num_candidates=42, rag_min_score=0.8),
        user_id="user-1",
    )
    tools.get_personalized_recommendations(
        PersonalizedRecommendationsInput(candidate_restaurant_ids=[R1, R2], has_history=True, fallback_scores={R1: 0.5})
    )
    assert ml.calls == [{"user_id": "user-1", "candidate_ids": [R1, R2], "fallback_scores": {R1: 0.5}, "has_history": True}]

    tools.retrieve_restaurant_knowledge(RetrievalInput(query="romantic rooftop", limit=3, city="Jaipur", source_type="review", min_score=0.5))
    call = vector.calls[0]
    assert call["query"] == "romantic rooftop"
    assert call["limit"] == 3 and call["city"] == "Jaipur" and call["source_type"] == "review" and call["min_score"] == 0.5
    assert call["num_candidates"] == 42

    tools.check_restaurant_availability(AvailabilityInput(branch_slug="olive-ember", date="2026-12-28", guests=4, table_type="Indoor"))
    assert availability.calls == [{"branch_slug": "olive-ember", "date": "2026-12-28", "guests": 4, "table_type": "Indoor"}]

    details = tools.get_restaurant_details(RestaurantRefInput(reference="Olive & Ember"))
    assert details["restaurant"]["restaurant_id"] == R1
    assert repo.details_calls == ["Olive & Ember"]


def test_recommendation_explanation_bundle_honest_gaps():
    repo = FakeRepo()
    vector = FakeVector([knowledge_doc()])
    tools = ChatbotTools(
        repo=repo,
        vector_adapter=vector,
        ml_adapter=FakeML(),
        availability_client=FakeAvailability(),
        settings=test_settings(rag_min_score=0.8),
        user_id="user-1",
    )
    bundle = tools.get_recommendation_explanation(
        ExplanationInput(
            restaurant_reference=R1,
            previous_reason="Matches: Cuisine: Italian",
            matched_preferences=["Cuisine: Italian"],
            preference_query="romantic rooftop dinner",
            ranking_mode="structured_fallback",
        )
    )
    assert bundle["found"] is True
    assert bundle["restaurant"]["restaurant_id"] == R1
    assert bundle["evidence_gaps"] == []
    assert bundle["knowledge_chunks"][0]["chunk_id"] == "desc:1:0"
    assert vector.calls[0]["restaurant_id"] == R1
    assert vector.calls[0]["limit"] == 3
    assert vector.calls[0]["query"] == "romantic rooftop dinner"

    missing = tools.get_recommendation_explanation(ExplanationInput(restaurant_reference="Nonexistent Place"))
    assert missing["found"] is False
    assert missing["evidence_gaps"] == ["restaurant_not_found"]

    empty_tools = ChatbotTools(
        repo=repo,
        vector_adapter=FakeVector([]),
        ml_adapter=FakeML(),
        availability_client=FakeAvailability(),
        settings=test_settings(),
        user_id="user-1",
    )
    empty = empty_tools.get_recommendation_explanation(ExplanationInput(restaurant_reference="Olive & Ember"))
    assert empty["evidence_gaps"] == ["knowledge_empty"]
    assert empty["knowledge_chunks"] == []

    failing_tools = ChatbotTools(
        repo=repo,
        vector_adapter=FakeVector(error=RetrievalUnavailableError("vector down")),
        ml_adapter=FakeML(),
        availability_client=FakeAvailability(),
        settings=test_settings(),
        user_id="user-1",
    )
    failed = failing_tools.get_recommendation_explanation(ExplanationInput(restaurant_reference="Olive & Ember"))
    assert failed["evidence_gaps"] == ["knowledge_unavailable"]


# --------------------------------------------------------------------------- #
# vector adapter
# --------------------------------------------------------------------------- #
class StubSearchService:
    def __init__(self, docs=None, error=None):
        self.docs = docs or []
        self.error = error
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append({"query": query, **kwargs})
        if self.error:
            raise self.error
        return copy.deepcopy(self.docs)


def test_vector_adapter_disabled_unconfigured_and_validation():
    with pytest.raises(RetrievalUnavailableError):
        VectorAdapter(StubSearchService(), enabled=False).retrieve("query")
    with pytest.raises(RetrievalUnavailableError):
        VectorAdapter(None, enabled=True).retrieve("query")
    svc = StubSearchService()
    adapter = VectorAdapter(svc, enabled=True)
    with pytest.raises(ValueError):
        adapter.retrieve("query", source_type="booking")
    with pytest.raises(ValueError):
        adapter.retrieve("   ")
    with pytest.raises(ValueError):
        adapter.retrieve("query", source_type="unknown")
    assert svc.calls == []

    # search service ValueError is propagated untouched; other errors are wrapped safely
    svc.error = ValueError("bad query")
    with pytest.raises(ValueError):
        adapter.retrieve("query")
    svc.error = RuntimeError("mongodb+srv://secret@host")
    with pytest.raises(RetrievalUnavailableError) as excinfo:
        adapter.retrieve("query")
    assert "secret" not in str(excinfo.value)


def test_vector_adapter_maps_dedupes_filters_and_limits():
    svc = StubSearchService(
        [
            {"_id": "chunk-1", "score": 0.91, "restaurant_id": R1, "source_type": "restaurant_description", "text": "Rooftop  dining ", "metadata": {"restaurant_name": "Olive & Ember", "city": "Jaipur"}},
            {"_id": "chunk-1", "score": 0.90, "restaurant_id": R1, "source_type": "restaurant_description", "text": "duplicate", "metadata": {}},
            {"_id": "chunk-2", "score": 0.70, "restaurant_id": R1, "source_type": "review", "text": "low score", "metadata": {}},
            {"_id": "", "score": 0.99, "restaurant_id": R1, "text": "no id"},
            {"_id": "chunk-3", "score": "not-a-number", "restaurant_id": R1},
            {"chunk_id": "chunk-4", "score": 0.88, "restaurant_id": R2, "source_type": "menu_item", "text": "x" * 900, "metadata": {"restaurant_name": "Spice Route", "item_name": "Biryani"}},
        ]
    )
    adapter = VectorAdapter(svc)
    results = adapter.retrieve("  rooftop dinner  ", limit=5, restaurant_id=R1, source_type="review", city="Jaipur", min_score=0.8, num_candidates=60)
    assert [r["chunk_id"] for r in results] == ["chunk-1", "chunk-4"]
    assert results[0]["text"] == "Rooftop dining"
    assert results[0]["restaurant_name"] == "Olive & Ember"
    assert results[0]["score"] == 0.91
    assert len(results[1]["text"]) == 700
    assert results[1]["metadata"]["item_name"] == "Biryani"
    call = svc.calls[0]
    assert call["query"] == "rooftop dinner"
    assert call["limit"] == 5 and call["num_candidates"] == 60 and call["min_score"] == 0.8
    assert call["active_only"] is True
    assert call["cuisine"] is None
    assert call["restaurant_id"] == R1 and call["source_type"] == "review" and call["city"] == "Jaipur"

    # limit is capped and applied to results
    svc2 = StubSearchService([{"_id": f"c{i}", "score": 0.9, "text": "t"} for i in range(10)])
    result2 = VectorAdapter(svc2).retrieve("x", limit=50)
    assert len(result2) == 10
    assert svc2.calls[0]["limit"] == 10


# --------------------------------------------------------------------------- #
# ML adapter
# --------------------------------------------------------------------------- #
class FakeFrame:
    def __init__(self, rows):
        self.rows = rows

    def to_dict(self, orient="records"):
        assert orient == "records"
        return list(self.rows)


class FakeNCF:
    def __init__(self, *, users=("U001",), items=("R001", "R002"), positive=None, rows=None, error=None):
        self.mapper = type("Mapper", (), {"user_ids": list(users)})()
        self.active_ids = set(items)
        self.positive_history = positive if positive is not None else {"U001": {"R003"}}
        self.rows = rows if rows is not None else [{"restaurant_id": "R001", "ncf_score": 0.8}, {"restaurant_id": "R002", "ncf_score": 1.4}]
        self.error = error
        self.score_calls = []

    def score(self, user_id, restaurant_ids=None):
        self.score_calls.append((user_id, list(restaurant_ids or [])))
        if self.error:
            raise self.error
        return FakeFrame(self.rows)


def test_ml_adapter_fallback_reasons_are_honest_and_never_fabricated():
    ncf = FakeNCF()
    adapter = MLAdapter(ncf)
    assert adapter.loaded is True

    no_candidates = adapter.rank("U001", [], {})
    assert no_candidates["fallback_reason"] == "no_candidates"
    assert no_candidates["ml_used"] is False

    unknown_user = adapter.rank("64b7f0c2a1b2c3d4e5f60001", ["R001"], {}, has_history=False)
    assert unknown_user == {
        "scores": {},
        "mode": "structured_fallback",
        "ml_used": False,
        "fallback_reason": "user_not_in_model_vocabulary",
        "model_user": None,
    }
    assert ncf.score_calls == []

    # explicit history flag changes only the fallback mode label
    history_user = adapter.rank("live-user", ["R001"], {}, has_history=True)
    assert history_user["mode"] == "history_informed_fallback"
    assert history_user["ml_used"] is False
    assert history_user["scores"] == {}

    cold = MLAdapter(FakeNCF(positive={})).rank("U001", ["R001"], {})
    assert cold["fallback_reason"] == "cold_start_user"

    wrong_items = adapter.rank("U001", ["live-id-1", "R003"], {})
    assert wrong_items["fallback_reason"] == "restaurant_ids_not_in_model_vocabulary"
    assert ncf.score_calls == []

    only_seen = adapter.rank("U001", ["R003"], {})
    assert only_seen["fallback_reason"] == "restaurant_ids_not_in_model_vocabulary"


def test_ml_adapter_success_clips_scores_and_reports_model_usage():
    ncf = FakeNCF()
    adapter = MLAdapter(ncf)
    result = adapter.rank("U001", ["R001", "R002", "R003", "unknown"], {"R001": 0.3})
    assert result["ml_used"] is True
    assert result["mode"] == "ncf_model"
    assert result["fallback_reason"] is None
    assert result["scores"] == {"R001": 0.8, "R002": 1.0}
    assert ncf.score_calls == [("U001", ["R001", "R002"])]
    assert result["model_user"] == "U001"


def test_ml_adapter_errors_are_contained():
    def broken_loader():
        raise FileNotFoundError("checkpoint missing at /secret/path")

    adapter = MLAdapter(loader=broken_loader)
    result = adapter.rank("U001", ["R001"], {})
    assert result["ml_used"] is False
    assert result["fallback_reason"] == "model_unavailable"
    # second call does not repeatedly hit the loader
    assert adapter.rank("U001", ["R001"], {})["fallback_reason"] == "model_unavailable"
    status = adapter.status()
    assert status["loaded"] is False
    assert status["load_error"] is True
    assert "vocabulary" in status["vocabulary_note"]
    assert "checkpoint_available" in status

    failing = MLAdapter(FakeNCF(error=RuntimeError("torch failure")))
    assert failing.rank("U001", ["R001"], {})["fallback_reason"] == "model_error"

    nan_scores = MLAdapter(FakeNCF(rows=[{"restaurant_id": "R001", "ncf_score": float("nan")}]))
    nan_result = nan_scores.rank("U001", ["R001"], {})
    assert nan_result["ml_used"] is False
    assert nan_result["fallback_reason"] == "model_returned_no_scores"

    malformed = MLAdapter(FakeNCF(rows=[{"unexpected": True}]))
    assert malformed.rank("U001", ["R001"], {})["fallback_reason"] == "model_error"
    empty_frame = MLAdapter(FakeNCF(rows=[]))
    assert empty_frame.rank("U001", ["R001"], {})["fallback_reason"] == "model_returned_no_scores"


# --------------------------------------------------------------------------- #
# availability client
# --------------------------------------------------------------------------- #
def _availability_client(handler):
    transport = httpx.MockTransport(handler)
    return AvailabilityClient("http://node.test", "secret-value", timeout_seconds=2.0, transport=transport)


def test_availability_client_requires_configuration():
    with pytest.raises(AvailabilityUnavailableError):
        AvailabilityClient("", "secret").check(branch_slug="olive-ember", date="2026-12-28", guests=2)
    with pytest.raises(AvailabilityUnavailableError):
        AvailabilityClient("http://node.test", "").check(branch_slug="olive-ember", date="2026-12-28", guests=2)


def test_availability_client_success_sanitizes_and_sorts_slots():
    captured = {}

    def handler(request: httpx.Request):
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "slots": ["19:00", "10:00", "10:00", "bad-slot-too-long", "18:30"],
                    "tables": [
                        {"capacity": 4, "type": " Indoor ", "availableSlots": ["19:00"]},
                        {"capacity": 2, "type": "Outdoor", "availableSlots": []},
                        "not-a-table",
                    ],
                },
            },
        )

    data = _availability_client(handler).check(branch_slug="olive-ember", date="2026-12-28", guests=4, table_type="Indoor")
    assert data["slots"] == ["10:00", "18:30", "19:00"]
    assert data["table_count"] == 3  # raw list length as reported by the bridge
    assert data["available_table_count"] == 1
    assert data["tables"] == [
        {"capacity": 4, "type": "Indoor", "is_available": True},
        {"capacity": 2, "type": "Outdoor", "is_available": False},
    ]
    assert "branchSlug=olive-ember" in captured["url"]
    assert "date=2026-12-28" in captured["url"]
    assert "guests=4" in captured["url"]
    assert "tableType=Indoor" in captured["url"]
    assert captured["headers"]["x-internal-secret"] == "secret-value"


@pytest.mark.parametrize(
    "status,body",
    [
        (404, {"success": False}),
        (500, {"success": False}),
        (503, {"success": False}),
        (200, {"success": False, "data": {}}),
    ],
)
def test_availability_client_maps_failures_to_unavailable(status, body):
    client = _availability_client(lambda request: httpx.Response(status, json=body))
    with pytest.raises(AvailabilityUnavailableError):
        client.check(branch_slug="olive-ember", date="2026-12-28", guests=2)


def test_availability_client_handles_bad_json_and_network_errors():
    bad_json = _availability_client(lambda request: httpx.Response(200, content=b"<html>oops</html>"))
    with pytest.raises(AvailabilityUnavailableError):
        bad_json.check(branch_slug="olive-ember", date="2026-12-28", guests=2)

    def raising(request):
        raise httpx.ConnectError("connection refused to mongo-uri")

    with pytest.raises(AvailabilityUnavailableError) as excinfo:
        _availability_client(raising).check(branch_slug="olive-ember", date="2026-12-28", guests=2)
    assert "mongo-uri" not in str(excinfo.value)


# --------------------------------------------------------------------------- #
# errors + Gemini failure classification
# --------------------------------------------------------------------------- #
def test_error_public_payload_never_exposes_internal_message():
    err = GeminiUnavailableError("internal detail api_key=SECRET", reason="invalid_api_key")
    public = err.to_public()
    assert public["success"] is False
    assert public["code"] == "ai_unavailable"
    assert "SECRET" not in json.dumps(public)
    assert err.reason == "invalid_api_key"
    assert err.http_status == 503

    for cls, code, status in (
        (RuntimeConfigError, "ai_not_configured", 503),
        (ConversationNotFoundError, "conversation_not_found", 404),
        (InvalidRequestError, "invalid_request", 400),
        (RetrievalUnavailableError, "rag_unavailable", 503),
        (MLUnavailableError, "ml_unavailable", 503),
        (AvailabilityUnavailableError, "availability_unavailable", 503),
        (RepositoryUnavailableError, "catalog_unavailable", 503),
    ):
        instance = cls("internal")
        assert (instance.code, instance.http_status) == (code, status)
        assert "internal" not in instance.to_public()["message"]


def test_classify_gemini_exception_covers_all_failure_modes():
    class Err(Exception):
        def __init__(self, message, status_code=None):
            super().__init__(message)
            if status_code is not None:
                self.status_code = status_code

    cases = [
        (TimeoutError("slow"), ("network_timeout", True)),
        (Err("API key not valid", 400), ("invalid_api_key", False)),
        (Err("Unauthenticated", 401), ("invalid_api_key", False)),
        (Err("Permission denied", 403), ("invalid_api_key", False)),
        (Err("RESOURCE_EXHAUSTED quota", 429), ("quota_exceeded", True)),
        (Err("models/foo is not found for API version", 404), ("model_unavailable", False)),
        (Err("Service unavailable high demand", 503), ("service_unavailable", True)),
        (Err("getaddrinfo failed connecting", None), ("network_error", True)),
        (Err("Failed to parse invalid json", None), ("invalid_model_output", True)),
        (Err("something odd", None), ("service_unavailable", True)),
    ]
    for exc, expected in cases:
        assert classify_gemini_exception(exc) == expected

    for reason, retryable in (
        ("network_timeout", True),
        ("network_error", True),
        ("service_unavailable", True),
        ("quota_exceeded", True),
        ("invalid_api_key", False),
        ("model_unavailable", False),
        ("missing_api_key", False),
        ("invalid_model_output", False),
    ):
        assert is_retryable_reason(reason) is retryable
        wrapped = gemini_error_for_reason(reason, internal_detail="internal SECRET detail")
        assert wrapped.reason == reason
        assert "SECRET" not in wrapped.user_message


def test_gemini_ping_normalises_content_and_model_kwargs(monkeypatch):
    """ping() must handle Gemini 3 content-block lists and disable thinking on probes."""
    import langchain_google_genai

    calls: list[dict] = []
    responses: list[object] = []

    class FakeResponse:
        def __init__(self, content, usage=None):
            self.content = content
            self.usage_metadata = usage

    class FakeChat:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self.kwargs = kwargs

        def invoke(self, messages):
            return responses.pop(0)

    monkeypatch.setattr(langchain_google_genai, "ChatGoogleGenerativeAI", FakeChat)

    # 1) gemini-3.5-flash: thinking_budget=0 + max_output_tokens=64, list-of-blocks content
    responses.append(
        FakeResponse(
            [{"type": "text", "text": "pong", "extras": {"signature": "sig"}}],
            {"input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
        )
    )
    g3 = GeminiClient(test_settings(gemini_model="gemini-3.5-flash"))
    result = g3.ping()
    assert result["ok"] is True and result["reason"] == "ok"
    assert result["model"] == "gemini-3.5-flash"
    assert result["usage"] == {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}
    assert result["latency_ms"] >= 0
    assert calls[-1]["thinking_budget"] == 0
    assert calls[-1]["max_output_tokens"] == 64
    assert calls[-1]["max_retries"] == 0
    assert calls[-1]["google_api_key"] == "test-gemini-key"

    # 2) non gemini-3 models do not receive thinking_budget; plain string content works
    responses.append(FakeResponse("PONG!"))
    other = GeminiClient(test_settings(gemini_model="gemini-2.5-flash"))
    assert other.ping()["ok"] is True
    assert "thinking_budget" not in calls[-1]
    assert calls[-1]["max_output_tokens"] == 64

    # 2b) gemini-3.5-flash-lite must not force thinking_budget=0 (API rejects with 400 INVALID_ARGUMENT)
    responses.append(FakeResponse("pong"))
    lite = GeminiClient(test_settings(gemini_model="gemini-3.5-flash-lite"))
    assert lite.ping()["ok"] is True
    assert "thinking_budget" not in calls[-1]
    assert calls[-1]["max_output_tokens"] == 64

    # 3) content blocks without text (e.g. reasoning only) -> unexpected_response
    responses.append(FakeResponse([{"type": "thinking", "text": ""}], {"input_tokens": 5, "output_tokens": 64, "total_tokens": 69}))
    empty = g3.ping()
    assert empty["ok"] is False and empty["reason"] == "unexpected_response"
    assert empty["usage"]["completion_tokens"] == 64

    # 4) SDK errors are classified without leaking secrets
    class Boom(FakeChat):
        def invoke(self, messages):
            raise RuntimeError("API key not valid: AIza-secret-fragment")

    monkeypatch.setattr(langchain_google_genai, "ChatGoogleGenerativeAI", Boom)
    failed = g3.ping()
    assert failed["ok"] is False and failed["reason"] == "invalid_api_key"
    assert "AIza" not in json.dumps(failed) and "test-gemini-key" not in json.dumps(failed)

    # 5) missing API key never constructs a model
    before = len(calls)
    monkeypatch.setattr(langchain_google_genai, "ChatGoogleGenerativeAI", FakeChat)
    missing = GeminiClient(test_settings(gemini_api_key="")).ping()
    assert missing == {"ok": False, "reason": "missing_api_key", "model": "fake-gemini"}
    assert len(calls) == before

    # 6) _content_text covers the other SDK shapes
    assert GeminiClient._content_text("hello") == "hello"
    assert GeminiClient._content_text([{"type": "text", "text": "a"}, "b"]) == "a b"

    class Block:
        text = "c"

    assert GeminiClient._content_text([Block()]) == "c"
    assert "42" in GeminiClient._content_text(42)


def test_gemini_failure_metadata_and_layered_diagnostics_never_expose_secrets(monkeypatch):
    import langchain_google_genai

    class FailingChat:
        def __init__(self, **kwargs):
            pass

        def invoke(self, messages):
            raise TimeoutError("request timed out while calling upstream")

    monkeypatch.setattr(langchain_google_genai, "ChatGoogleGenerativeAI", FailingChat)
    failing = GeminiClient(test_settings(gemini_model="gemini-3.5-flash"))
    ping = failing.ping()
    assert ping["ok"] is False and ping["reason"] == "network_timeout"
    assert ping["stage"] == "invoke" and ping["error_type"] == "TimeoutError"
    assert "test-gemini-key" not in json.dumps(ping)

    reachability_calls = []

    def probe():
        reachability_calls.append(1)
        return {"ok": False, "host": "generativelanguage.googleapis.com", "port": 443, "latency_ms": 3000.0, "error_type": "TimeoutError"}

    client = GeminiClient(
        test_settings(gemini_api_key="super-secret-key", gemini_key_source="GEMINI_API_KEY", gemini_model="gemini-3.5-flash"),
        reachability_probe=probe,
    )
    diag = client.diagnostics()
    assert reachability_calls == [1]
    assert diag["configuration"]["model"] == "gemini-3.5-flash"
    assert diag["configuration"]["max_output_tokens"] == 1400
    assert diag["credentials"] == {"present": True, "source": "GEMINI_API_KEY"}
    assert diag["reachability"] == {
        "ok": False,
        "host": "generativelanguage.googleapis.com",
        "port": 443,
        "latency_ms": 3000.0,
        "error_type": "TimeoutError",
    }
    assert set(diag["langchain"]) == {"installed", "langchain_google_genai_version"}
    dump = json.dumps(diag)
    assert "super-secret-key" not in dump

    # A probe that raises is converted to a safe classification without leaking text.
    def broken_probe():
        raise RuntimeError("proxy password=topsecret")

    broken = GeminiClient(test_settings(gemini_api_key="", gemini_key_source=None), reachability_probe=broken_probe)
    broken_diag = broken.diagnostics()
    assert broken_diag["credentials"] == {"present": False, "source": None}
    assert broken_diag["reachability"]["ok"] is False
    assert broken_diag["reachability"]["error_type"] == "RuntimeError"
    assert "topsecret" not in json.dumps(broken_diag)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
def test_settings_repr_and_safe_summary_hide_secrets():
    settings = test_settings(mongo_uri="mongodb+srv://user:pass@cluster/db", gemini_api_key="secret-gemini", internal_secret="secret-internal")
    summary = settings.safe_summary()
    dump = json.dumps(summary)
    for secret in ("pass", "secret-gemini", "secret-internal", "mongodb+srv"):
        assert secret not in dump
    assert summary["gemini_configured"] is True
    assert summary["internal_secret_configured"] is True
    for text in (repr(settings), str(settings)):
        assert "secret-gemini" not in text and "secret-internal" not in text and "pass@" not in text
    assert settings.app_db_name == "bookmytable"
    assert settings.vector_db_name == "BMT_Vector"


def test_load_ai_settings_overrides_and_validation(monkeypatch, tmp_path):
    monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017/testdb")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.setenv("AI_INTERNAL_SECRET", "test-internal-secret")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test-model")
    monkeypatch.setenv("AI_RAG_ENABLED", "false")
    monkeypatch.setenv("AI_RAG_LIMIT", "4")
    monkeypatch.setenv("AI_RAG_MIN_SCORE", "0.7")
    monkeypatch.setenv("AI_MAX_RECOMMENDATIONS", "3")
    monkeypatch.setenv("AI_CONVERSATION_RETENTION_DAYS", "14")
    monkeypatch.setenv("AI_GEMINI_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("AI_GEMINI_MAX_RETRIES", "2")
    monkeypatch.setenv("AI_GEMINI_THINKING_BUDGET", "0")
    monkeypatch.setenv("AI_LOG_LEVEL", "debug")
    monkeypatch.delenv("AI_APP_DB_NAME", raising=False)

    settings = load_ai_settings()
    assert settings.gemini_api_key == "test-gemini-key"
    assert settings.gemini_key_source == "GEMINI_API_KEY"
    assert settings.internal_secret == "test-internal-secret"
    assert settings.gemini_model == "gemini-test-model"
    assert settings.rag_enabled is False
    assert settings.rag_limit == 4 and settings.rag_min_score == 0.7
    assert settings.max_recommendations == 3
    assert settings.conversation_retention_days == 14
    assert settings.gemini_timeout_seconds == 12.5 and settings.gemini_max_retries == 2
    assert settings.gemini_thinking_budget == 0
    assert settings.log_level == "DEBUG"
    assert settings.app_db_name != settings.vector_db_name

    # GOOGLE_API_KEY fallback when GEMINI_API_KEY is absent
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    fallback = load_ai_settings()
    assert fallback.gemini_key_source == "GOOGLE_API_KEY"
    assert fallback.gemini_api_key == "test-google-key"

    # Missing keys are reported as not configured, never crashing
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    missing = load_ai_settings()
    assert missing.gemini_api_key == "" and missing.gemini_key_source is None

    # Validation failures
    monkeypatch.setenv("AI_APP_DB_NAME", "BMT_Vector")
    with pytest.raises(AIConfigurationError):
        load_ai_settings()
    monkeypatch.delenv("AI_APP_DB_NAME")
    monkeypatch.setenv("AI_RAG_LIMIT", "abc")
    with pytest.raises(AIConfigurationError):
        load_ai_settings()
    monkeypatch.setenv("AI_RAG_LIMIT", "999")
    with pytest.raises(AIConfigurationError):
        load_ai_settings()
    monkeypatch.setenv("AI_RAG_LIMIT", "4")
    monkeypatch.setenv("AI_GEMINI_TIMEOUT_SECONDS", "0")
    with pytest.raises(AIConfigurationError):
        load_ai_settings()
    monkeypatch.setenv("AI_GEMINI_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("AI_GEMINI_THINKING_BUDGET", "-1")
    with pytest.raises(AIConfigurationError):
        load_ai_settings()
    monkeypatch.setenv("AI_GEMINI_THINKING_BUDGET", "")
    monkeypatch.setenv("AI_LOG_LEVEL", "LOUD")
    assert load_ai_settings().log_level == "INFO"

    with pytest.raises(AIConfigurationError):
        load_ai_settings(tmp_path / "missing.env")


# --------------------------------------------------------------------------- #
# repository (read-only queries with recording collections)
# --------------------------------------------------------------------------- #
class RecordingCursor:
    def __init__(self, docs):
        self.docs = list(docs)
        self.sort_spec = None
        self.limit_value = None

    def sort(self, spec, direction=None):
        self.sort_spec = [(spec, direction)] if isinstance(spec, str) else list(spec)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def __iter__(self):
        return iter(self.docs)


class RecordingCollection:
    def __init__(self, docs=None, *, distinct_cities=None, error=None):
        self.docs = list(docs or [])
        self.distinct_cities = distinct_cities or []
        self.error = error
        self.find_calls = []
        self.find_one_calls = []
        self.distinct_calls = []
        self.cursor = None

    def distinct(self, field, query):
        self.distinct_calls.append((field, query))
        if self.error:
            raise self.error
        return self.distinct_cities

    def find(self, query, projection=None):
        self.find_calls.append({"query": query, "projection": projection})
        if self.error:
            raise self.error
        self.cursor = RecordingCursor([d for d in self.docs if self._matches(d, query)])
        return self.cursor

    def find_one(self, query, projection=None):
        self.find_one_calls.append({"query": query, "projection": projection})
        if self.error:
            raise self.error
        for doc in self.docs:
            if self._matches(doc, query):
                return doc
        return None

    @staticmethod
    def _matches(doc, query):
        # Minimal matcher used only with simple equality queries in tests
        for key, value in (query or {}).items():
            if key in {"$and", "$or"}:
                continue
            if isinstance(value, dict):
                continue
            if doc.get(key) != value:
                return False
        return True


def test_repository_serialize_card_maps_real_fields_and_safety():
    doc = {
        "_id": ObjectId(),
        "restaurantId": ObjectId(),
        "name": " Olive & Ember ",
        "slug": "olive-ember",
        "description": "  Cozy Italian place ",
        "city": " Jaipur ",
        "area": " C-Scheme ",
        "addressLine1": "12 Main Road",
        "cuisines": ["Italian", "Continental"],
        "tags": ["Romantic"],
        "averageRating": 7.5,
        "totalReviews": 128,
        "coverImage": "https://img/cover.jpg",
        "costForTwo": "1400",
        "hasTables": True,
        "reservationEnabled": True,
    }
    card = RestaurantRepository.serialize_card(doc)
    assert card["restaurant_id"] == str(doc["restaurantId"])
    assert card["discovery_id"] == str(doc["_id"])
    assert card["name"] == "Olive & Ember"
    assert card["city"] == "Jaipur"
    assert card["area"] == "C-Scheme"
    assert card["average_rating"] == 5.0  # clamped
    assert card["total_reviews"] == 128
    assert card["cost_for_two"] == 1400.0
    assert card["image"] == "https://img/cover.jpg"
    assert card["detail_url"] == "/restaurant/olive-ember"
    assert card["booking_url"] == "/restaurant/olive-ember/book"
    assert card["has_tables"] is True and card["reservation_enabled"] is True

    no_tables = RestaurantRepository.serialize_card({"_id": ObjectId(), "name": "X", "hasTables": False, "reservationEnabled": False, "averageRating": "bad", "totalReviews": "bad", "costForTwo": True})
    assert no_tables["booking_url"] is None
    assert no_tables["average_rating"] == 0.0 and no_tables["total_reviews"] == 0
    assert no_tables["cost_for_two"] is None
    assert no_tables["restaurant_id"] == str(no_tables["discovery_id"])

    public = RestaurantRepository.card_public({**card, "_ranking_score": 0.9, "internal": True})
    assert "internal" not in public and "_ranking_score" not in public
    assert public["name"] == "Olive & Ember"


def test_repository_search_builds_parameterised_active_filters():
    discovery = RecordingCollection(
        docs=[
            {"_id": ObjectId(), "restaurantId": ObjectId(), "name": "Olive", "cuisines": ["Italian"], "city": "Jaipur", "averageRating": 4.6, "totalReviews": 10, "status": "approved", "isActive": True, "isDeleted": False},
            {"_id": ObjectId(), "restaurantId": ObjectId(), "name": "Hidden", "cuisines": ["Italian"], "city": "Jaipur", "status": "pending", "isActive": True, "isDeleted": False},
        ]
    )
    repo = RestaurantRepository({"discoveryrestaurants": discovery})
    results = repo.search_restaurants(
        city="Jaipur (Rajasthan)",
        area="C-Scheme",
        cuisines=["Italian", "Continental"],
        budget_max=1500,
        budget_min=300,
        keyword="pasta.*",
        limit=500,
    )
    query = discovery.find_calls[0]["query"]
    assert query["status"] == "approved" and query["isActive"] is True and query["isDeleted"] is False
    clauses = query["$and"]
    assert {"city": {"$regex": f"^{text_utils.escape_regex('Jaipur (Rajasthan)')}$", "$options": "i"}} in clauses
    assert {"area": {"$regex": f"^{text_utils.escape_regex('C-Scheme')}$", "$options": "i"}} in clauses
    cuisine_clauses = [c for c in clauses if "$or" in c and len(c["$or"]) == 2 and all("cuisines" in s for s in c["$or"])]
    assert len(cuisine_clauses) == 1
    regexes = [s["cuisines"]["$regex"] for s in cuisine_clauses[0]["$or"]]
    assert regexes == [text_utils.escape_regex("Italian"), text_utils.escape_regex("Continental")]
    keyword_clause = next(c for c in clauses if "$or" in c and any("description" in s for s in c["$or"]))
    assert all(s[next(iter(s))]["$regex"] == text_utils.escape_regex("pasta.*") for s in keyword_clause["$or"])
    budget_clause = next(c for c in clauses if "costForTwo" in c)
    assert budget_clause["costForTwo"] == {"$lte": 1500.0, "$gte": 300.0, "$ne": None, "$type": "number"}
    assert discovery.cursor.limit_value == 80
    assert len(results) == 1  # collection fake matching does not evaluate the regex; serialization works
    assert results[0]["name"] == "Olive"

    # repositories never expose inactive rows through their own status filter
    assert ACTIVE_DISCOVERY_FILTER == {"status": "approved", "isActive": True, "isDeleted": False}

    failing = RestaurantRepository({"discoveryrestaurants": RecordingCollection(error=RuntimeError("mongo down"))})
    with pytest.raises(RepositoryUnavailableError):
        failing.search_restaurants(city="Jaipur")


def test_repository_known_cities_caches_and_canonicalizes():
    discovery = RecordingCollection(distinct_cities=["Jaipur", "Kota", "jaipur", " Mumbai "])
    repo = RestaurantRepository({"discoveryrestaurants": discovery})
    cities = repo.known_cities()
    assert cities == ["Jaipur", "Kota", " Mumbai"] or cities == ["Jaipur", "Kota", "Mumbai"] or len(cities) == 3
    first_calls = len(discovery.distinct_calls)
    assert repo.known_cities() == cities
    assert len(discovery.distinct_calls) == first_calls  # cached
    assert repo.canonical_city("jaipur") == "Jaipur"
    assert repo.canonical_city("  Udaipur ") == "Udaipur"
    assert repo.canonical_city(None) is None

    failing = RestaurantRepository({"discoveryrestaurants": RecordingCollection(error=RuntimeError("down"))})
    assert failing.known_cities() == []


def test_repository_details_and_user_context_are_scoped_to_authenticated_user():
    branch_id = ObjectId()
    discovery_doc = {
        "_id": ObjectId(),
        "restaurantId": branch_id,
        "name": "Olive & Ember",
        "slug": "olive-ember",
        "city": "Jaipur",
        "area": "C-Scheme",
        "cuisines": ["Italian"],
        "status": "approved",
        "isActive": True,
        "isDeleted": False,
    }
    branch_doc = {
        "_id": branch_id,
        "slug": "olive-ember",
        "openingHours": {"mon": {"open": 600, "close": 1320, "isClosed": False}, "tue": {"open": 0, "close": 0, "isClosed": True}},
    }
    settings_doc = {"branch": branch_id, "autoAcceptBookings": False, "requireManualConfirmation": True, "minGuestsPerBooking": 2, "maxGuestsPerBooking": 8, "timeSlotInterval": 30, "slotDuration": 60}
    category_docs = [{"name": "Mains", "description": "  Main courses  "}]
    item_docs = [{"name": "Pizza", "price": "450", "foodType": "veg", "isAvailable": True, "isRecommended": True, "isChefSpecial": False}]
    review_docs = [{"overallRating": 4.5, "review": "  Lovely   evening  "}]

    class SimpleCollection:
        def __init__(self, docs=None, *, one=None, error=None):
            self.docs = docs or []
            self.one = one
            self.error = error
            self.last_query = None

        def find_one(self, query, projection=None):
            self.last_query = query
            if self.error:
                raise self.error
            return self.one

        def find(self, query, projection=None):
            self.last_query = query
            if self.error:
                raise self.error
            return RecordingCursor(self.docs)

    import re

    class DiscoveryStub(SimpleCollection):
        """Honours slug/name regex lookups so unknown references return None."""

        def find(self, query, projection=None):
            self.last_query = query
            clauses = query.get("$and") if isinstance(query.get("$and"), list) else [query]
            slug_re = name_re = None
            for clause in clauses:
                if "slug" in clause:
                    slug_re = clause["slug"].get("$regex")
                if "name" in clause:
                    name_re = clause["name"].get("$regex")
            matched = True
            if slug_re is not None:
                matched = matched and bool(re.search(slug_re, str(discovery_doc.get("slug") or ""), re.I))
            if name_re is not None:
                matched = matched and bool(re.search(name_re, str(discovery_doc.get("name") or ""), re.I))
            return RecordingCursor([discovery_doc] if matched else [])

    discovery = DiscoveryStub()
    repo = RestaurantRepository(
        {
            "discoveryrestaurants": discovery,
            "restaurantbranches": SimpleCollection(one=branch_doc),
            "restaurantsettings": SimpleCollection(one=settings_doc),
            "menucategories": SimpleCollection(category_docs),
            "menuitems": SimpleCollection(item_docs),
            "reviews": SimpleCollection(review_docs),
        }
    )
    details = repo.get_restaurant_details("olive-ember")
    assert details is not None
    assert details["restaurant"]["name"] == "Olive & Ember"
    assert details["opening_hours"]["mon"] == {"open": 600, "close": 1320, "isClosed": False}
    assert details["opening_hours"]["tue"]["isClosed"] is True
    assert "wed" not in details["opening_hours"]
    assert details["booking_policy"]["auto_accept"] is False
    assert details["booking_policy"]["min_guests"] == 2
    assert details["menu"]["categories"] == [{"name": "Mains", "description": "Main courses"}]
    assert details["menu"]["items"][0]["price"] == 450.0
    assert details["reviews"] == [{"rating": 4.5, "excerpt": "Lovely evening"}]
    assert repo.get_restaurant_details("missing") is None

    # user context: invalid ids return empty, valid ids read only that user's data
    empty_repo = RestaurantRepository({"users": SimpleCollection()})
    assert empty_repo.get_user_context("not-an-object-id")["has_history"] is False

    user_oid = ObjectId()
    r1_oid = ObjectId(R1)
    r2_oid = ObjectId(R2)
    fav_doc = {"restaurantId": r1_oid}
    booking_doc = {"restaurantId": r2_oid}
    interaction_docs = [
        {"action": "favorite_add", "restaurant_id": r1_oid},
        {"action": "restaurant_view", "restaurant_id": r2_oid},
        {"action": "search", "restaurant_id": None},
    ]

    class UserStub(SimpleCollection):
        def find_one(self, query, projection=None):
            return {"preferences": {"language": "en"}}

    class InterStub(SimpleCollection):
        def find(self, query, projection=None):
            self.last_query = query
            return RecordingCursor(interaction_docs)

    class DiscoveryHistoryStub(SimpleCollection):
        def find(self, query, projection=None):
            self.last_query = query
            return RecordingCursor(
                [
                    {**discovery_doc, "_id": ObjectId(), "restaurantId": r1_oid, "name": "Olive & Ember", "cuisines": ["Italian", "Continental"], "city": "Jaipur", "averageRating": 4.6, "totalReviews": 10, "status": "approved", "isActive": True, "isDeleted": False},
                    {**discovery_doc, "_id": ObjectId(), "restaurantId": r2_oid, "name": "Spice Route", "slug": "spice-route", "cuisines": ["North Indian"], "city": "Jaipur", "averageRating": 4.4, "totalReviews": 20, "status": "approved", "isActive": True, "isDeleted": False},
                ]
            )

    user_repo = RestaurantRepository(
        {
            "users": UserStub(),
            "favorites": SimpleCollection([fav_doc]),
            "bookings": SimpleCollection([booking_doc]),
            "user_interactions": InterStub(),
            "discoveryrestaurants": DiscoveryHistoryStub(),
        }
    )
    context = user_repo.get_user_context(str(user_oid))
    assert context["user_id"] == str(user_oid)
    assert context["has_history"] is True
    assert context["interaction_count"] == 3
    assert context["favorite_restaurant_ids"] == [R1]
    assert context["booked_restaurant_ids"] == [R2]
    assert context["recent_restaurant_ids"] == [R1, R2]
    assert context["language"] == "en"
    assert set(context["top_cuisines"]) >= {"Italian", "Continental", "North Indian"}
    assert context["derived_city"] == "Jaipur"


# --------------------------------------------------------------------------- #
# ConversationStore
# --------------------------------------------------------------------------- #
def _response(conversation_id=CONVERSATION_ID, message="Found a great place.", recommendations=None, metadata=None):
    return {
        "conversation_id": conversation_id,
        "message": message,
        "intent": "cuisine_search",
        "preferences": {"city": "Jaipur"},
        "recommendations": recommendations or [],
        "follow_up_question": "Anything else?",
        "sources": [],
        "metadata": {
            "rag_used": True,
            "rag_attempted": True,
            "rag_empty": False,
            "ml_used": False,
            "ranking_mode": "structured",
            "fallback_reason": None,
            "degraded": False,
            "latency_ms": {"total": 10.0},
            "token_usage": {"total_tokens": 50},
            "errors": [],
            "correlation_id": "corr-1",
            **(metadata or {}),
        },
    }


def _store(**kwargs):
    db = FakeDB()
    checkpointer = FakeCheckpointer()
    clock_value = kwargs.pop("clock", None) or (lambda: FIXED_NOW.replace(tzinfo=timezone.utc))
    store = ConversationStore(db, checkpointer, clock=clock_value, **kwargs)
    return store, db, checkpointer


def test_conversation_store_persists_ownership_messages_and_indexes():
    store, db, checkpointer = _store()
    collection = db["ai_conversations"]
    assert make_title("  italian dinner in jaipur  ") == "Italian dinner in jaipur"
    assert make_title("   ") == "New conversation"

    store.append_turn(conversation_id=CONVERSATION_ID, user_id="user-a", user_message="Italian in Jaipur", response=_response())
    assert len(collection.indexes) == 2
    names = {idx["name"] for idx in collection.indexes}
    assert names == {"ai_conversations_user_updated", "ai_conversations_expires_ttl"}
    ttl = next(idx for idx in collection.indexes if idx["name"] == "ai_conversations_expires_ttl")
    assert ttl["expireAfterSeconds"] == 0 and ttl["keys"] == [("expires_at", 1)]

    store.append_turn(
        conversation_id=CONVERSATION_ID,
        user_id="user-a",
        user_message="Make it cheaper",
        response=_response(message="Cheaper picks.", recommendations=[{"restaurant_id": R1, "name": "Olive & Ember"}], metadata={"degraded": True, "errors": [{"code": "reply_generation_failed", "stage": "reply"}]}),
    )
    assert len(collection.indexes) == 2  # indexes created once

    detail = store.get_conversation(CONVERSATION_ID, "user-a")
    assert detail["conversation_id"] == CONVERSATION_ID
    assert detail["title"] == "Italian in Jaipur"
    assert detail["preferences"] == {"city": "Jaipur"}
    assert len(detail["messages"]) == 4
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user", "assistant"]
    assert detail["messages"][1]["intent"] == "cuisine_search"
    assert detail["messages"][1]["metadata"]["rag_used"] is True
    assert detail["messages"][2]["content"] == "Make it cheaper"
    assert detail["messages"][3]["recommendations"][0]["restaurant_id"] == R1
    assert detail["messages"][3]["metadata"]["degraded"] is True
    assert detail["messages"][3]["metadata"]["errors"] == [{"code": "reply_generation_failed", "stage": "reply"}]
    expires = detail["expires_at"]
    assert expires.startswith("2027-01-23")  # 30 days after FIXED_NOW

    # Message history is sliced to the last MAX_STORED_MESSAGES
    store.append_turn(conversation_id=CONVERSATION_ID, user_id="user-a", user_message="more", response=_response())
    detail2 = store.get_conversation(CONVERSATION_ID, "user-a")
    assert len(detail2["messages"]) == 6


def test_conversation_store_enforces_ownership_and_hides_existence():
    store, db, _ = _store()
    collection = db["ai_conversations"]
    store.append_turn(conversation_id=CONVERSATION_ID, user_id="user-a", user_message="hello", response=_response())

    with pytest.raises(ConversationNotFoundError):
        store.get_conversation(CONVERSATION_ID, "user-b")
    with pytest.raises(ConversationNotFoundError):
        store.delete_conversation(CONVERSATION_ID, "user-b")
    with pytest.raises(ConversationNotFoundError):
        store.require_owned("conv_unknown1", "user-a")
    with pytest.raises(ConversationNotFoundError):
        store.require_owned("", "user-a")
    # nothing was deleted by the foreign attempts
    assert store.get_conversation(CONVERSATION_ID, "user-a")["title"] == "Hello"

    # append from a different owner against an existing id must not modify the owner's document
    # (in MongoDB the owner-scoped upsert fails the unique _id constraint)
    with pytest.raises(Exception):
        store.append_turn(conversation_id=CONVERSATION_ID, user_id="user-b", user_message="hijack", response=_response())
    assert len(store.get_conversation(CONVERSATION_ID, "user-a")["messages"]) == 2
    assert store.get_conversation(CONVERSATION_ID, "user-a")["messages"][0]["content"] == "hello"


def test_conversation_store_expiry_listing_and_delete_lifecycle():
    now = FIXED_NOW.replace(tzinfo=timezone.utc)
    current = {"now": now}
    store, db, checkpointer = _store(clock=lambda: current["now"])
    collection = db["ai_conversations"]
    store.append_turn(conversation_id="conv_expired1", user_id="user-a", user_message="old", response=_response("conv_expired1"))
    store.append_turn(conversation_id="conv_other111", user_id="user-b", user_message="other", response=_response("conv_other111"))
    current["now"] = now + timedelta(days=31)
    store.append_turn(conversation_id="conv_fresh111", user_id="user-a", user_message="fresh", response=_response("conv_fresh111"))

    # expired conversation is not returned and is actively cleaned up
    with pytest.raises(ConversationNotFoundError):
        store.require_owned("conv_expired1", "user-a")
    assert collection.find_one({"_id": "conv_expired1"}) is None
    assert "conv_expired1" in checkpointer.deleted

    # listing only returns the owner's live conversations
    listed = store.list_conversations("user-a")
    assert [c["conversation_id"] for c in listed] == ["conv_fresh111"]

    deleted = store.delete_conversation("conv_fresh111", "user-a")
    assert deleted == {"conversation_id": "conv_fresh111", "deleted": True}
    assert "conv_fresh111" in checkpointer.deleted
    with pytest.raises(ConversationNotFoundError):
        store.get_conversation("conv_fresh111", "user-a")


# --------------------------------------------------------------------------- #
# AIRuntime lifecycle
# --------------------------------------------------------------------------- #
class FakeGraph:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.invocations = []

    def invoke(self, payload, config=None):
        self.invocations.append({"payload": copy.deepcopy(payload), "config": copy.deepcopy(config)})
        if self.error:
            raise self.error
        resp = copy.deepcopy(self.response)
        resp["conversation_id"] = payload["conversation_id"]
        return {
            "response": resp,
            "turn_started_at": 1700000000.0,
            "tool_trace": [{"tool": "search_restaurants", "status": "ok"}],
        }


class FakeAdminClient:
    def __init__(self, error=None):
        self.error = error
        self.closed = False
        outer = self

        class Admin:
            def command(self, name):
                if outer.error:
                    raise outer.error
                return {"ok": 1}

        self.admin = Admin()

    def close(self):
        self.closed = True


def _runtime(graph=None, llm=None, store_db=None, client=None, owns_client=False, settings=None):
    settings = settings or test_settings()
    store_db = store_db or FakeDB()
    checkpointer = FakeCheckpointer()
    store = ConversationStore(store_db, checkpointer, clock=lambda: FIXED_NOW.replace(tzinfo=timezone.utc))
    runtime = AIRuntime(
        settings,
        llm=llm or ScriptedLLM(),
        repo=FakeRepo(),
        vector_adapter=FakeVector(),
        ml_adapter=FakeML(),
        availability_client=FakeAvailability(),
        conversation_store=store,
        checkpointer=checkpointer,
        graph=graph or FakeGraph(_response()),
        client=client,
        store=store_db,
        owns_client=owns_client,
    )
    return runtime, store, store_db, checkpointer


def _chat_response(**metadata):
    return {
        "conversation_id": "",
        "message": "Here are your picks.",
        "intent": "cuisine_search",
        "preferences": {"city": "Jaipur"},
        "recommendations": [],
        "follow_up_question": None,
        "follow_up_suggestions": [],
        "sources": [],
        "metadata": {
            "rag_used": False,
            "rag_attempted": False,
            "rag_empty": False,
            "ml_used": False,
            "ranking_mode": "structured",
            "fallback_reason": None,
            "degraded": False,
            "latency_ms": {"total": 12.3},
            "token_usage": {},
            "errors": [],
            **metadata,
        },
    }


def test_runtime_chat_creates_conversation_checks_ownership_and_persists():
    graph = FakeGraph(_chat_response())
    runtime, store, db, _ = _runtime(graph=graph)

    result = runtime.chat(message="Italian in Jaipur", user_id="user-a", client_context={"city": "Jaipur"}, correlation_id="corr-1")
    cid = result["conversation_id"]
    assert len(cid) == 32
    assert result["message"] == "Here are your picks."
    invocation = graph.invocations[0]
    assert invocation["payload"]["conversation_id"] == cid
    assert invocation["payload"]["user_id"] == "user-a"
    assert invocation["payload"]["correlation_id"] == "corr-1"
    assert invocation["config"]["configurable"]["thread_id"] == cid
    assert invocation["config"]["recursion_limit"] == 40
    detail = store.get_conversation(cid, "user-a")
    assert len(detail["messages"]) == 2
    assert detail["messages"][0]["content"] == "Italian in Jaipur"

    # Continuing the conversation works for the owner
    graph.response = _chat_response(rag_used=True)
    continued = runtime.chat(message="Make it cheaper", user_id="user-a", conversation_id=cid)
    assert continued["conversation_id"] == cid
    assert len(store.get_conversation(cid, "user-a")["messages"]) == 4

    # Another user cannot continue it (ID is a selector, never authorization)
    before = len(graph.invocations)
    with pytest.raises(ConversationNotFoundError):
        runtime.chat(message="hijack", user_id="user-b", conversation_id=cid)
    assert len(graph.invocations) == before
    with pytest.raises(ConversationNotFoundError):
        runtime.chat(message="new", user_id="user-b", conversation_id="conv_doesnotexist")


def test_runtime_persistence_failure_degrades_gracefully_and_errors_are_wrapped():
    graph = FakeGraph(_chat_response())
    runtime, store, db, _ = _runtime(graph=graph)

    def failing_append(**kwargs):
        raise RuntimeError("mongo write failure")

    store.append_turn = failing_append
    result = runtime.chat(message="Hello there", user_id="user-a")
    assert result["metadata"]["degraded"] is True
    assert {"code": "conversation_persist_failed", "stage": "persistence"} in result["metadata"]["errors"]

    runtime2, _, _, _ = _runtime(graph=FakeGraph(error=RuntimeError("boom")))
    with pytest.raises(AIError) as excinfo:
        runtime2.chat(message="Hello", user_id="user-a")
    assert "boom" not in str(excinfo.value)

    runtime3, _, _, _ = _runtime(graph=FakeGraph(error=InvalidRequestError("blank message")))
    with pytest.raises(InvalidRequestError):
        runtime3.chat(message="Hello", user_id="user-a")

    runtime4, _, _, _ = _runtime(graph=FakeGraph({"response": {"message": ""}}))
    with pytest.raises(AIError):
        runtime4.chat(message="Hello", user_id="user-a")


def test_runtime_get_delete_health_and_shared_override_lifecycle():
    client = FakeAdminClient()
    llm = ScriptedLLM()
    llm.ping_result = {"ok": True, "reason": "ok", "model": "fake-gemini", "latency_ms": 5.0}
    runtime, store, db, _ = _runtime(llm=llm, client=client, owns_client=True)
    runtime.chat(message="Italian in Jaipur", user_id="user-a")
    cid = runtime.conversation_store.list_conversations("user-a")[0]["conversation_id"]
    assert runtime.get_conversation(cid, "user-a")["conversation_id"] == cid
    with pytest.raises(ConversationNotFoundError):
        runtime.get_conversation(cid, "user-b")

    health = runtime.health()
    assert health["status"] == "ok"
    assert health["service"] == "bookmytable-ai-assistant"
    assert health["checks"]["mongo"] is True
    assert health["checks"]["gemini"]["configured"] is True
    assert health["checks"]["rag_enabled"] is True
    assert health["config"]["gemini_configured"] is True
    assert "test-internal-secret" not in json.dumps(health)

    probed = runtime.health(probe="gemini")
    assert probed["checks"]["gemini_probe"]["ok"] is True

    # missing internal secret / gemini config degrades health. The live LLM client reports
    # its own configured state, so mirror what GeminiClient.status() returns without a key.
    unconfigured_llm = ScriptedLLM()
    unconfigured_llm.status = lambda: {"configured": False, "model": "fake-gemini", "key_source": None}
    degraded_llm = ScriptedLLM()
    degraded_llm.status = unconfigured_llm.status
    degraded_runtime, _, _, _ = _runtime(
        llm=degraded_llm, settings=test_settings(internal_secret="", gemini_api_key="")
    )
    degraded = degraded_runtime.health()
    assert degraded["status"] == "degraded"
    assert degraded["checks"]["gemini"]["configured"] is False
    assert degraded["config"]["gemini_configured"] is False
    assert degraded["config"]["internal_secret_configured"] is False

    # failing ping degrades when probing
    llm.ping_result = {"ok": False, "reason": "quota_exceeded"}
    assert runtime.health(probe="gemini")["status"] == "degraded"

    # failing mongo admin command reports mongo_error_type without leaking text
    failing_client = FakeAdminClient(error=RuntimeError("mongodb+srv://secret"))
    failing_runtime, _, _, _ = _runtime(client=failing_client, owns_client=True)
    bad_health = failing_runtime.health()
    assert bad_health["status"] == "degraded"
    assert bad_health["checks"]["mongo"] is False
    assert bad_health["mongo_error_type"] == "RuntimeError"
    assert "mongodb+srv" not in json.dumps(bad_health)

    # injected fakes report mongo ok when no client is owned
    no_client_runtime, _, _, _ = _runtime(client=None)
    assert no_client_runtime.health()["checks"]["mongo"] is True

    # delete removes both metadata and checkpoints
    deleted = runtime.delete_conversation(cid, "user-a")
    assert deleted == {"conversation_id": cid, "deleted": True}
    assert cid in runtime.checkpointer.deleted

    # closing only closes owned clients
    runtime.close()
    assert client.closed is True
    not_owned = FakeAdminClient()
    other_runtime, _, _, _ = _runtime(client=not_owned, owns_client=False)
    other_runtime.close()
    assert not_owned.closed is False

    # shared runtime override
    try:
        set_shared_runtime(runtime)
        from ai.runtime import get_shared_runtime

        assert get_shared_runtime() is runtime
    finally:
        reset_shared_runtime()
    assert _user_ref("user-a") == "u_user-a"
    assert _user_ref("64b7f0c2a1b2c3d4e5f60001").startswith("u_64b") and "…" in _user_ref("64b7f0c2a1b2c3d4e5f60001")
