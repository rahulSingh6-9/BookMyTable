"""FastAPI route tests for the AI assistant endpoints (all fakes, no live services).

Routes under test (mounted by ``app.main``):
  POST   /ai/chat
  GET    /ai/conversations/{conversation_id}
  DELETE /ai/conversations/{conversation_id}
  GET    /ai/health

The runtime is injected through ``app.dependency_overrides[get_ai_runtime]`` so
nothing connects to MongoDB, Atlas, Gemini, torch or the Node backend.
"""
from __future__ import annotations

import re
from datetime import timezone

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from ai.config import AISettings
from ai.conversation_store import ConversationStore
from ai.errors import (
    AIConfigurationError,
    ConversationNotFoundError,
    GeminiUnavailableError,
    InvalidRequestError,
    RepositoryUnavailableError,
)
from ai.router import get_ai_runtime
from ai.runtime import AIRuntime
from ai_test_support import (
    CONVERSATION_ID,
    FIXED_NOW,
    R1,
    USER_ID,
    FakeAvailability,
    FakeDB,
    FakeML,
    FakeRepo,
    FakeVector,
    ScriptedLLM,
    build_test_graph,
    extraction,
    knowledge_doc,
    test_settings,
)
from app.main import app

SECRET = "test-internal-secret"
AUTH_HEADERS = {"X-Internal-Secret": SECRET, "X-User-Id": USER_ID}


class FakeAdminClient:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.closed = False
        outer = self

        class Admin:
            def command(self, name):
                assert name == "ping"
                if outer.error:
                    raise outer.error
                return {"ok": 1}

        self.admin = Admin()

    def close(self):
        self.closed = True


def _api_runtime(
    llm: ScriptedLLM | None = None,
    *,
    settings: AISettings | None = None,
    repo: FakeRepo | None = None,
    vector: FakeVector | None = None,
    ml: FakeML | None = None,
    availability: FakeAvailability | None = None,
    client=None,
) -> AIRuntime:
    settings = settings or test_settings()
    llm = llm or ScriptedLLM()
    checkpointer = InMemorySaver()
    repo = repo or FakeRepo()
    vector = vector or FakeVector()
    ml = ml or FakeML()
    availability = availability or FakeAvailability()
    graph, _ = build_test_graph(
        llm=llm,
        vector=vector,
        ml=ml,
        availability=availability,
        repo=repo,
        settings=settings,
        checkpointer=checkpointer,
    )
    db = FakeDB()
    store = ConversationStore(db, checkpointer, clock=lambda: FIXED_NOW.replace(tzinfo=timezone.utc))
    return AIRuntime(
        settings,
        llm=llm,
        repo=repo,
        vector_adapter=vector,
        ml_adapter=ml,
        availability_client=availability,
        conversation_store=store,
        checkpointer=checkpointer,
        graph=graph,
        client=client,
        store=db,
        owns_client=False,
    )


@pytest.fixture()
def api():
    """Install a runtime override and return a TestClient bound to the real app."""

    def _install(runtime) -> TestClient:
        app.dependency_overrides[get_ai_runtime] = lambda: runtime
        return TestClient(app, raise_server_exceptions=False)

    yield _install
    app.dependency_overrides.clear()


class _StubRuntime:
    """Minimal runtime surface for error-path tests."""

    def __init__(self, *, settings: AISettings | None = None, chat_error=None, get_error=None, delete_error=None, health_result=None):
        self.settings = settings or test_settings()
        self.chat_error = chat_error
        self.get_error = get_error
        self.delete_error = delete_error
        self.health_result = health_result or {"status": "ok", "service": "stub"}
        self.chat_calls: list[dict] = []
        self.health_calls: list[dict] = []

    def chat(self, **kwargs):
        self.chat_calls.append(kwargs)
        if self.chat_error is not None:
            raise self.chat_error
        raise AssertionError("stub chat should not be called without an error")

    def get_conversation(self, conversation_id, user_id):
        if self.get_error is not None:
            raise self.get_error
        return {"conversation_id": conversation_id, "title": "t", "created_at": "2026-12-24T10:00:00+00:00", "updated_at": "2026-12-24T10:00:00+00:00", "expires_at": "2027-01-23T10:00:00+00:00", "preferences": {}, "messages": []}

    def delete_conversation(self, conversation_id, user_id):
        if self.delete_error is not None:
            raise self.delete_error
        return {"conversation_id": conversation_id, "deleted": True}

    def health(self, *, probe=None):
        self.health_calls.append({"probe": probe})
        return dict(self.health_result)

    def close(self):
        pass


