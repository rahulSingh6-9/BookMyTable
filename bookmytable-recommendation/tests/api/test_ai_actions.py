"""Tests for the production AI chat actions: message ids, edit, regenerate,
feedback, history search/rename/delete, streaming cancellation, ownership,
concurrency/duplicate prevention and LangGraph checkpoint consistency.

Everything here runs against the real FastAPI routes, real runtime/store logic
and a real LangGraph graph compiled with ``InMemorySaver`` (plus a small
scripted graph for structured response types). No live services are touched.
"""
from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from ai.conversation_store import ConversationStore
from ai.errors import AIError
from ai.router import get_ai_runtime
from ai.runtime import AIRuntime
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
OTHER_HEADERS = {"X-Internal-Secret": SECRET, "X-User-Id": "user-2"}
ITALIAN = extraction("cuisine_search", city="Jaipur", cuisines=["Italian"])


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _advancing_clock():
    state = {"t": FIXED_NOW.replace(tzinfo=timezone.utc)}

    def now():
        state["t"] = state["t"] + timedelta(seconds=1)
        return state["t"]

    return now


def _make_runtime(
    llm: ScriptedLLM | None = None,
    *,
    graph=None,
    checkpointer=None,
    clock=None,
    db: FakeDB | None = None,
) -> AIRuntime:
    settings = test_settings()
    llm = llm or ScriptedLLM([ITALIAN])
    checkpointer = checkpointer or InMemorySaver()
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
    db = db or FakeDB()
    store = ConversationStore(
        db,
        checkpointer,
        clock=clock or (lambda: FIXED_NOW.replace(tzinfo=timezone.utc)),
    )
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


@pytest.fixture()
def api():
    def _install(runtime) -> TestClient:
        app.dependency_overrides[get_ai_runtime] = lambda: runtime
        return TestClient(app, raise_server_exceptions=False)

    yield _install
    app.dependency_overrides.clear()


