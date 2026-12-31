"""Async LLM client, dual-mode LangGraph nodes, async runtime and SSE tests.

All tests are isolated: no MongoDB, Atlas, Gemini or Node backend is contacted.
The end-to-end API test injects a fake ``model_factory`` into the real
``GeminiClient`` so the production async code path (``aextract`` /
``agenerate_reply`` -> ``chain.ainvoke``) is exercised without network access.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from datetime import timezone

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from ai.conversation_store import ConversationStore
from ai.errors import ConversationNotFoundError, GeminiUnavailableError, gemini_error_for_reason
from ai.gemini_client import GeminiClient
from ai.router import get_ai_runtime
from ai.runtime import AIRuntime
from ai.schemas import LLMExtraction, LLMReply
from ai.streaming import parse_sse_frame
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
import app.conversational_ai.runtime as runtime_module

SECRET = "test-internal-secret"
AUTH_HEADERS = {"X-Internal-Secret": SECRET, "X-User-Id": USER_ID}


# --------------------------------------------------------------------------- #
# Helpers / fakes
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


@pytest.fixture()
def api_override():
    def _install(runtime) -> TestClient:
        app.dependency_overrides[get_ai_runtime] = lambda: runtime
        return TestClient(app, raise_server_exceptions=False)

    yield _install
    app.dependency_overrides.clear()


def _make_runtime(*, llm=None, graph=None, checkpointer=None, settings=None) -> AIRuntime:
    settings = settings or test_settings()
    llm = llm or ScriptedLLM()
    checkpointer = checkpointer if checkpointer is not None else InMemorySaver()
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
    )


class _Raw:
    def __init__(self, prompt_tokens: int = 11, completion_tokens: int = 7):
        self.usage_metadata = {
            "input_tokens": prompt_tokens,
            "output_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }


def _fake_model_factory(handler):
    """Build a ``GeminiClient`` model_factory plus the chains it creates."""
    chains = []
    calls = []

    class Chain:
        def __init__(self, schema):
            self.schema = schema
            self.ainvoke_calls = 0
            self.invoke_calls = 0

        async def ainvoke(self, messages):
            self.ainvoke_calls += 1
            outcome = handler(self, messages, self.ainvoke_calls)
            if inspect.isawaitable(outcome):
                outcome = await outcome
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        def invoke(self, messages):
            self.invoke_calls += 1
            raise AssertionError("sync invoke must not be used on the async path")

    class Model:
        def with_structured_output(self, schema, include_raw=False):
            assert include_raw is True
            chain = Chain(schema)
            chains.append(chain)
            return chain

    def factory(model_name, api_key, timeout, max_output_tokens, thinking_budget):
        calls.append(
            {
                "model_name": model_name,
                "timeout": timeout,
                "max_output_tokens": max_output_tokens,
                "thinking_budget": thinking_budget,
                "api_key_len": len(api_key),
            }
        )
        return Model()

    return factory, chains, calls


def _graph_response(message: str) -> dict:
    return {
        "response": {
            "conversation_id": "",
            "message": message,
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


class SlowAsyncGraph:
    """Minimal async streaming graph double with controllable delay."""

    def __init__(self, message: str = "Hello from a slow async graph.", delay: float = 0.05):
        self.message = message
        self.delay = delay
        self.closed = False
        self.started = asyncio.Event()

    async def astream(self, payload, config=None, stream_mode=None):
        try:
            self.started.set()
            await asyncio.sleep(self.delay)
            yield {"classify_intent": {"current_intent": "general_conversation", "route": "general"}}
            await asyncio.sleep(self.delay)
            yield {"finalize": _graph_response(self.message)}
        finally:
            self.closed = True


# --------------------------------------------------------------------------- #
# GeminiClient async path
# --------------------------------------------------------------------------- #
def test_gemini_aclient_uses_ainvoke_retries_transient_and_returns_usage():
    def handler(chain, messages, attempt):
        if chain.schema is LLMExtraction:
            if attempt == 1:
                return TimeoutError("simulated per-attempt timeout")
            payload = json.loads(messages[-1].content)
            assert payload["message"] == "Find Italian in Jaipur"
            assert payload["today"] == "2026-12-26"
            return {
                "raw": _Raw(),
                "parsed": LLMExtraction(intent="cuisine_search", city="Jaipur", cuisines=["Italian"]),
                "parsing_error": None,
            }
        if attempt == 1:
            return RuntimeError("503 Service unavailable high demand")
        return {
            "raw": _Raw(20, 5),
            "parsed": LLMReply(message="Here is a verified option.", follow_up_question=None, follow_up_suggestions=[], reasons=[]),
            "parsing_error": None,
        }

    factory, chains, calls = _fake_model_factory(handler)
    settings = test_settings(gemini_timeout_seconds=4.0, gemini_max_retries=1)
    client = GeminiClient(settings, model_factory=factory)

    async def scenario():
        extracted = await client.aextract("Find Italian in Jaipur", context={"known_cities": ["Jaipur"]}, today="2026-12-26")
        replied = await client.agenerate_reply({"route": "discover"})
        return extracted, replied

    extracted, replied = asyncio.run(scenario())
    assert extracted.extraction.intent == "cuisine_search"
    assert extracted.extraction.city == "Jaipur"
    assert extracted.usage == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    assert extracted.latency_ms >= 0
    assert replied.reply.message == "Here is a verified option."
    assert replied.usage == {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}
    assert [c.schema for c in chains] == [LLMExtraction, LLMReply]
    assert chains[0].ainvoke_calls == 2 and chains[1].ainvoke_calls == 2
    assert all(c.invoke_calls == 0 for c in chains)
    expected_call = {
        "model_name": "fake-gemini",
        "timeout": 4.0,
        "max_output_tokens": 1400,
        "thinking_budget": None,
        "api_key_len": len("test-gemini-key"),
    }
    # One model/chain is built lazily per structured-output kind (extract, reply).
    assert calls == [expected_call, expected_call]


def test_gemini_aclient_hard_timeout_is_structured_and_never_leaks_key():
    async def slow(chain, messages, attempt):
        await asyncio.sleep(2.0)
        return {"raw": _Raw(), "parsed": None, "parsing_error": None}

    factory, chains, _ = _fake_model_factory(lambda chain, messages, attempt: slow(chain, messages, attempt))
    client = GeminiClient(test_settings(gemini_timeout_seconds=0.05, gemini_max_retries=0), model_factory=factory)
    started = time.perf_counter()
    with pytest.raises(GeminiUnavailableError) as excinfo:
        asyncio.run(client.aextract("Hello", context={}, today="2026-12-26"))
    elapsed = time.perf_counter() - started
    exc = excinfo.value
    assert exc.reason == "network_timeout"
    assert exc.code == "ai_unavailable" and exc.http_status == 503
    assert "test-gemini-key" not in str(exc)
    assert exc.to_public() == {
        "success": False,
        "code": "ai_unavailable",
        "message": "The AI assistant took too long to respond. Please try again.",
    }
    assert elapsed < 1.0
    assert chains[0].ainvoke_calls == 1


def test_gemini_aclient_non_retryable_error_fails_once_without_leaking_secret():
    def handler(chain, messages, attempt):
        return RuntimeError("API key not valid: AIza-secret-fragment")

    factory, chains, _ = _fake_model_factory(handler)
    client = GeminiClient(test_settings(gemini_max_retries=3), model_factory=factory)
    with pytest.raises(GeminiUnavailableError) as excinfo:
        asyncio.run(client.agenerate_reply({"route": "general"}))
    assert excinfo.value.reason == "invalid_api_key"
    assert chains[0].ainvoke_calls == 1
    public = excinfo.value.to_public()
    assert "AIza" not in str(excinfo.value) and "AIza" not in json.dumps(public)
    assert public["message"] == "The AI assistant is temporarily unavailable due to a configuration issue."


def test_gemini_aclient_invalid_output_and_quota_are_bounded_retries():
    def handler(chain, messages, attempt):
        if chain.schema is LLMExtraction:
            return {"raw": _Raw(), "parsed": None, "parsing_error": ValueError("schema mismatch")}
        return RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded")

    factory, chains, _ = _fake_model_factory(handler)
    client = GeminiClient(test_settings(gemini_max_retries=1), model_factory=factory)

    with pytest.raises(GeminiUnavailableError) as invalid:
        asyncio.run(client.aextract("Hello", context={}, today="2026-12-26"))
    assert invalid.value.reason == "invalid_model_output"

    with pytest.raises(GeminiUnavailableError) as quota:
        asyncio.run(client.agenerate_reply({"route": "general"}))
    assert quota.value.reason == "quota_exceeded"

    assert chains[0].ainvoke_calls == 2 and chains[1].ainvoke_calls == 2
    assert all(c.invoke_calls == 0 for c in chains)


# --------------------------------------------------------------------------- #
# Dual-mode LangGraph nodes
# --------------------------------------------------------------------------- #
def test_graph_dual_mode_sync_and_async_produce_same_response():
    message = "Find Italian restaurants in Jaipur"
    llm_sync = ScriptedLLM([extraction("cuisine_search", city="Jaipur", cuisines=["Italian"])])
    llm_async = ScriptedLLM([extraction("cuisine_search", city="Jaipur", cuisines=["Italian"])])
    graph_sync, _ = build_test_graph(llm=llm_sync)
    graph_async, _ = build_test_graph(llm=llm_async)

    sync_state = graph_sync.invoke(
        {
            "message": message,
            "conversation_id": "conv_sync_0001",
            "user_id": USER_ID,
            "correlation_id": "corr-sync",
            "client_context": {"city": "Jaipur"},
            "rag_enabled": True,
        },
        config={"configurable": {"thread_id": "conv_sync_0001", "checkpoint_ns": ""}, "recursion_limit": 40},
    )
    async_payload = {
        "message": message,
        "conversation_id": "conv_async_0001",
        "user_id": USER_ID,
        "correlation_id": "corr-async",
        "client_context": {"city": "Jaipur"},
        "rag_enabled": True,
    }
    async_state = asyncio.run(
        graph_async.ainvoke(
            async_payload,
            config={"configurable": {"thread_id": "conv_async_0001", "checkpoint_ns": ""}, "recursion_limit": 40},
        )
    )

    sync_response = sync_state["response"]
    async_response = async_state["response"]
    assert async_response["intent"] == sync_response["intent"] == "cuisine_search"
    assert async_response["message"] == sync_response["message"]
    assert async_response["preferences"] == sync_response["preferences"]
    assert [c["restaurant_id"] for c in async_response["recommendations"]] == [R1]
    assert [c["restaurant_id"] for c in sync_response["recommendations"]] == [R1]
    assert async_response["metadata"]["token_usage"] == sync_response["metadata"]["token_usage"]
    assert async_response["metadata"]["errors"] == sync_response["metadata"]["errors"] == []
    assert set(async_response["metadata"]["latency_ms"]) == set(sync_response["metadata"]["latency_ms"])
    # ScriptedLLM exposes only sync methods; the async node falls back to a
    # worker thread instead of blocking the event loop.
    assert llm_sync.extract_calls == 1 and llm_async.extract_calls == 1
    assert llm_sync.reply_calls == 1 and llm_async.reply_calls == 1


def test_graph_astream_emits_real_node_updates_in_execution_order():
    llm = ScriptedLLM([extraction("cuisine_search", city="Jaipur", cuisines=["Italian"])])
    graph, _ = build_test_graph(llm=llm)

    async def scenario():
        nodes: list[str] = []
        final_state: dict = {}
        async for chunk in graph.astream(
            {
                "message": "Find Italian in Jaipur",
                "conversation_id": "conv_stream_0001",
                "user_id": USER_ID,
                "correlation_id": "corr-stream",
                "client_context": {"city": "Jaipur"},
                "rag_enabled": True,
            },
            config={"configurable": {"thread_id": "conv_stream_0001", "checkpoint_ns": ""}, "recursion_limit": 40},
            stream_mode="updates",
        ):
            for node, update in chunk.items():
                nodes.append(node)
                if isinstance(update, dict):
                    final_state.update(update)
        return nodes, final_state

    nodes, final_state = asyncio.run(scenario())
    assert nodes[:3] == ["receive_message", "load_context", "classify_intent"]
    assert nodes.index("classify_intent") < nodes.index("discover") < nodes.index("generate_response") < nodes.index("finalize")
    assert final_state["response"]["message"].startswith("I found 1 verified option(s)")


# --------------------------------------------------------------------------- #
# AIRuntime async chat / streaming
# --------------------------------------------------------------------------- #
def test_runtime_achat_persists_continues_and_enforces_ownership():
    llm = ScriptedLLM([extraction("cuisine_search", city="Jaipur", cuisines=["Italian"])])
    runtime = _make_runtime(llm=llm)

    async def scenario():
        first = await runtime.achat(
            message="Find Italian restaurants in Jaipur",
            user_id=USER_ID,
            client_context={"city": "Jaipur"},
            correlation_id="corr-async-1",
        )
        second = await runtime.achat(
            message="Make it cheaper",
            user_id=USER_ID,
            conversation_id=first["conversation_id"],
        )
        return first, second

    first, second = asyncio.run(scenario())
    assert first["conversation_id"] == second["conversation_id"]
    assert len(first["conversation_id"]) == 32
    assert first["message"].startswith("I found 1 verified option(s)")
    assert [c["restaurant_id"] for c in first["recommendations"]] == [R1]
    assert first["metadata"]["errors"] == []
    detail = runtime.get_conversation(first["conversation_id"], USER_ID)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user", "assistant"]
    assert detail["messages"][2]["content"] == "Make it cheaper"

    before = llm.extract_calls
    with pytest.raises(ConversationNotFoundError):
        asyncio.run(runtime.achat(message="hijack", user_id="user-2", conversation_id=first["conversation_id"]))
    assert llm.extract_calls == before


def test_runtime_achat_surfaces_structured_llm_errors():
    llm = ScriptedLLM([gemini_error_for_reason("quota_exceeded", internal_detail="429 at https://internal.example key=secret")])
    runtime = _make_runtime(llm=llm)
    with pytest.raises(GeminiUnavailableError) as excinfo:
        asyncio.run(runtime.achat(message="Hello", user_id=USER_ID))
    exc = excinfo.value
    assert exc.reason == "quota_exceeded" and exc.code == "ai_unavailable"
    public = json.dumps(exc.to_public())
    assert "internal.example" not in public and "secret" not in public
    assert runtime.conversation_store.list_conversations(USER_ID) == []


def test_astream_chat_emits_real_status_heartbeats_tokens_and_done_once(monkeypatch):
    monkeypatch.setattr(runtime_module, "STREAM_HEARTBEAT_SECONDS", 0.01)
    graph = SlowAsyncGraph(delay=0.04)
    runtime = _make_runtime(graph=graph)

    async def collect():
        stream = await runtime.astream_chat(message="Hello", user_id=USER_ID, correlation_id="corr-hb")
        return [event async for event in stream]

    events = asyncio.run(collect())
    names = [e["event"] for e in events]
    assert events[0] == {
        "event": "status",
        "data": {"stage": "accepted", "status": "started", "label": "Connecting to the assistant"},
    }
    assert names.count("heartbeat") >= 2
    assert [e["data"]["stage"] for e in events if e["event"] == "status"] == ["accepted", "classify_intent", "finalize"]
    assert names.count("done") == 1 and names[-1] == "done"
    assert names.count("error") == 0
    assert "".join(e["data"]["token"] for e in events if e["event"] == "token") == graph.message
    done = events[-1]["data"]
    detail = runtime.get_conversation(done["conversation_id"], USER_ID)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert graph.closed is True


def test_astream_chat_cancels_producer_and_releases_lock_on_disconnect(monkeypatch):
    monkeypatch.setattr(runtime_module, "STREAM_HEARTBEAT_SECONDS", 10.0)
    graph = SlowAsyncGraph(delay=10.0)
    runtime = _make_runtime(graph=graph)

    async def drain(events):
        async for _ in events:
            pass

    async def scenario():
        events = await runtime.astream_chat(message="Hello", user_id=USER_ID, correlation_id="corr-cancel")
        consumer = asyncio.create_task(drain(events))
        await graph.started.wait()
        consumer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await consumer
        for _ in range(20):
            if graph.closed:
                break
            await asyncio.sleep(0)
        return graph.closed

    assert asyncio.run(scenario()) is True


# --------------------------------------------------------------------------- #
# FastAPI async routes / SSE
# --------------------------------------------------------------------------- #
def test_sse_route_emits_keepalive_comments_and_real_events(api_override, monkeypatch):
    monkeypatch.setattr(runtime_module, "STREAM_HEARTBEAT_SECONDS", 0.01)
    graph = SlowAsyncGraph(message="Hello over HTTP SSE.", delay=0.04)
    runtime = _make_runtime(graph=graph)
    client = api_override(runtime)
    with client.stream("POST", "/ai/chat/stream", json={"message": "Hello"}, headers=AUTH_HEADERS) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        body = response.read().decode("utf-8")

    assert ": keep-alive\n\n" in body
    events = parse_sse_body(body)
    names = [e["event"] for e in events]
    assert names.count("done") == 1 and names[-1] == "done"
    assert names.count("error") == 0
    assert [e["data"]["stage"] for e in events if e["event"] == "status"] == ["accepted", "classify_intent", "finalize"]
    assert "".join(e["data"]["token"] for e in events if e["event"] == "token") == "Hello over HTTP SSE."


def test_api_async_chat_and_stream_await_real_gemini_aclient(api_override):
    def handler(chain, messages, attempt):
        payload = json.loads(messages[-1].content)
        if chain.schema is LLMExtraction:
            assert payload["message"]
            parsed = LLMExtraction(intent="cuisine_search", city="Jaipur", cuisines=["Italian"])
        else:
            assert payload["route"] == "discover"
            assert [r["restaurant_id"] for r in payload["recommendations"]] == [R1]
            parsed = LLMReply(
                message="I found a verified Italian restaurant in Jaipur for you.",
                follow_up_question=None,
                follow_up_suggestions=["Check availability"],
                reasons=[],
            )
        return {"raw": _Raw(15, 9), "parsed": parsed, "parsing_error": None}

    factory, chains, factory_calls = _fake_model_factory(handler)
    settings = test_settings()
    client_llm = GeminiClient(settings, model_factory=factory)
    runtime = _make_runtime(llm=client_llm, settings=settings)
    client = api_override(runtime)

    response = client.post(
        "/ai/chat",
        json={"message": "Find Italian restaurants in Jaipur", "client_context": {"city": "Jaipur"}},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "cuisine_search"
    assert [c["restaurant_id"] for c in body["recommendations"]] == [R1]
    assert body["message"] == "I found a verified Italian restaurant in Jaipur for you."
    assert body["metadata"]["token_usage"] == {"prompt_tokens": 30, "completion_tokens": 18, "total_tokens": 48}
    assert body["metadata"]["errors"] == []
    assert [c.schema for c in chains] == [LLMExtraction, LLMReply]
    assert all(c.ainvoke_calls == 1 and c.invoke_calls == 0 for c in chains)
    assert factory_calls[0]["model_name"] == "fake-gemini"
    assert factory_calls[0]["api_key_len"] == len("test-gemini-key")

    with client.stream(
        "POST",
        "/ai/chat/stream",
        json={"message": "Find Italian restaurants in Jaipur", "client_context": {"city": "Jaipur"}},
        headers=AUTH_HEADERS,
    ) as stream:
        assert stream.status_code == 200
        sse_body = stream.read().decode("utf-8")

    events = parse_sse_body(sse_body)
    names = [e["event"] for e in events]
    assert names[-1] == "done" and names.count("done") == 1 and "error" not in names
    stages = [e["data"]["stage"] for e in events if e["event"] == "status"]
    assert "classify_intent" in stages and "generate_response" in stages and "finalize" in stages
    assert "".join(e["data"]["token"] for e in events if e["event"] == "token") == body["message"]
    assert all(c.ainvoke_calls == 2 and c.invoke_calls == 0 for c in chains)


# --------------------------------------------------------------------------- #
# Failed-thread checkpoint cleanup
# --------------------------------------------------------------------------- #
def test_failed_new_chat_and_achat_clean_up_unpersisted_checkpoints():
    runtime = _make_runtime(
        llm=ScriptedLLM([gemini_error_for_reason("service_unavailable")])
    )
    with pytest.raises(GeminiUnavailableError):
        runtime.chat(message="Hello", user_id=USER_ID)
    assert runtime.checkpointer.storage == {}
    assert runtime.checkpointer.writes == {}
    assert runtime.conversation_store.list_conversations(USER_ID) == []

    async_runtime = _make_runtime(
        llm=ScriptedLLM([gemini_error_for_reason("service_unavailable")])
    )
    with pytest.raises(GeminiUnavailableError):
        asyncio.run(async_runtime.achat(message="Hello", user_id=USER_ID))
    assert async_runtime.checkpointer.storage == {}
    assert async_runtime.checkpointer.writes == {}
    assert async_runtime.conversation_store.list_conversations(USER_ID) == []


def test_failed_follow_up_preserves_existing_conversation_and_checkpoints():
    llm = ScriptedLLM(
        [
            extraction("general_conversation"),
            gemini_error_for_reason("service_unavailable"),
        ]
    )
    runtime = _make_runtime(llm=llm)
    first = runtime.chat(message="Hello", user_id=USER_ID)
    cid = first["conversation_id"]
    assert cid in runtime.checkpointer.storage

    # The store guard must refuse to remove a persisted conversation's thread.
    assert runtime.conversation_store.discard_unpersisted_thread(cid) is False
    assert cid in runtime.checkpointer.storage

    with pytest.raises(GeminiUnavailableError):
        runtime.chat(message="Again", user_id=USER_ID, conversation_id=cid)

    assert cid in runtime.checkpointer.storage
    assert runtime.checkpointer.storage[cid]
    detail = runtime.get_conversation(cid, USER_ID)
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


def test_failed_sync_stream_cleans_up_new_thread_checkpoints():
    runtime = _make_runtime(
        llm=ScriptedLLM([gemini_error_for_reason("service_unavailable")])
    )
    events = list(
        runtime.stream_chat(
            message="Hello", user_id=USER_ID, correlation_id="corr-stream-fail"
        )
    )
    assert events[-1]["event"] == "error"
    assert runtime.checkpointer.storage == {}
    assert runtime.checkpointer.writes == {}
    assert runtime.conversation_store.list_conversations(USER_ID) == []