# =========================================================================== #
# Server-to-server authentication & identity
# =========================================================================== #
def test_ai_routes_require_internal_secret(api):
    client = api(_api_runtime())
    body = {"message": "Italian in Jaipur"}

    for path, method in (
        ("/ai/chat", "post"),
        (f"/ai/conversations/{CONVERSATION_ID}", "get"),
        (f"/ai/conversations/{CONVERSATION_ID}", "delete"),
        ("/ai/health", "get"),
    ):
        kwargs = {"headers": {"X-User-Id": USER_ID}}
        if method == "post":
            kwargs["json"] = body
        missing = getattr(client, method)(path, **kwargs)
        assert missing.status_code == 401, path
        assert missing.json() == {
            "success": False,
            "code": "unauthorized",
            "message": "Unauthorized AI service request.",
        }

    # Wrong secret on chat
    wrong = client.post("/ai/chat", json=body, headers={"X-Internal-Secret": "not-the-secret", "X-User-Id": USER_ID})
    assert wrong.status_code == 401 and wrong.json()["code"] == "unauthorized"

    # Wrong secret is rejected before the body/user identity is even considered
    wrong_no_user = client.post("/ai/chat", json={}, headers={"X-Internal-Secret": "nope"})
    assert wrong_no_user.status_code == 401

    # A secret close in length/content never passes timing-safe comparison
    near = client.post("/ai/chat", json=body, headers={"X-Internal-Secret": SECRET[:-1] + "X", "X-User-Id": USER_ID})
    assert near.status_code == 401


def test_ai_routes_fail_closed_when_secret_not_configured(api):
    runtime = _StubRuntime(settings=test_settings(internal_secret=""))
    client = api(runtime)
    headers = {"X-Internal-Secret": "anything", "X-User-Id": USER_ID}

    response = client.get("/ai/health", headers=headers)
    assert response.status_code == 503
    assert response.json()["code"] == "ai_not_configured"
    response = client.post("/ai/chat", json={"message": "hi"}, headers=headers)
    assert response.status_code == 503 and response.json()["code"] == "ai_not_configured"
    # nothing reached the runtime
    assert runtime.chat_calls == [] and runtime.health_calls == []