def _start_chat(client: TestClient, message: str, *, headers=None, conversation_id=None):
    body = {"message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    response = client.post("/ai/chat", json=body, headers=headers or AUTH_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _messages(client: TestClient, cid: str, *, headers=None):
    response = client.get(f"/ai/conversations/{cid}", headers=headers or AUTH_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["messages"]


def _latest_state_messages(runtime: AIRuntime, cid: str):
    snapshot = runtime.graph.get_state(
        {"configurable": {"thread_id": cid, "checkpoint_ns": ""}}
    )
    values = snapshot.values if not isinstance(snapshot, dict) else snapshot.get("values")
    return list((values or {}).get("messages") or [])


def _two_turn_conversation(runtime: AIRuntime, *, llm: ScriptedLLM | None = None):
    rights = llm or runtime.llm
    first = runtime.chat(message="Find Italian restaurants in Jaipur", user_id=USER_ID)
    cid = first["conversation_id"]
    second = runtime.chat(
        message="Find Italian restaurants in Jaipur again",
        user_id=USER_ID,
        conversation_id=cid,
    )
    return cid, first, second, rights


# --------------------------------------------------------------------------- #
# Message ids + edit
# --------------------------------------------------------------------------- #
def test_chat_returns_and_persists_message_ids(api):
    runtime = _make_runtime()
    client = api(runtime)

    data = _start_chat(client, "Find Italian restaurants in Jaipur")
    cid = data["conversation_id"]
    assert data["user_message_id"] and data["assistant_message_id"]
    assert data["user_message_id"] != data["assistant_message_id"]

    messages = _messages(client, cid)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["id"] == data["user_message_id"]
    assert messages[1]["id"] == data["assistant_message_id"]
    assert messages[0]["content"] == "Find Italian restaurants in Jaipur"
    assert messages[1]["content"] == data["message"]
    assert messages[1]["response_type"] == "restaurant"
    assert messages[1]["recommendations"]


def test_edit_truncates_later_history_and_keeps_user_id(api):
    runtime = _make_runtime()
    client = api(runtime)
    cid, first, second, _ = _two_turn_conversation(runtime)
    before = _messages(client, cid)
    assert len(before) == 4
    first_user = before[0]
    assert runtime.checkpointer.storage[cid]

    response = client.post(
        f"/ai/conversations/{cid}/messages/{first['user_message_id']}/edit",
        json={"message": "Find Italian restaurants in Jaipur please"},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited["user_message_id"] == first["user_message_id"]
    assert edited["assistant_message_id"] != first["assistant_message_id"]
    assert edited["conversation_id"] == cid

    messages = _messages(client, cid)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["id"] == first["user_message_id"]
    assert messages[0]["content"] == "Find Italian restaurants in Jaipur please"
    # The edited user message keeps its original timestamp.
    assert messages[0]["at"] == first_user["at"]
    assert messages[1]["id"] == edited["assistant_message_id"]
    assert messages[1]["content"] == edited["message"]
    # Later turns from the original conversation are gone.
    assert second["user_message_id"] not in {m["id"] for m in messages}

    # LangGraph checkpoints now reflect the rewritten history.
    state_messages = _latest_state_messages(runtime, cid)
    assert [m["role"] for m in state_messages] == ["user", "assistant"]
    assert state_messages[0]["content"] == "Find Italian restaurants in Jaipur please"
    assert state_messages[1]["content"] == edited["message"]


def test_edit_first_message_updates_only_auto_generated_title(api):
    runtime = _make_runtime(clock=_advancing_clock())
    client = api(runtime)
    data = _start_chat(client, "Hello there")
    cid = data["conversation_id"]
    assert _messages(client, cid)[0]["content"] == "Hello there"
    assert runtime.get_conversation(cid, USER_ID)["title"] == "Hello there"

    edit = client.post(
        f"/ai/conversations/{cid}/messages/{data['user_message_id']}/edit",
        json={"message": "Find Italian restaurants in Jaipur"},
        headers=AUTH_HEADERS,
    )
    assert edit.status_code == 200
    assert runtime.get_conversation(cid, USER_ID)["title"] == "Find Italian restaurants in Jaipur"

    # A manually renamed title is never overwritten by a later edit.
    rename = client.patch(
        f"/ai/conversations/{cid}",
        json={"title": "My Jaipur picks"},
        headers=AUTH_HEADERS,
    )
    assert rename.status_code == 200
    edit2 = client.post(
        f"/ai/conversations/{cid}/messages/{data['user_message_id']}/edit",
        json={"message": "Italian in Jaipur tonight"},
        headers=AUTH_HEADERS,
    )
    assert edit2.status_code == 200
    assert runtime.get_conversation(cid, USER_ID)["title"] == "My Jaipur picks"


def test_edit_later_message_forks_from_matching_checkpoint(api):
    llm = ScriptedLLM([ITALIAN])
    runtime = _make_runtime(llm=llm)
    client = api(runtime)
    cid, first, second, _ = _two_turn_conversation(runtime)
    before = _messages(client, cid)
    first_turn_ids = (before[0]["id"], before[1]["id"])
    second_user_id = before[2]["id"]
    second_assistant_content = before[3]["content"]

    response = client.post(
        f"/ai/conversations/{cid}/messages/{second_user_id}/edit",
        json={"message": "Find Italian restaurants in Jaipur right now"},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited["user_message_id"] == second_user_id
    assert edited["assistant_message_id"] != before[3]["id"]
    assert edited["message"] != second_assistant_content or edited["assistant_message_id"] != before[3]["id"]

    messages = _messages(client, cid)
    assert [(m["id"], m["role"]) for m in messages[:2]] == [
        (first_turn_ids[0], "user"),
        (first_turn_ids[1], "assistant"),
    ]
    assert messages[2]["id"] == second_user_id
    assert messages[2]["content"] == "Find Italian restaurants in Jaipur right now"
    assert messages[3]["id"] == edited["assistant_message_id"]

    # The model saw the untouched first turn as prior context, not the old
    # second turn or the edited message as history.
    recent = llm.extract_contexts[-1]["context"]["recent_messages"]
    assert [item["content"] for item in recent] == [
        "Find Italian restaurants in Jaipur",
        first["message"],
    ]
    state_messages = _latest_state_messages(runtime, cid)
    assert [m["role"] for m in state_messages] == ["user", "assistant", "user", "assistant"]
    assert state_messages[2]["content"] == "Find Italian restaurants in Jaipur right now"
    assert state_messages[3]["content"] == edited["message"]
    assert all("again" not in str(m.get("content")) for m in state_messages)


# --------------------------------------------------------------------------- #
# Regenerate
# --------------------------------------------------------------------------- #
def test_regenerate_replaces_assistant_without_duplicating_user(api):
    calls = {"n": 0}

    def reply_factory(context):
        calls["n"] += 1
        from ai.schemas import LLMReply

        recs = context.get("recommendations") or []
        names = ", ".join(r.get("name", "restaurant") for r in recs[:2])
        return LLMReply(
            message=f"Reply number {calls['n']} for {names}.",
            follow_up_question=None,
            follow_up_suggestions=["Show details"],
            reasons=[],
        )

    llm = ScriptedLLM([ITALIAN], reply_factory=reply_factory)
    runtime = _make_runtime(llm=llm)
    client = api(runtime)
    first = _start_chat(client, "Find Italian restaurants in Jaipur")
    cid = first["conversation_id"]
    user_id = first["user_message_id"]
    old_assistant_id = first["assistant_message_id"]
    old_content = first["message"]

    regen = client.post(
        f"/ai/conversations/{cid}/messages/{old_assistant_id}/regenerate",
        json={},
        headers=AUTH_HEADERS,
    )
    assert regen.status_code == 200, regen.text
    data = regen.json()
    assert data["user_message_id"] == user_id
    assert data["assistant_message_id"] != old_assistant_id
    assert data["message"] != old_content
    assert data["conversation_id"] == cid

    messages = _messages(client, cid)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["id"] == user_id
    assert messages[0]["content"] == "Find Italian restaurants in Jaipur"
    assert messages[1]["id"] == data["assistant_message_id"]
    assert messages[1]["content"] == data["message"]
    # No duplicate user message was appended.
    assert sum(1 for m in messages if m["role"] == "user") == 1
    assert _latest_state_messages(runtime, cid)[-1]["content"] == data["message"]
    assert len(_latest_state_messages(runtime, cid)) == 2


def test_regenerate_earlier_assistant_truncates_later_messages(api):
    runtime = _make_runtime()
    client = api(runtime)
    cid, first, second, _ = _two_turn_conversation(runtime)
    before = _messages(client, cid)
    user_id = before[0]["id"]
    first_assistant_old = before[1]["id"]

    regen = client.post(
        f"/ai/conversations/{cid}/messages/{first_assistant_old}/regenerate",
        json={},
        headers=AUTH_HEADERS,
    )
    assert regen.status_code == 200, regen.text
    data = regen.json()
    assert data["user_message_id"] == user_id
    assert data["assistant_message_id"] != first_assistant_old

    messages = _messages(client, cid)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["id"] == user_id
    assert messages[1]["id"] == data["assistant_message_id"]
    assert second["user_message_id"] not in {m["id"] for m in messages}
    state_messages = _latest_state_messages(runtime, cid)
    assert len(state_messages) == 2
    assert state_messages[1]["content"] == data["message"]


# --------------------------------------------------------------------------- #
# Validation / errors / ownership
# --------------------------------------------------------------------------- #
def test_edit_regenerate_validation_and_error_paths(api):
    runtime = _make_runtime()
    client = api(runtime)
    first = _start_chat(client, "Find Italian restaurants in Jaipur")
    cid = first["conversation_id"]
    uid = first["user_message_id"]
    aid = first["assistant_message_id"]

    # Pydantic / path validation.
    assert client.post(
        f"/ai/conversations/{cid}/messages/{uid}/edit",
        json={"message": "   "},
        headers=AUTH_HEADERS,
    ).status_code == 422
    assert client.post(
        f"/ai/conversations/{cid}/messages/{uid}/edit",
        json={"message": "ok", "user_id": "attacker"},
        headers=AUTH_HEADERS,
    ).status_code == 422
    assert client.post(
        f"/ai/conversations/{cid}/messages/{aid}/regenerate",
        json={"message": "spoof"},
        headers=AUTH_HEADERS,
    ).status_code == 422
    assert client.post(
        f"/ai/conversations/{cid}/messages/bad id/edit",
        json={"message": "ok"},
        headers=AUTH_HEADERS,
    ).status_code == 422
    assert client.post(
        f"/ai/conversations/{cid}/messages/{uid}/regenerate",
        json={},
        headers=AUTH_HEADERS,
    ).status_code == 404

    # Wrong role target.
    wrong_role = client.post(
        f"/ai/conversations/{cid}/messages/{aid}/edit",
        json={"message": "Change the assistant"},
        headers=AUTH_HEADERS,
    )
    assert wrong_role.status_code == 404
    assert wrong_role.json()["code"] == "message_not_found"

    # Unknown message / conversation.
    unknown_msg = client.post(
        f"/ai/conversations/{cid}/messages/{'0' * 32}/regenerate",
        json={},
        headers=AUTH_HEADERS,
    )
    assert unknown_msg.status_code == 404
    assert unknown_msg.json()["code"] == "message_not_found"
    unknown_conv = client.post(
        f"/ai/conversations/conv_unknown1/messages/{aid}/regenerate",
        json={},
        headers=AUTH_HEADERS,
    )
    assert unknown_conv.status_code == 404
    assert unknown_conv.json()["code"] == "conversation_not_found"

    # Nothing was modified by any failed request.
    assert len(_messages(client, cid)) == 2

    # Auth is still enforced before touching the runtime.
    assert client.post(
        f"/ai/conversations/{cid}/messages/{uid}/edit",
        json={"message": "ok"},
        headers={"X-User-Id": USER_ID},
    ).status_code == 401
    assert client.post(
        f"/ai/conversations/{cid}/messages/{aid}/regenerate",
        json={},
        headers={"X-User-Id": USER_ID},
    ).status_code == 401


def test_actions_and_history_require_conversation_ownership(api):
    runtime = _make_runtime()
    client = api(runtime)
    first = _start_chat(client, "Find Italian restaurants in Jaipur")
    cid = first["conversation_id"]
    uid = first["user_message_id"]
    aid = first["assistant_message_id"]
    before = _messages(client, cid)

    for response in (
        client.get(f"/ai/conversations/{cid}", headers=OTHER_HEADERS),
        client.patch(
            f"/ai/conversations/{cid}", json={"title": "Hijack"}, headers=OTHER_HEADERS
        ),
        client.delete(f"/ai/conversations/{cid}", headers=OTHER_HEADERS),
        client.post(
            f"/ai/conversations/{cid}/messages/{uid}/edit",
            json={"message": "Hijack"},
            headers=OTHER_HEADERS,
        ),
        client.post(
            f"/ai/conversations/{cid}/messages/{aid}/regenerate",
            json={},
            headers=OTHER_HEADERS,
        ),
        client.put(
            f"/ai/conversations/{cid}/messages/{aid}/feedback",
            json={"rating": "down", "reason": "spam"},
            headers=OTHER_HEADERS,
        ),
    ):
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "conversation_not_found"

    other_list = client.get("/ai/conversations", headers=OTHER_HEADERS)
    assert other_list.status_code == 200
    assert other_list.json()["conversations"] == []

    # The owner's conversation was never modified.
    assert _messages(client, cid) == before
    assert runtime.get_conversation(cid, USER_ID)["title"] == "Find Italian restaurants in Jaipur"


# --------------------------------------------------------------------------- #
# Feedback
# --------------------------------------------------------------------------- #
def test_feedback_persists_replaces_reason_and_rejects_bad_targets(api):
    runtime = _make_runtime()
    client = api(runtime)
    first = _start_chat(client, "Find Italian restaurants in Jaipur")
    cid = first["conversation_id"]
    uid = first["user_message_id"]
    aid = first["assistant_message_id"]

    up = client.put(
        f"/ai/conversations/{cid}/messages/{aid}/feedback",
        json={"rating": "up"},
        headers=AUTH_HEADERS,
    )
    assert up.status_code == 200, up.text
    assert up.json()["rating"] == "up"
    assert up.json()["reason"] is None
    assert up.json()["message_id"] == aid
    assert up.json()["conversation_id"] == cid

    down = client.put(
        f"/ai/conversations/{cid}/messages/{aid}/feedback",
        json={"rating": "down", "reason": "  Wrong   area  "},
        headers=AUTH_HEADERS,
    )
    assert down.status_code == 200
    assert down.json()["rating"] == "down"
    assert down.json()["reason"] == "Wrong area"
    messages = _messages(client, cid)
    assert len(messages) == 2
    assert messages[1]["feedback"]["rating"] == "down"
    assert messages[1]["feedback"]["reason"] == "Wrong area"
    assert messages[0]["feedback"] is None

    # Replacing the reason updates the same message in place.
    replace = client.put(
        f"/ai/conversations/{cid}/messages/{aid}/feedback",
        json={"rating": "down", "reason": "Outdated menu"},
        headers=AUTH_HEADERS,
    )
    assert replace.status_code == 200
    assert replace.json()["reason"] == "Outdated menu"
    messages = _messages(client, cid)
    assert len(messages) == 2
    assert messages[1]["feedback"]["reason"] == "Outdated menu"

    # Up clears any previous reason (reason is only stored for thumbs down).
    up_with_reason = client.put(
        f"/ai/conversations/{cid}/messages/{aid}/feedback",
        json={"rating": "up", "reason": "ignored"},
        headers=AUTH_HEADERS,
    )
    assert up_with_reason.status_code == 200
    assert up_with_reason.json()["rating"] == "up"
    assert up_with_reason.json()["reason"] is None
    assert _messages(client, cid)[1]["feedback"]["reason"] is None

    # Invalid payloads and wrong targets.
    assert client.put(
        f"/ai/conversations/{cid}/messages/{aid}/feedback",
        json={"rating": "meh"},
        headers=AUTH_HEADERS,
    ).status_code == 422
    # Text is cleaned/truncated server-side to the 300-char reason cap.
    long_reason = client.put(
        f"/ai/conversations/{cid}/messages/{aid}/feedback",
        json={"rating": "down", "reason": "x" * 301},
        headers=AUTH_HEADERS,
    )
    assert long_reason.status_code == 200
    assert long_reason.json()["reason"] == "x" * 299 + "…"
    assert client.put(
        f"/ai/conversations/{cid}/messages/{aid}/feedback",
        json={"rating": "up", "extra": True},
        headers=AUTH_HEADERS,
    ).status_code == 422
    user_target = client.put(
        f"/ai/conversations/{cid}/messages/{uid}/feedback",
        json={"rating": "up"},
        headers=AUTH_HEADERS,
    )
    assert user_target.status_code == 404
    assert user_target.json()["code"] == "message_not_found"


# --------------------------------------------------------------------------- #
# History list / search / rename / delete
# --------------------------------------------------------------------------- #
def test_history_list_search_rename_delete(api):
    runtime = _make_runtime(clock=_advancing_clock())
    client = api(runtime)

    conv_a = _start_chat(client, "Find Italian restaurants in Jaipur")
    conv_b = _start_chat(client, "Need a rooftop cafe with wifi")
    cid_a, cid_b = conv_a["conversation_id"], conv_b["conversation_id"]

    listed = client.get("/ai/conversations", headers=AUTH_HEADERS)
    assert listed.status_code == 200
    payload = listed.json()
    assert payload["query"] is None
    assert [c["conversation_id"] for c in payload["conversations"]] == [cid_b, cid_a]
    assert payload["total"] == 2
    assert payload["conversations"][0]["title"] == "Need a rooftop cafe with wifi"
    assert payload["conversations"][0]["message_count"] == 2
    assert payload["conversations"][0]["preview"]

    # Title search is case-insensitive.
    by_title = client.get("/ai/conversations", params={"q": "ROOFTOP"}, headers=AUTH_HEADERS)
    assert [c["conversation_id"] for c in by_title.json()["conversations"]] == [cid_b]
    assert by_title.json()["query"] == "ROOFTOP"

    # Content search matches stored message text, not just the title.
    by_content = client.get("/ai/conversations", params={"q": "italian"}, headers=AUTH_HEADERS)
    assert [c["conversation_id"] for c in by_content.json()["conversations"]] == [cid_a]

    # Regex metacharacters in a search query are treated as literals.
    assert client.get(
        "/ai/conversations", params={"q": ".*"}, headers=AUTH_HEADERS
    ).json()["conversations"] == []
    assert client.get(
        "/ai/conversations", params={"q": "("}, headers=AUTH_HEADERS
    ).status_code == 200

    # Rename.
    renamed = client.patch(
        f"/ai/conversations/{cid_a}",
        json={"title": "  Jaipur dinner  "},
        headers=AUTH_HEADERS,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["title"] == "Jaipur dinner"
    assert renamed.json()["conversation_id"] == cid_a
    assert runtime.get_conversation(cid_a, USER_ID)["title"] == "Jaipur dinner"
    assert client.patch(
        f"/ai/conversations/{cid_a}", json={"title": "   "}, headers=AUTH_HEADERS
    ).status_code == 422
    # Overlong titles are cleaned/truncated to the 80-char limit.
    long_title = client.patch(
        f"/ai/conversations/{cid_a}",
        json={"title": "x" * 81},
        headers=AUTH_HEADERS,
    )
    assert long_title.status_code == 200
    assert long_title.json()["title"] == "x" * 79 + "…"
    assert client.patch(
        f"/ai/conversations/{cid_a}",
        json={"title": "ok", "extra": "no"},
        headers=AUTH_HEADERS,
    ).status_code == 422

    # Deleting another user's conversation fails and keeps the data.
    assert client.delete(f"/ai/conversations/{cid_a}", headers=OTHER_HEADERS).status_code == 404
    assert cid_a in runtime.checkpointer.storage

    # Delete removes the metadata document and the LangGraph checkpoints.
    deleted = client.delete(f"/ai/conversations/{cid_a}", headers=AUTH_HEADERS)
    assert deleted.status_code == 200
    assert deleted.json() == {"conversation_id": cid_a, "deleted": True}
    assert cid_a not in runtime.checkpointer.storage
    assert client.get(f"/ai/conversations/{cid_a}", headers=AUTH_HEADERS).status_code == 404
    assert client.delete(f"/ai/conversations/{cid_a}", headers=AUTH_HEADERS).status_code == 404
    remaining = client.get("/ai/conversations", headers=AUTH_HEADERS).json()["conversations"]
    assert [c["conversation_id"] for c in remaining] == [cid_b]

    # The other conversation is unaffected.
    assert len(_messages(client, cid_b)) == 2


# --------------------------------------------------------------------------- #
# Concurrency / duplicate prevention
# --------------------------------------------------------------------------- #
def test_concurrent_edit_and_regenerate_never_duplicate_messages(api):
    runtime = _make_runtime(llm=ScriptedLLM([ITALIAN]))
    client = api(runtime)
    first = _start_chat(client, "Find Italian restaurants in Jaipur")
    cid = first["conversation_id"]
    uid = first["user_message_id"]
    aid = first["assistant_message_id"]

    barrier = threading.Barrier(4)

    def edit_worker(index):
        barrier.wait(timeout=5)
        try:
            data = runtime.edit_message(
                conversation_id=cid,
                user_id=USER_ID,
                message_id=uid,
                message=f"Find Italian restaurants in Jaipur edit {index}",
            )
            return ("ok", data)
        except AIError as exc:
            return ("error", exc.code)

    def regen_worker():
        barrier.wait(timeout=5)
        try:
            data = runtime.regenerate_message(
                conversation_id=cid, user_id=USER_ID, message_id=aid
            )
            return ("ok", data)
        except AIError as exc:
            return ("error", exc.code)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(edit_worker, 1),
            pool.submit(edit_worker, 2),
            pool.submit(regen_worker),
            pool.submit(regen_worker),
        ]
        results = [future.result(timeout=20) for future in futures]

    edits = [value for status, value in results if status == "ok" and "user_message_id" in value]
    assert len(edits) >= 2
    for status, value in results:
        if status == "error":
            assert value == "message_not_found"
        else:
            assert value["conversation_id"] == cid
            assert value["user_message_id"] == uid

    messages = _messages(client, cid)
    assert len(messages) == 2
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["id"] == uid
    assert messages[0]["content"].startswith("Find Italian restaurants in Jaipur edit")
    assert messages[1]["id"] != aid
    assert len({m["id"] for m in messages}) == 2
    state_messages = _latest_state_messages(runtime, cid)
    assert len(state_messages) == 2
    assert state_messages[0]["content"] == messages[0]["content"]
    assert state_messages[1]["content"] == messages[1]["content"]
    assert cid not in runtime._pending_forks


def test_concurrent_identical_feedback_creates_single_record(api):
    runtime = _make_runtime()
    client = api(runtime)
    first = _start_chat(client, "Find Italian restaurants in Jaipur")
    cid = first["conversation_id"]
    aid = first["assistant_message_id"]
    barrier = threading.Barrier(6)

    def worker():
        barrier.wait(timeout=5)
        return runtime.set_message_feedback(
            conversation_id=cid,
            user_id=USER_ID,
            message_id=aid,
            rating="down",
            reason="Wrong area",
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = [future.result(timeout=20) for future in [pool.submit(worker) for _ in range(6)]]
    assert all(item["rating"] == "down" and item["reason"] == "Wrong area" for item in results)
    messages = _messages(client, cid)
    assert len(messages) == 2
    assert messages[1]["feedback"]["rating"] == "down"
    assert messages[1]["feedback"]["reason"] == "Wrong area"


# --------------------------------------------------------------------------- #
# Streaming cancellation (sync + async)
# --------------------------------------------------------------------------- #
def test_sync_stream_cancel_new_thread_is_not_persisted():
    runtime = _make_runtime(llm=ScriptedLLM([ITALIAN]))
    gen = runtime.stream_chat(
        message="Find Italian restaurants in Jaipur", user_id=USER_ID
    )
    seen = []
    try:
        for event in gen:
            seen.append(event["event"])
            if event["event"] == "token":
                gen.close()
                break
    finally:
        gen.close()
    assert "token" in seen
    assert "done" not in seen
    assert runtime.conversation_store.list_conversations(USER_ID) == []
    assert runtime.checkpointer.storage == {}
    assert runtime.checkpointer.writes == {}


def test_sync_stream_cancel_existing_thread_rewinds_next_turn():
    llm = ScriptedLLM([ITALIAN])
    runtime = _make_runtime(llm=llm)
    first = runtime.chat(message="Find Italian restaurants in Jaipur", user_id=USER_ID)
    cid = first["conversation_id"]
    original_messages = runtime.get_conversation(cid, USER_ID)["messages"]
    assert len(original_messages) == 2

    gen = runtime.stream_chat(
        message="Aborted Italian follow-up",
        user_id=USER_ID,
        conversation_id=cid,
    )
    try:
        for event in gen:
            if event["event"] == "token":
                gen.close()
                break
    finally:
        gen.close()

    # The aborted turn is not in public history or pending-fork state mismatch.
    after_cancel = runtime.get_conversation(cid, USER_ID)
    assert [m["id"] for m in after_cancel["messages"]] == [m["id"] for m in original_messages]
    assert cid in runtime._pending_forks

    follow_up = runtime.chat(
        message="Next real request", user_id=USER_ID, conversation_id=cid
    )
    assert follow_up["conversation_id"] == cid
    assert cid not in runtime._pending_forks
    messages = runtime.get_conversation(cid, USER_ID)["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[2]["content"] == "Next real request"
    assert all("Aborted" not in m["content"] for m in messages)

    # The follow-up turn ran from the pre-cancel checkpoint, so the model only
    # saw the original persisted pair as history.
    recent = llm.extract_contexts[-1]["context"]["recent_messages"]
    assert [item["content"] for item in recent] == [
        "Find Italian restaurants in Jaipur",
        first["message"],
    ]
    state_messages = _latest_state_messages(runtime, cid)
    assert [m["content"] for m in state_messages] == [
        "Find Italian restaurants in Jaipur",
        first["message"],
        "Next real request",
        follow_up["message"],
    ]


def test_async_stream_cancel_new_and_existing_thread():
    async def scenario():
        runtime = _make_runtime(llm=ScriptedLLM([ITALIAN]))

        # New thread cancellation removes checkpoints and persists nothing.
        gen = await runtime.astream_chat(
            message="Find Italian restaurants in Jaipur", user_id=USER_ID
        )
        seen = []
        try:
            async for event in gen:
                seen.append(event["event"])
                if event["event"] == "token":
                    await gen.aclose()
                    break
        finally:
            await gen.aclose()
        assert "token" in seen and "done" not in seen
        assert runtime.conversation_store.list_conversations(USER_ID) == []
        assert runtime.checkpointer.storage == {}

        # Existing thread: cancel keeps the persisted history and forks the
        # next turn back to the pre-cancel checkpoint.
        first = await runtime.achat(
            message="Find Italian restaurants in Jaipur", user_id=USER_ID
        )
        cid = first["conversation_id"]
        gen2 = await runtime.astream_chat(
            message="Aborted async follow-up",
            user_id=USER_ID,
            conversation_id=cid,
        )
        try:
            async for event in gen2:
                if event["event"] == "token":
                    await gen2.aclose()
                    break
        finally:
            await gen2.aclose()
        messages = runtime.get_conversation(cid, USER_ID)["messages"]
        assert len(messages) == 2
        assert all("Aborted" not in m["content"] for m in messages)
        assert cid in runtime._pending_forks

        follow_up = await runtime.achat(
            message="Async follow-up", user_id=USER_ID, conversation_id=cid
        )
        messages = runtime.get_conversation(cid, USER_ID)["messages"]
        assert [m["content"] for m in messages] == [
            "Find Italian restaurants in Jaipur",
            first["message"],
            "Async follow-up",
            follow_up["message"],
        ]
        recent = runtime.llm.extract_contexts[-1]["context"]["recent_messages"]
        assert [item["content"] for item in recent] == [
            "Find Italian restaurants in Jaipur",
            first["message"],
        ]
        state_messages = _latest_state_messages(runtime, cid)
        assert [m["content"] for m in state_messages] == [
            "Find Italian restaurants in Jaipur",
            first["message"],
            "Async follow-up",
            follow_up["message"],
        ]
        assert cid not in runtime._pending_forks

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Rewind failure recovery
# --------------------------------------------------------------------------- #
class _FailNextInvokeGraph:
    """Wrap a real graph and raise before delegating the next matching invoke."""

    def __init__(self, inner, fail_when):
        self._inner = inner
        self._fail_when = fail_when
        self.failed = False

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def invoke(self, payload, config=None):
        if not self.failed and self._fail_when(config or {}):
            self.failed = True
            raise RuntimeError("injected graph failure")
        return self._inner.invoke(payload, config=config)


def test_rewind_fork_failure_restores_history_and_sets_pending_fork():
    runtime = _make_runtime(llm=ScriptedLLM([ITALIAN]))
    first = runtime.chat(message="Find Italian restaurants in Jaipur", user_id=USER_ID)
    cid = first["conversation_id"]
    original = runtime.get_conversation(cid, USER_ID)["messages"]
    latest_checkpoint = runtime._latest_checkpoint_id(cid)
    assert latest_checkpoint

    runtime.graph = _FailNextInvokeGraph(
        runtime.graph,
        lambda config: bool((config.get("configurable") or {}).get("checkpoint_id")),
    )

    with pytest.raises(AIError):
        runtime.edit_message(
            conversation_id=cid,
            user_id=USER_ID,
            message_id=first["user_message_id"],
            message="Edited message that failed",
        )

    # Public history is untouched and the next turn is pointed back at the
    # last completed checkpoint matching it.
    after_failure = runtime.get_conversation(cid, USER_ID)["messages"]
    assert [m["id"] for m in after_failure] == [m["id"] for m in original]
    assert after_failure[0]["content"] == "Find Italian restaurants in Jaipur"
    assert runtime._pending_forks.get(cid) == latest_checkpoint

    follow_up = runtime.chat(
        message="Follow-up after failed edit", user_id=USER_ID, conversation_id=cid
    )
    assert runtime._pending_forks.get(cid) is None
    messages = runtime.get_conversation(cid, USER_ID)["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[2]["content"] == "Follow-up after failed edit"
    state_messages = _latest_state_messages(runtime, cid)
    assert [m["content"] for m in state_messages] == [
        "Find Italian restaurants in Jaipur",
        first["message"],
        "Follow-up after failed edit",
        follow_up["message"],
    ]


def test_rewind_fallback_failure_seeds_next_turn_from_public_history():
    runtime = _make_runtime(llm=ScriptedLLM([ITALIAN]))
    first = runtime.chat(message="Find Italian restaurants in Jaipur", user_id=USER_ID)
    cid = first["conversation_id"]
    original = runtime.get_conversation(cid, USER_ID)["messages"]

    # Simulate a thread whose checkpoints are missing: edit must take the
    # fallback path (delete + clean branch), which we make fail once.
    runtime._delete_thread(cid)
    runtime.graph = _FailNextInvokeGraph(runtime.graph, lambda config: True)

    with pytest.raises(AIError):
        runtime.edit_message(
            conversation_id=cid,
            user_id=USER_ID,
            message_id=first["user_message_id"],
            message="Fallback edit that failed",
        )

    assert runtime.graph.failed is True
    after_failure = runtime.get_conversation(cid, USER_ID)["messages"]
    assert [m["id"] for m in after_failure] == [m["id"] for m in original]
    assert cid not in runtime.checkpointer.storage
    assert cid in runtime._pending_seeds

    follow_up = runtime.chat(
        message="Follow-up after fallback failure",
        user_id=USER_ID,
        conversation_id=cid,
    )
    assert cid not in runtime._pending_seeds
    messages = runtime.get_conversation(cid, USER_ID)["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    # The compact public history was seeded into the fresh thread, so the
    # model still saw the original turn even though all checkpoints were gone.
    recent = runtime.llm.extract_contexts[-1]["context"]["recent_messages"]
    assert [item["content"] for item in recent] == [
        "Find Italian restaurants in Jaipur",
        first["message"],
    ]
    state_messages = _latest_state_messages(runtime, cid)
    assert [m["content"] for m in state_messages] == [
        "Find Italian restaurants in Jaipur",
        first["message"],
        "Follow-up after fallback failure",
        follow_up["message"],
    ]


# --------------------------------------------------------------------------- #
# Structured response types after edit / regenerate
# --------------------------------------------------------------------------- #
def _structured_response(rtype: str, message: str) -> dict:
    intent = {
        "restaurant": "cuisine_search",
        "menu": "menu_search",
        "table": "restaurant_details",
        "timings": "restaurant_details",
        "availability": "availability_check",
    }[rtype]
    response = {
        "conversation_id": "",
        "response_type": rtype,
        "message": f"{rtype} reply for: {message}",
        "intent": intent,
        "preferences": {},
        "recommendations": [],
        "menu_items": [],
        "tables": [],
        "timings": None,
        "availability": None,
        "follow_up_question": None,
        "follow_up_suggestions": ["Show details", "Check availability"],
        "sources": [],
        "metadata": {
            "rag_used": False,
            "rag_attempted": False,
            "rag_empty": False,
            "ml_used": False,
            "ranking_mode": "structured_fallback",
            "fallback_reason": None,
            "degraded": False,
            "latency_ms": {"total": 1.0},
            "token_usage": {"total_tokens": 10},
            "errors": [],
        },
    }
    if rtype == "restaurant":
        response["recommendations"] = [
            {
                "restaurant_id": R1,
                "name": "Olive & Ember",
                "slug": "olive-ember",
                "detail_url": "/restaurant/olive-ember",
                "reason": "Grounded match",
                "cuisines": ["Italian"],
                "city": "Jaipur",
            }
        ]
    elif rtype == "menu":
        response["menu_items"] = [
            {
                "item_id": "m1",
                "name": "Margherita Pizza",
                "price": 450.0,
                "food_type": "veg",
                "is_recommended": True,
                "restaurant_name": "Olive & Ember",
            }
        ]
    elif rtype == "table":
        response["tables"] = [
            {
                "table_id": "t1",
                "name": "T-1",
                "capacity": 2,
                "price": 50.0,
                "price_source": "override",
            }
        ]
    elif rtype == "timings":
        response["timings"] = {
            "restaurant_id": R1,
            "restaurant_name": "Olive & Ember",
            "restaurant_slug": "olive-ember",
            "timezone": "Asia/Kolkata",
            "is_open_now": True,
            "current_day": "Thursday",
            "today_summary": "10:00 AM - 10:00 PM",
            "days": [
                {
                    "day": "thu",
                    "label": "Thursday",
                    "open_minutes": 600,
                    "close_minutes": 1320,
                    "open_time": "10:00",
                    "close_time": "22:00",
                    "is_closed": False,
                }
            ],
        }
    elif rtype == "availability":
        response["availability"] = {
            "available": True,
            "date": "2026-12-24",
            "party_size": 2,
            "slots": ["19:00", "19:30"],
        }
    return response


class _StructuredCheckpointer:
    """Checkpointer shim kept in sync with the scripted graph below."""

    def __init__(self):
        self.storage: dict = {}
        self.writes: dict = {}
        self.graph = None

    def delete_thread(self, cid):
        self.storage.pop(cid, None)
        self.writes.pop(cid, None)
        if self.graph is not None:
            self.graph._checkpoints.pop(cid, None)


class _StructuredGraph:
    """Deterministic graph returning a fixed structured response type per turn."""

    def __init__(self, checkpointer: _StructuredCheckpointer):
        self._checkpoints: dict[str, list[dict]] = {}
        self._seq = 0
        self._checkpointer = checkpointer
        checkpointer.graph = self

    @staticmethod
    def _rtype(message: str) -> str:
        lowered = str(message).lower()
        for rtype in ("availability", "timings", "table", "menu"):
            if rtype in lowered:
                return rtype
        return "restaurant"

    @staticmethod
    def _snapshot(cid: str, cp: dict) -> dict:
        return {
            "config": {
                "configurable": {
                    "thread_id": cid,
                    "checkpoint_ns": "",
                    "checkpoint_id": cp["id"],
                }
            },
            "values": cp["state"],
            "next": cp["next"],
        }

    def get_state(self, config):
        cid = config["configurable"]["thread_id"]
        items = self._checkpoints.get(cid) or []
        if not items:
            return {"config": {"configurable": {"thread_id": cid, "checkpoint_ns": ""}}, "values": {}, "next": ()}
        return self._snapshot(cid, items[-1])

    def get_state_history(self, config):
        cid = config["configurable"]["thread_id"]
        items = self._checkpoints.get(cid) or []
        return [self._snapshot(cid, cp) for cp in reversed(items)]

    def _base_from_config(self, cid: str, config, payload) -> list[dict]:
        configurable = (config or {}).get("configurable") or {}
        checkpoint_id = configurable.get("checkpoint_id")
        items = self._checkpoints.setdefault(cid, [])
        if checkpoint_id:
            for index, cp in enumerate(items):
                if cp["id"] == checkpoint_id:
                    del items[index + 1 :]
                    return [dict(m) for m in cp["state"]["messages"]]
        if items:
            return [dict(m) for m in items[-1]["state"]["messages"]]
        return [dict(m) for m in (payload.get("messages") or [])]

    def invoke(self, payload, config=None):
        cid = payload["conversation_id"]
        config = config or {}
        message = str(payload.get("message") or "")
        history = self._base_from_config(cid, config, payload)
        rtype = self._rtype(message)
        response = _structured_response(rtype, message)
        response["conversation_id"] = cid
        at = "2026-12-24T10:00:00+00:00"
        history.append({"role": "user", "content": message, "at": at})
        history.append(
            {
                "role": "assistant",
                "content": response["message"],
                "at": at,
                "intent": response["intent"],
                "response_type": rtype,
                "recommendations": [],
                "follow_up_question": None,
            }
        )
        state = {
            "messages": [dict(m) for m in history],
            "response": response,
            "turn_started_at": 1767000000.0,
            "tool_trace": [],
        }
        self._seq += 1
        cp = {"id": f"cp-{self._seq:04d}", "state": state, "next": ()}
        self._checkpoints.setdefault(cid, []).append(cp)
        self._checkpointer.storage.setdefault(cid, {})[cp["id"]] = state
        return state


def _structured_runtime():
    checkpointer = _StructuredCheckpointer()
    graph = _StructuredGraph(checkpointer)
    return _make_runtime(
        llm=ScriptedLLM([ITALIAN]),
        graph=graph,
        checkpointer=checkpointer,
    )


def _assert_type_payload(data: dict, rtype: str):
    assert data["response_type"] == rtype, data
    recs = data["recommendations"]
    menu = data["menu_items"]
    tables = data["tables"]
    timings = data["timings"]
    availability = data["availability"]
    if rtype == "restaurant":
        assert len(recs) >= 1
        assert menu == [] and tables == [] and timings is None and availability is None
    elif rtype == "menu":
        assert recs == [] and tables == [] and timings is None and availability is None
        assert len(menu) >= 1
    elif rtype == "table":
        assert recs == [] and menu == [] and timings is None and availability is None
        assert len(tables) >= 1
    elif rtype == "timings":
        assert recs == [] and menu == [] and tables == [] and availability is None
        assert isinstance(timings, dict) and timings["restaurant_name"]
    elif rtype == "availability":
        assert recs == [] and menu == [] and tables == [] and timings is None
        assert isinstance(availability, dict) and availability["available"] is True


def _assert_stored_type(message: dict, rtype: str):
    assert message["role"] == "assistant"
    assert message["response_type"] == rtype
    _assert_type_payload(message, rtype)


@pytest.mark.parametrize(
    "rtype", ["restaurant", "menu", "table", "timings", "availability"]
)
def test_structured_response_type_survives_edit_and_regenerate(api, rtype):
    runtime = _structured_runtime()
    client = api(runtime)

    first = _start_chat(client, f"Please show the {rtype} details")
    cid = first["conversation_id"]
    uid = first["user_message_id"]
    aid = first["assistant_message_id"]
    _assert_type_payload(first, rtype)
    stored = _messages(client, cid)
    assert len(stored) == 2
    assert stored[0]["id"] == uid
    _assert_stored_type(stored[1], rtype)

    # Regenerate: same structured type, fresh assistant id, no duplicate user.
    regen = client.post(
        f"/ai/conversations/{cid}/messages/{aid}/regenerate",
        json={},
        headers=AUTH_HEADERS,
    )
    assert regen.status_code == 200, regen.text
    regenerated = regen.json()
    assert regenerated["user_message_id"] == uid
    assert regenerated["assistant_message_id"] != aid
    _assert_type_payload(regenerated, rtype)
    stored = _messages(client, cid)
    assert [m["role"] for m in stored] == ["user", "assistant"]
    assert stored[0]["id"] == uid
    assert stored[1]["id"] == regenerated["assistant_message_id"]
    _assert_stored_type(stored[1], rtype)

    # Edit: rewritten user message keeps its id and the reply keeps its type.
    edit = client.post(
        f"/ai/conversations/{cid}/messages/{uid}/edit",
        json={"message": f"Show the {rtype} details again"},
        headers=AUTH_HEADERS,
    )
    assert edit.status_code == 200, edit.text
    edited = edit.json()
    assert edited["user_message_id"] == uid
    assert edited["assistant_message_id"] != regenerated["assistant_message_id"]
    _assert_type_payload(edited, rtype)
    stored = _messages(client, cid)
    assert stored[0]["content"] == f"Show the {rtype} details again"
    assert stored[1]["id"] == edited["assistant_message_id"]
    _assert_stored_type(stored[1], rtype)

    # Stored/checkpoint history match after both rewinds.
    state_messages = _latest_state_messages(runtime, cid)
    assert len(state_messages) == 2
    assert state_messages[0]["content"] == f"Show the {rtype} details again"
    assert state_messages[1]["content"] == edited["message"]
