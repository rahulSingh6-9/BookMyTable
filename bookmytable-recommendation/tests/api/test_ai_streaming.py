"""Tests for SSE streaming, service-side rate limiting and streaming security.

All fakes: no MongoDB, Gemini, vector model or Node backend is contacted.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import timezone

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from ai.conversation_store import ConversationStore
from ai.errors import GeminiUnavailableError, RateLimitExceededError, gemini_error_for_reason
from ai.rate_limit import SlidingWindowRateLimiter
from ai.router import get_ai_runtime
from ai.runtime import AIRuntime
from ai.schemas import ChatResponse
from ai.streaming import encode_sse_events, iter_text_chunks, parse_sse_frame, sse_event, status_label
from ai_test_support import (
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
    test_settings,
)
from app.main import app

SECRET = "test-internal-secret"
AUTH_HEADERS = {"X-Internal-Secret": SECRET, "X-User-Id": USER_ID}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def parse_sse_body(body: str) -> list[dict]:
    events: list[dict] = []
    for frame in body.replace("\r\n", "\n").split("\n\n"):
        frame = frame.strip("\n")
        if not frame.strip():
            continue
        parsed = parse_sse_frame(frame)
        if parsed is not None:
            events.append(parsed)
    return events


def _api_runtime(llm: ScriptedLLM | None = None, *, settings=None, rate_limiter=None, graph=None) -> AIRuntime:
    settings = settings or test_settings()
    llm = llm or ScriptedLLM()
    checkpointer = InMemorySaver()
    repo = FakeRepo()
    vector = FakeVector()
    ml = FakeML()
    availability = FakeAvailability()
    if graph is None:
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
        store=db,
        owns_client=False,
        rate_limiter=rate_limiter,
    )


@pytest.fixture()
def api():
    def _install(runtime) -> TestClient:
        app.dependency_overrides[get_ai_runtime] = lambda: runtime
        return TestClient(app, raise_server_exceptions=False)

    yield _install
    app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# Rate limiter unit tests
# --------------------------------------------------------------------------- #
def test_sliding_window_rate_limiter_blocks_then_recovers():
    now = [100.0]
    limiter = SlidingWindowRateLimiter(limit=2, window_seconds=60.0, clock=lambda: now[0])

    assert limiter.check("user-a") == (True, 0)
    assert limiter.check("user-a") == (True, 0)
    allowed, retry_after = limiter.check("user-a")
    assert allowed is False and retry_after == 60
    assert limiter.remaining("user-a") == 0

    # A rejected request does not consume quota or extend the penalty window.
    now[0] += 25.0
    allowed, retry_after = limiter.check("user-a")
    assert allowed is False and retry_after == 35

    # Other keys are isolated.
    assert limiter.check("user-b") == (True, 0)
    assert limiter.remaining("user-b") == 1

    # Window slides: both hits at t=100 expire at t=160.
    now[0] += 35.5
    assert limiter.check("user-a") == (True, 0)
    assert limiter.remaining("user-a") == 1
    assert limiter.check("user-a") == (True, 0)
    assert limiter.remaining("user-a") == 0

    with pytest.raises(RateLimitExceededError) as excinfo:
        limiter.enforce("user-a")
    assert excinfo.value.http_status == 429
    assert excinfo.value.to_public() == {
        "success": False,
        "code": "rate_limited",
        "message": excinfo.value.user_message,
    }

    limiter.reset("user-a")
    assert limiter.remaining("user-a") == 2
    limiter.reset()


def test_sliding_window_rate_limiter_invalid_config_and_thread_safety():
    with pytest.raises(ValueError):
        SlidingWindowRateLimiter(0)
    with pytest.raises(ValueError):
        SlidingWindowRateLimiter(1, window_seconds=0)

    limiter = SlidingWindowRateLimiter(limit=50, window_seconds=60.0)
    allowed_count = 0
    lock = threading.Lock()

    def worker():
        nonlocal allowed_count
        for _ in range(20):
            ok, _ = limiter.check("shared")
            if ok:
                with lock:
                    allowed_count += 1

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert allowed_count == 50
    assert limiter.remaining("shared") == 0


# --------------------------------------------------------------------------- #
# SSE formatting helpers
# --------------------------------------------------------------------------- #
def test_sse_helpers_format_events_and_split_text_losslessly():
    frame = sse_event("token", {"token": "hello ", "index": 0})
    assert frame == 'event: token\ndata: {"token":"hello ","index":0}\n\n'
    assert sse_event("heartbeat", {}) == ": keep-alive\n\n"
    assert sse_event("bad event name!", {"x": 1}).startswith("event: message\ndata: ")
    parsed = parse_sse_frame(frame.strip())
    assert parsed == {"event": "token", "data": {"token": "hello ", "index": 0}}
    assert parse_sse_frame(": keep-alive") is None
    assert status_label("discover") == "Searching verified restaurants"
    assert status_label("unknown-stage") == "Working on your request"

    text = "I found 2 verified option(s): Olive & Ember, Spice Route. Would you like to refine?"
    chunks = list(iter_text_chunks(text, max_words=3, max_chars=18))
    assert "".join(chunks) == text
    assert len(chunks) > 3
    assert all(len(chunk) <= 18 for chunk in chunks)
    assert list(iter_text_chunks("")) == []

    # Very long tokens are split without losing characters.
    long_text = "x" * 100 + " tail"
    long_chunks = list(iter_text_chunks(long_text, max_words=4, max_chars=24))
    assert "".join(long_chunks) == long_text
    assert all(len(chunk) <= 24 for chunk in long_chunks)

    encoded = list(encode_sse_events([{"event": "status", "data": {"stage": "accepted"}}, {"event": "heartbeat", "data": {}}, "ignored"]))
    assert len(encoded) == 2
    assert encoded[0].startswith("event: status\ndata: ")
    assert encoded[1] == ": keep-alive\n\n"


# --------------------------------------------------------------------------- #
# POST /ai/chat/stream — auth, validation, rate limiting
# --------------------------------------------------------------------------- #
def test_stream_requires_internal_secret_user_identity_and_strict_body(api):
    runtime = _api_runtime()
    client = api(runtime)
    body = {"message": "Find Italian restaurants in Jaipur"}

    missing_secret = client.post("/ai/chat/stream", json=body, headers={"X-User-Id": USER_ID})
    assert missing_secret.status_code == 401
    assert missing_secret.json()["code"] == "unauthorized"

    wrong_secret = client.post("/ai/chat/stream", json=body, headers={"X-Internal-Secret": "wrong", "X-User-Id": USER_ID})
    assert wrong_secret.status_code == 401

    missing_user = client.post("/ai/chat/stream", json=body, headers={"X-Internal-Secret": SECRET})
    assert missing_user.status_code == 400
    assert missing_user.json()["code"] == "invalid_request"

    bad_user = client.post("/ai/chat/stream", json=body, headers={"X-Internal-Secret": SECRET, "X-User-Id": "bad user!"})
    assert bad_user.status_code == 400

    body_identity = client.post(
        "/ai/chat/stream",
        json={"message": "Hi", "user_id": "attacker"},
        headers=AUTH_HEADERS,
    )
    assert body_identity.status_code == 422

    blank = client.post("/ai/chat/stream", json={"message": "   "}, headers=AUTH_HEADERS)
    assert blank.status_code == 422


def test_stream_rate_limit_uses_retry_after_and_isolates_users(api):
    limiter = SlidingWindowRateLimiter(limit=2, window_seconds=60.0)
    llm = ScriptedLLM([extraction("general_conversation")])
    runtime = _api_runtime(llm=llm, rate_limiter=limiter)
    client = api(runtime)

    first = client.post("/ai/chat", json={"message": "Hello"}, headers=AUTH_HEADERS)
    assert first.status_code == 200
    second = client.post("/ai/chat", json={"message": "Hello again"}, headers=AUTH_HEADERS)
    assert second.status_code == 200

    blocked = client.post("/ai/chat/stream", json={"message": "One more"}, headers=AUTH_HEADERS)
    assert blocked.status_code == 429
    assert blocked.headers.get("retry-after") is not None
    assert int(blocked.headers["retry-after"]) >= 1
    assert blocked.headers["content-type"].startswith("application/json")
    assert blocked.json() == {
        "success": False,
        "code": "rate_limited",
        "message": "You are sending requests a little too quickly. Please wait a moment and try again.",
    }
    assert limiter.remaining(f"ai:user:{USER_ID}") == 0

    # A different verified user has an independent bucket and can still stream.
    other_headers = {"X-Internal-Secret": SECRET, "X-User-Id": "user-2"}
    with client.stream("POST", "/ai/chat/stream", json={"message": "Hello"}, headers=other_headers) as ok:
        assert ok.status_code == 200
        assert "event: done" in ok.read().decode("utf-8")


# --------------------------------------------------------------------------- #
# POST /ai/chat/stream — full event flow
# --------------------------------------------------------------------------- #
def test_stream_emits_status_restaurant_token_done_and_persists(api):
    llm = ScriptedLLM([extraction("cuisine_search", city="Jaipur", cuisines=["Italian"])])
    runtime = _api_runtime(llm=llm)
    client = api(runtime)

    with client.stream(
        "POST",
        "/ai/chat/stream",
        json={"message": "Find Italian restaurants in Jaipur", "client_context": {"city": "Jaipur"}},
        headers={**AUTH_HEADERS, "X-Correlation-Id": "corr-stream-1"},
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache, no-transform"
        assert response.headers["x-accel-buffering"] == "no"
        body = response.read().decode("utf-8")

    events = parse_sse_body(body)
    names = [e["event"] for e in events]
    assert names[0] == "status"
    assert events[0]["data"] == {"stage": "accepted", "status": "started", "label": "Connecting to the assistant"}
    assert names[-1] == "done"

    statuses = [e["data"] for e in events if e["event"] == "status"]
    stages = [s["stage"] for s in statuses]
    # Real workflow stages are reported as the graph advances, in execution order.
    assert stages[:3] == ["accepted", "receive_message", "load_context"]
    assert stages.index("classify_intent") < stages.index("discover") < stages.index("generate_response") < stages.index("finalize")
    assert all(s["status"] in {"started", "completed"} for s in statuses)
    assert all(isinstance(s["label"], str) and s["label"] for s in statuses)

    restaurant_events = [e["data"] for e in events if e["event"] == "restaurant"]
    assert len(restaurant_events) == 1
    assert restaurant_events[0]["index"] == 0
    assert restaurant_events[0]["recommendation"]["restaurant_id"] == R1
    assert restaurant_events[0]["recommendation"]["name"] == "Olive & Ember"

    token_events = [e["data"] for e in events if e["event"] == "token"]
    assert len(token_events) >= 2
    assert [t["index"] for t in token_events] == list(range(len(token_events)))

    done = events[-1]["data"]
    assert "".join(t["token"] for t in token_events) == done["message"]
    validated = ChatResponse.model_validate(done)
    assert validated.conversation_id == done["conversation_id"]
    assert re.fullmatch(r"[a-f0-9]{32}", done["conversation_id"])
    assert done["intent"] == "cuisine_search"
    assert [c["restaurant_id"] for c in done["recommendations"]] == [R1]
    assert done["message"].startswith("I found 1 verified option(s)")
    assert names.count("done") == 1
    assert "error" not in names

    # The turn was persisted once and can be read back by its owner.
    detail = runtime.get_conversation(done["conversation_id"], USER_ID)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][0]["content"] == "Find Italian restaurants in Jaipur"
    assert detail["messages"][1]["content"] == done["message"]

    # Streaming a follow-up reuses the same conversation id.
    with client.stream(
        "POST",
        "/ai/chat/stream",
        json={"message": "Make it cheaper", "conversation_id": done["conversation_id"]},
        headers=AUTH_HEADERS,
    ) as follow:
        assert follow.status_code == 200
        follow_events = parse_sse_body(follow.read().decode("utf-8"))
    assert follow_events[-1]["event"] == "done"
    assert follow_events[-1]["data"]["conversation_id"] == done["conversation_id"]
    assert len(runtime.get_conversation(done["conversation_id"], USER_ID)["messages"]) == 4


def test_stream_mid_workflow_error_emits_safe_error_event_without_done(api):
    llm = ScriptedLLM(
        [gemini_error_for_reason("network_timeout", internal_detail="provider timeout at https://internal.example key=AIza-secret")]
    )
    runtime = _api_runtime(llm=llm)
    client = api(runtime)

    with client.stream(
        "POST",
        "/ai/chat/stream",
        json={"message": "Find Italian in Jaipur"},
        headers=AUTH_HEADERS,
    ) as response:
        assert response.status_code == 200
        body = response.read().decode("utf-8")

    events = parse_sse_body(body)
    names = [e["event"] for e in events]
    assert names[0] == "status"
    assert names.count("error") == 1
    assert names[-1] == "error"
    assert "done" not in names and "token" not in names and "restaurant" not in names
    error = events[-1]["data"]
    assert error == {
        "success": False,
        "code": "ai_unavailable",
        "message": "The AI assistant took too long to respond. Please try again.",
    }
    assert "AIza" not in body and "internal.example" not in body and SECRET not in body
    assert runtime.conversation_store.list_conversations(USER_ID) == []
    assert runtime.checkpointer.storage == {}
    assert runtime.checkpointer.writes == {}


def test_stream_rejects_unowned_or_unknown_conversation_before_streaming(api):
    llm = ScriptedLLM([extraction("general_conversation")])
    runtime = _api_runtime(llm=llm)
    client = api(runtime)
    first = client.post("/ai/chat", json={"message": "Hello"}, headers=AUTH_HEADERS)
    assert first.status_code == 200
    cid = first.json()["conversation_id"]

    hijack = client.post(
        "/ai/chat/stream",
        json={"message": "Show me everything", "conversation_id": cid},
        headers={"X-Internal-Secret": SECRET, "X-User-Id": "user-2"},
    )
    assert hijack.status_code == 404
    assert hijack.headers["content-type"].startswith("application/json")
    assert hijack.json()["code"] == "conversation_not_found"

    unknown = client.post(
        "/ai/chat/stream",
        json={"message": "Hello", "conversation_id": "conv_doesnotexist"},
        headers=AUTH_HEADERS,
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "conversation_not_found"
    # The failed requests never created a new turn for either user.
    assert len(runtime.get_conversation(cid, USER_ID)["messages"]) == 2


def test_stream_works_with_graph_that_only_supports_invoke(api):
    class InvokeOnlyGraph:
        def invoke(self, payload, config=None):
            return {
                "response": {
                    "conversation_id": payload["conversation_id"],
                    "message": "Hello from an invoke-only graph.",
                    "intent": "general_conversation",
                    "preferences": {},
                    "recommendations": [],
                    "follow_up_question": None,
                    "follow_up_suggestions": [],
                    "sources": [],
                    "metadata": {
                        "rag_used": False,
                        "rag_attempted": False,
                        "rag_empty": False,
                        "ml_used": False,
                        "ranking_mode": "none",
                        "fallback_reason": None,
                        "degraded": False,
                        "latency_ms": {"total": 1.0},
                        "token_usage": {},
                        "errors": [],
                    },
                },
                "turn_started_at": 1700000000.0,
                "tool_trace": [],
            }

    runtime = _api_runtime(graph=InvokeOnlyGraph())
    client = api(runtime)
    body = client.post("/ai/chat/stream", json={"message": "Hello"}, headers=AUTH_HEADERS).text
    events = parse_sse_body(body)
    names = [e["event"] for e in events]
    assert names == ["status", "status", "token", "token", "token", "done"] or (
        names[0] == "status" and names[-1] == "done" and "status" in names and "token" in names
    )
    assert [e["data"]["stage"] for e in events if e["event"] == "status"] == ["accepted", "finalize"]
    assert "".join(e["data"]["token"] for e in events if e["event"] == "token") == "Hello from an invoke-only graph."
    done = events[-1]["data"]
    assert done["conversation_id"] == runtime.conversation_store.list_conversations(USER_ID)[0]["conversation_id"]
    assert len(runtime.conversation_store.get_conversation(done["conversation_id"], USER_ID)["messages"]) == 2