def test_rejected_auth_does_not_initialise_runtime(monkeypatch):
    """Production wiring: auth is checked before get_shared_runtime is called.

    With no dependency override, rejected requests (missing/wrong secret) must
    return 401 without resolving ``Depends(get_ai_runtime)`` or constructing a
    runtime (MongoDB client, embedding model, checkpointer).
    """
    import app.dependencies as dependencies

    calls: list[str] = []

    def runtime_probe():
        calls.append("runtime")
        raise AIConfigurationError("runtime resolution reached")

    monkeypatch.setattr(app, "dependency_overrides", {})
    monkeypatch.setattr(dependencies, "get_shared_runtime", runtime_probe)
    monkeypatch.setattr(dependencies, "peek_shared_runtime", lambda: None)
    monkeypatch.setenv("AI_INTERNAL_SECRET", SECRET)
    client = TestClient(app, raise_server_exceptions=False)
    body = {"message": "hi"}

    rejected = [
        ("post", "/ai/chat", {"json": body, "headers": {"X-User-Id": USER_ID}}),
        ("post", "/ai/chat", {"json": body, "headers": {"X-Internal-Secret": "wrong", "X-User-Id": USER_ID}}),
        ("post", "/ai/chat/stream", {"json": body, "headers": {}}),
        ("post", "/ai/chat/stream", {"json": body, "headers": {"X-Internal-Secret": "wrong"}}),
        ("get", f"/ai/conversations/{CONVERSATION_ID}", {"headers": {"X-Internal-Secret": "wrong"}}),
        ("delete", f"/ai/conversations/{CONVERSATION_ID}", {"headers": {}}),
        ("get", "/ai/health", {"headers": {"X-Internal-Secret": "wrong"}}),
        ("get", "/ai/health", {"headers": {}}),
    ]
    for method, path, kwargs in rejected:
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 401, (method, path, response.text)
        assert response.json()["code"] == "unauthorized"
    assert calls == []

    # With the correct secret, the route (not auth) reaches runtime resolution.
    response = client.post("/ai/chat", json=body, headers=AUTH_HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "ai_not_configured"
    assert calls == ["runtime"]


def test_ai_user_identity_header_is_validated(api):
    runtime = _StubRuntime(chat_error=AssertionError("should not be reached"))
    client = api(runtime)

    for headers in (
        {"X-Internal-Secret": SECRET},  # missing
        {"X-Internal-Secret": SECRET, "X-User-Id": "   "},  # blank
        {"X-Internal-Secret": SECRET, "X-User-Id": "user with space"},
        {"X-Internal-Secret": SECRET, "X-User-Id": "bad/user"},
        {"X-Internal-Secret": SECRET, "X-User-Id": "x" * 65},
    ):
        response = client.post("/ai/chat", json={"message": "hi"}, headers=headers)
        assert response.status_code == 400, headers
        assert response.json()["code"] == "invalid_request"
        response = client.get(f"/ai/conversations/{CONVERSATION_ID}", headers=headers)
        assert response.status_code == 400
    assert runtime.chat_calls == []


def test_chat_request_body_cannot_supply_identity_or_malformed_fields(api):
    runtime = _StubRuntime(chat_error=AssertionError("should not be reached"))
    client = api(runtime)

    bad_payloads = [
        {"message": "hi", "user_id": "victim"},  # identity in body is forbidden
        {"message": "hi", "userId": "victim"},
        {"message": "hi", "extra": 1},
        {"message": ""},
        {"message": "   \n\t "},
        {"message": "hi", "conversation_id": "bad id!"},
        {"message": "hi", "conversation_id": "short"},
        {"message": "hi", "client_context": {"city": "Jaipur", "user_id": "victim"}},
        {"message": "hi", "client_context": "Jaipur"},
        {"message": "hi", "client_context": {"city": "x" * 200}},
        {"conversation_id": CONVERSATION_ID},
    ]
    for payload in bad_payloads:
        response = client.post("/ai/chat", json=payload, headers=AUTH_HEADERS)
        assert response.status_code == 422, payload
    assert runtime.chat_calls == []


def test_chat_forwards_only_header_identity_and_sanitized_correlation_id(api):
    runtime = _StubRuntime(chat_error=GeminiUnavailableError("boom", reason="quota_exceeded"))
    client = api(runtime)

    response = client.post(
        "/ai/chat",
        json={"message": "Italian in Jaipur", "client_context": {"city": "Jaipur"}},
        headers={**AUTH_HEADERS, "X-Correlation-Id": "corr-safe-123"},
    )
    assert response.status_code == 503
    assert len(runtime.chat_calls) == 1
    call = runtime.chat_calls[0]
    assert call["user_id"] == USER_ID
    assert call["message"] == "Italian in Jaipur"
    assert call["client_context"] == {"city": "Jaipur", "area": None}
    assert call["correlation_id"] == "corr-safe-123"
    assert call["conversation_id"] is None

    # Unsafe correlation ids are dropped and replaced with a random hex id
    client.post(
        "/ai/chat",
        json={"message": "hi"},
        headers={**AUTH_HEADERS, "X-Correlation-Id": "bad corr id!"},
    )
    generated = runtime.chat_calls[-1]["correlation_id"]
    assert re.fullmatch(r"[a-f0-9]{32}", generated)


# =========================================================================== #
# End-to-end API behaviour with the real runtime + fakes
# =========================================================================== #
def test_chat_end_to_end_persists_conversation_and_enforces_ownership(api):
    llm = ScriptedLLM(
        [
            extraction("cuisine_search", city="Jaipur", cuisines=["Italian"]),
            extraction("restaurant_details", restaurant_reference="Olive & Ember"),
        ]
    )
    runtime = _api_runtime(llm=llm)
    client = api(runtime)

    first = client.post(
        "/ai/chat",
        json={"message": "Find Italian restaurants in Jaipur", "client_context": {"city": "Jaipur"}},
        headers=AUTH_HEADERS,
    )
    assert first.status_code == 200, first.text
    data = first.json()
    cid = data["conversation_id"]
    assert re.fullmatch(r"[a-f0-9]{32}", cid)
    assert data["intent"] == "cuisine_search"
    assert data["message"].startswith("I found 1 verified option(s)")
    assert [c["restaurant_id"] for c in data["recommendations"]] == [R1]
    card = data["recommendations"][0]
    assert card["name"] == "Olive & Ember"
    assert card["detail_url"] == "/restaurant/olive-ember"
    assert card["booking_url"] == "/restaurant/olive-ember/book"
    assert card["score_source"] == "structured_fallback"
    assert data["metadata"]["rag_used"] is False and data["metadata"]["ml_used"] is False
    assert data["metadata"]["degraded"] is False
    assert re.fullmatch(r"[a-f0-9]{32}", data["metadata"]["correlation_id"])  # generated when absent
    assert data["metadata"]["latency_ms"]["total"] > 0
    assert data["metadata"]["token_usage"] == {"prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240}
    assert data["sources"] == [{"type": "database", "chunk_id": None, "restaurant_id": None, "restaurant_name": None, "source_type": None, "score": None}]

    # Conversation GET returns the full turn for the owner only
    owner = client.get(f"/ai/conversations/{cid}", headers=AUTH_HEADERS)
    assert owner.status_code == 200, owner.text
    detail = owner.json()
    assert detail["conversation_id"] == cid
    assert detail["title"] == "Find Italian restaurants in Jaipur"
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][0]["content"] == "Find Italian restaurants in Jaipur"
    assert detail["messages"][1]["intent"] == "cuisine_search"
    assert detail["messages"][1]["recommendations"][0]["restaurant_id"] == R1
    assert detail["preferences"]["city"] == "Jaipur"

    # Another authenticated user cannot read, continue or delete the conversation
    other_headers = {"X-Internal-Secret": SECRET, "X-User-Id": "user-other"}
    assert client.get(f"/ai/conversations/{cid}", headers=other_headers).status_code == 404
    hijack = client.post("/ai/chat", json={"message": "Tell me more", "conversation_id": cid}, headers=other_headers)
    assert hijack.status_code == 404
    assert hijack.json()["code"] == "conversation_not_found"
    assert client.delete(f"/ai/conversations/{cid}", headers=other_headers).status_code == 404

    # Same conversation continues with server-held state for the owner
    second = client.post(
        "/ai/chat",
        json={"message": "Tell me about the first one", "conversation_id": cid},
        headers={**AUTH_HEADERS, "X-Correlation-Id": "corr-second"},
    )
    assert second.status_code == 200, second.text
    second_data = second.json()
    assert second_data["conversation_id"] == cid
    assert second_data["intent"] == "restaurant_details"
    assert [c["restaurant_id"] for c in second_data["recommendations"]] == [R1]
    assert second_data["metadata"]["correlation_id"] == "corr-second"
    # The second turn saw the earlier conversation from the LangGraph checkpoint
    assert llm.extract_contexts[1]["context"]["recent_messages"]
    assert client.get(f"/ai/conversations/{cid}", headers=AUTH_HEADERS).json()["messages"].__len__() == 4

    # Owner deletes the conversation: document + LangGraph checkpoint removed
    deleted = client.delete(f"/ai/conversations/{cid}", headers=AUTH_HEADERS)
    assert deleted.status_code == 200
    assert deleted.json() == {"conversation_id": cid, "deleted": True}
    assert client.get(f"/ai/conversations/{cid}", headers=AUTH_HEADERS).status_code == 404
    assert client.delete(f"/ai/conversations/{cid}", headers=AUTH_HEADERS).status_code == 404
    # The LangGraph thread checkpoint was deleted as well, so a recreated id starts clean
    assert cid not in getattr(runtime.checkpointer, "storage", {})


def test_ai_api_validation_for_path_and_query_params(api):
    client = api(_api_runtime())
    assert client.get("/ai/conversations/short", headers=AUTH_HEADERS).status_code == 422
    assert client.get("/ai/conversations/bad%20id%21", headers=AUTH_HEADERS).status_code == 422
    assert client.get("/ai/conversations/" + "x" * 65, headers=AUTH_HEADERS).status_code == 422
    assert client.get("/ai/health?probe=bogus", headers=AUTH_HEADERS).status_code == 422
    assert client.get("/ai/health?probe=", headers=AUTH_HEADERS).status_code == 422


def test_ai_health_reports_status_and_never_leaks_secrets(api):
    llm = ScriptedLLM()
    llm.ping_result = {"ok": True, "reason": "ok", "model": "fake-gemini", "latency_ms": 5.0}
    runtime = _api_runtime(llm=llm, client=FakeAdminClient())
    client = api(runtime)

    response = client.get("/ai/health", headers=AUTH_HEADERS)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["service"] == "bookmytable-ai-assistant"
    assert data["checks"]["mongo"] is True
    assert data["checks"]["gemini"]["configured"] is True
    assert data["checks"]["gemini"]["model"] == "fake-gemini"
    assert data["checks"]["rag_enabled"] is True
    assert data["checks"]["availability_bridge_configured"] is True
    assert data["config"]["gemini_configured"] is True
    assert data["config"]["internal_secret_configured"] is True
    assert "gemini_probe" not in data["checks"]  # no live probe without query param
    text = response.text
    assert SECRET not in text and "test-gemini-key" not in text and "mongodb://" not in text

    # probe=gemini runs the LLM ping
    probed = client.get("/ai/health?probe=gemini", headers=AUTH_HEADERS).json()
    assert probed["checks"]["gemini_probe"]["ok"] is True
    assert probed["status"] == "ok"

    # Failing probe degrades health; probe=all is accepted
    llm.ping_result = {"ok": False, "reason": "quota_exceeded"}
    failed = client.get("/ai/health?probe=all", headers=AUTH_HEADERS)
    assert failed.status_code == 200
    assert failed.json()["status"] == "degraded"
    assert failed.json()["checks"]["gemini_probe"] == {"ok": False, "reason": "quota_exceeded"}

    # Mongo ping failure degrades without leaking the exception text
    secret_error = FakeAdminClient(error=RuntimeError("mongodb+srv://user:supersecret@cluster"))
    failing = api(_api_runtime(llm=ScriptedLLM(), client=secret_error))
    bad = failing.get("/ai/health", headers=AUTH_HEADERS)
    assert bad.status_code == 200
    assert bad.json()["status"] == "degraded"
    assert bad.json()["checks"]["mongo"] is False
    assert "supersecret" not in bad.text and "mongodb+srv" not in bad.text


# =========================================================================== #
# Typed error envelope mapping through the app exception handler
# =========================================================================== #
def test_ai_error_handler_maps_typed_errors_to_safe_envelopes(api):
    gemini = GeminiUnavailableError(
        "Gemini API key not valid: AIza-secret-fragment",
        reason="invalid_api_key",
        user_message="The AI assistant is temporarily unavailable due to a configuration issue.",
    )
    client = api(_StubRuntime(chat_error=gemini))
    response = client.post("/ai/chat", json={"message": "hi"}, headers=AUTH_HEADERS)
    assert response.status_code == 503
    payload = response.json()
    assert payload == {
        "success": False,
        "code": "ai_unavailable",
        "message": "The AI assistant is temporarily unavailable due to a configuration issue.",
    }
    assert "AIza" not in response.text and "Gemini" not in response.text

    not_found = api(_StubRuntime(get_error=ConversationNotFoundError()))
    response = not_found.get(f"/ai/conversations/{CONVERSATION_ID}", headers=AUTH_HEADERS)
    assert response.status_code == 404
    assert response.json() == {"success": False, "code": "conversation_not_found", "message": "Conversation not found."}

    invalid = api(_StubRuntime(delete_error=InvalidRequestError("internal detail", user_message="Bad request.")))
    response = invalid.delete(f"/ai/conversations/{CONVERSATION_ID}", headers=AUTH_HEADERS)
    assert response.status_code == 400
    assert response.json() == {"success": False, "code": "invalid_request", "message": "Bad request."}

    unconfigured = api(_StubRuntime(chat_error=AIConfigurationError("secret config missing")))
    response = unconfigured.post("/ai/chat", json={"message": "hi"}, headers=AUTH_HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "ai_not_configured"
    assert "secret config missing" not in response.text

    catalog = api(_StubRuntime(get_error=RepositoryUnavailableError("mongo connection string leaked")))
    response = catalog.get(f"/ai/conversations/{CONVERSATION_ID}", headers=AUTH_HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "catalog_unavailable"
    assert "mongo" not in response.text.lower()

    # Chat path: a Gemini failure during extraction propagates as 503 ai_unavailable
    lead = _api_runtime(llm=ScriptedLLM([GeminiUnavailableError("quota exceeded", reason="quota_exceeded")]))
    response = api(lead).post("/ai/chat", json={"message": "Italian in Jaipur"}, headers=AUTH_HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "ai_unavailable"
    assert "quota exceeded" not in response.text


# =========================================================================== #
# Existing service routes remain intact
# =========================================================================== #
def test_existing_health_route_is_still_available(api):
    client = api(_StubRuntime())
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "bookmytable-vector-search"
    assert body["vector_db"] == "BMT_Vector"
    assert body["collection"] == "knowledge_chunks"
    assert body["embedding_dimensions"] == 384
    # /health must not be gated behind the AI service secret
    assert "X-Internal-Secret" not in response.request.headers
