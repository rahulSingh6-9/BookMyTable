"""Conversation metadata persistence + LangGraph checkpoint lifecycle.

LangGraph state checkpoints are stored in MongoDB via ``MongoDBSaver``
(``ai_checkpoints`` / ``ai_checkpoint_writes`` collections). This module adds
an ``ai_conversations`` collection that records ownership (the server-verified
user id), public message history, the conversation title and an expiry date.

Security model:
  * The conversation id is never treated as authorization. Every read, append,
    message action and delete verifies that the stored owner matches the
    authenticated user.
  * A conversation id supplied by a client must already exist and belong to
    that user; unknown or foreign ids return the same 404 (no existence leak).
    Message ids are only resolved *inside* an already-owned conversation, so a
    foreign conversation or a message from another conversation both surface
    as ``message_not_found`` (after the ownership check).
  * Deleting a conversation removes its metadata document and all LangGraph
    checkpoints/writes for that thread.
  * Retention: ``expires_at`` carries a MongoDB TTL index (0 seconds) and the
    checkpoint collections carry a TTL policy in seconds.

Message identity:
  * Every stored message carries a server-assigned ``id`` (``uuid4().hex``).
    Legacy messages saved before ids existed get a deterministic fallback id
    (``msg0000``, ``msg0001``, ...) by position so clients can target them.
  * User messages never carry feedback; assistant messages may carry one
    feedback record ``{"rating": "up" | "down", "reason": str | None, "at": iso}``.
"""
from __future__ import annotations

import copy
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from app.core.exceptions import (
    AIError,
    ConversationNotFoundError,
    InvalidRequestError,
    MessageNotFoundError,
)
from app.core.text import clean_message, clean_text, escape_regex

logger = logging.getLogger(__name__)

MAX_STORED_MESSAGES = 100
MAX_TITLE_LENGTH = 80
MAX_FEEDBACK_REASON_LENGTH = 300
MAX_SEARCH_QUERY_LENGTH = 80
VALID_ROLES = {"user", "assistant"}
FEEDBACK_RATINGS = {"up", "down"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return _aware(parsed)
    return None


def _iso(value: Any) -> str:
    dt = _aware(value) or _utcnow()
    return dt.isoformat()


def make_title(message: str) -> str:
    text = clean_text(message, max_length=60)
    if not text:
        return "New conversation"
    return text[0].upper() + text[1:]


def _new_message_id() -> str:
    return uuid.uuid4().hex


def _fallback_message_id(index: int) -> str:
    return f"msg{index:04d}"


def _valid_entry(item: Any) -> bool:
    return isinstance(item, Mapping) and item.get("role") in VALID_ROLES


def _normalize_entries(raw_messages: Any) -> list[dict[str, Any]]:
    """Return deep-copied stored messages with a stable id and clean fields.

    Invalid entries are dropped before indexing so fallback ids stay stable
    across reads (the same ordering ``get_conversation`` exposes publicly).
    """
    entries: list[dict[str, Any]] = []
    for item in raw_messages or []:
        if not _valid_entry(item):
            continue
        entry = copy.deepcopy(dict(item))
        existing_id = str(entry.get("id") or "").strip()
        entry["id"] = existing_id or _fallback_message_id(len(entries))
        entry["role"] = entry.get("role")
        entry["content"] = entry.get("content") or ""
        feedback = entry.get("feedback")
        if isinstance(feedback, Mapping) and feedback.get("rating") in FEEDBACK_RATINGS:
            entry["feedback"] = {
                "rating": feedback.get("rating"),
                "reason": feedback.get("reason") if isinstance(feedback.get("reason"), str) else None,
                "at": feedback.get("at"),
            }
        else:
            entry["feedback"] = None
        suggestions = entry.get("follow_up_suggestions")
        entry["follow_up_suggestions"] = (
            [s for s in suggestions if isinstance(s, str)] if isinstance(suggestions, list) else []
        )
        entries.append(entry)
    return entries


def _public_message(entry: Mapping[str, Any]) -> dict[str, Any]:
    feedback = entry.get("feedback") if isinstance(entry.get("feedback"), Mapping) else None
    return {
        "id": str(entry.get("id") or ""),
        "role": entry.get("role"),
        "content": entry.get("content") or "",
        "at": _iso(entry.get("at")),
        "intent": entry.get("intent"),
        "response_type": entry.get("response_type"),
        "recommendations": list(entry.get("recommendations") or []),
        "menu_items": list(entry.get("menu_items") or []),
        "tables": list(entry.get("tables") or []),
        "timings": entry.get("timings"),
        "availability": entry.get("availability"),
        "booking_summary": entry.get("booking_summary"),
        "follow_up_question": entry.get("follow_up_question"),
        "follow_up_suggestions": list(entry.get("follow_up_suggestions") or []),
        "preferences": entry.get("preferences"),
        "attachments": list(entry.get("attachments") or []),
        "metadata": entry.get("metadata"),
        "feedback": dict(feedback) if feedback else None,
    }


def _build_user_entry(
    content: Any,
    at: str,
    message_id: str,
    *,
    existing: Mapping[str, Any] | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    base: dict[str, Any] = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
    resolved_attachments = (
        copy.deepcopy(list(attachments))
        if attachments is not None
        else list(base.get("attachments") or [])
    )
    base.update(
        {
            "id": message_id,
            "role": "user",
            "content": clean_text(content, max_length=2000),
            "at": base.get("at") or at,
            "intent": None,
            "response_type": None,
            "recommendations": [],
            "menu_items": [],
            "tables": [],
            "timings": None,
            "availability": None,
            "booking_summary": None,
            "follow_up_question": None,
            "follow_up_suggestions": [],
            "preferences": None,
            "attachments": resolved_attachments,
            "metadata": None,
            "feedback": None,
        }
    )
    return base


def _build_assistant_entry(response: Mapping[str, Any], at: str, message_id: str) -> dict[str, Any]:
    meta_raw = response.get("metadata") if isinstance(response.get("metadata"), Mapping) else {}
    assistant_meta = {
        "rag_used": bool(meta_raw.get("rag_used")),
        "rag_attempted": bool(meta_raw.get("rag_attempted")),
        "rag_empty": bool(meta_raw.get("rag_empty")),
        "ml_used": bool(meta_raw.get("ml_used")),
        "ranking_mode": meta_raw.get("ranking_mode"),
        "fallback_reason": meta_raw.get("fallback_reason"),
        "degraded": bool(meta_raw.get("degraded")),
        "latency_ms": meta_raw.get("latency_ms") or {},
        "token_usage": meta_raw.get("token_usage") or {},
        "errors": meta_raw.get("errors") or [],
        "correlation_id": meta_raw.get("correlation_id"),
    }
    suggestions = response.get("follow_up_suggestions")
    return {
        "id": message_id,
        "role": "assistant",
        "content": clean_text(response.get("message"), max_length=2000),
        "at": at,
        "intent": response.get("intent"),
        "response_type": response.get("response_type"),
        "recommendations": copy.deepcopy(list(response.get("recommendations") or [])),
        "menu_items": copy.deepcopy(list(response.get("menu_items") or [])),
        "tables": copy.deepcopy(list(response.get("tables") or [])),
        "timings": copy.deepcopy(response.get("timings")),
        "availability": copy.deepcopy(response.get("availability")),
        "booking_summary": copy.deepcopy(response.get("booking_summary")),
        "follow_up_question": response.get("follow_up_question"),
        "follow_up_suggestions": (
            [s for s in suggestions if isinstance(s, str)][:4] if isinstance(suggestions, list) else []
        ),
        "preferences": copy.deepcopy(response.get("preferences")),
        "metadata": assistant_meta,
        "feedback": None,
    }


def _summary_from_doc(doc: Mapping[str, Any]) -> dict[str, Any]:
    entries = _normalize_entries(doc.get("messages"))
    preview = ""
    for entry in reversed(entries):
        if entry.get("role") == "assistant" and entry.get("content"):
            preview = clean_text(entry.get("content"), max_length=120)
            break
    if not preview:
        for entry in reversed(entries):
            if entry.get("content"):
                preview = clean_text(entry.get("content"), max_length=120)
                break
    return {
        "conversation_id": str(doc.get("_id")),
        "title": doc.get("title") or "Conversation",
        "preview": preview,
        "message_count": len(entries),
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at")),
        "expires_at": _iso(doc.get("expires_at")),
    }


def _find_message_index(entries: list[dict[str, Any]], message_id: str, *, role: str) -> int:
    target = str(message_id or "").strip()
    if not target:
        raise MessageNotFoundError()
    for index, entry in enumerate(entries):
        if entry.get("id") == target:
            if entry.get("role") != role:
                raise MessageNotFoundError()
            return index
    raise MessageNotFoundError()


class ConversationStore:
    def __init__(
        self,
        db,
        checkpointer: Any | None = None,
        *,
        collection_name: str = "ai_conversations",
        retention_days: int = 30,
        clock=_utcnow,
    ) -> None:
        self._db = db
        self.collection = db[collection_name]
        self.checkpointer = checkpointer
        self.retention_days = max(1, int(retention_days))
        self._clock = clock
        self._indexes_ready = False

    # ------------------------------------------------------------------ #
    # Indexes (TTL retention is additive; existing indexes are untouched)
    # ------------------------------------------------------------------ #
    def ensure_indexes(self) -> None:
        if self._indexes_ready:
            return
        try:
            self.collection.create_index(
                [("user_id", 1), ("updated_at", -1)],
                name="ai_conversations_user_updated",
            )
            self.collection.create_index(
                [("expires_at", 1)],
                name="ai_conversations_expires_ttl",
                expireAfterSeconds=0,
            )
            self._indexes_ready = True
        except Exception as exc:  # pragma: no cover - live server dependent
            logger.warning("conversation_index_setup_failed error_type=%s", type(exc).__name__)

    # ------------------------------------------------------------------ #
    # Ownership / expiry
    # ------------------------------------------------------------------ #
    def _find_owned(self, conversation_id: str, user_id: str) -> dict[str, Any] | None:
        if not conversation_id or not user_id:
            return None
        doc = self.collection.find_one({"_id": conversation_id})
        if not doc:
            return None
        if str(doc.get("user_id") or "") != str(user_id):
            return None
        return doc

    def _is_expired(self, doc: Mapping[str, Any]) -> bool:
        expires_at = _aware(doc.get("expires_at"))
        return bool(expires_at and expires_at <= self._clock())

    def require_owned(self, conversation_id: str, user_id: str) -> dict[str, Any]:
        doc = self._find_owned(conversation_id, user_id)
        if doc is None:
            raise ConversationNotFoundError()
        if self._is_expired(doc):
            # Actively clean up an already-expired conversation (TTL monitor is
            # best-effort); never expose it.
            try:
                self._delete_documents(conversation_id)
            except Exception as exc:  # pragma: no cover
                logger.warning("expired_conversation_cleanup_failed error_type=%s", type(exc).__name__)
            raise ConversationNotFoundError()
        return doc

    # ------------------------------------------------------------------ #
    # Turn persistence
    # ------------------------------------------------------------------ #
    def append_turn(
        self,
        *,
        conversation_id: str,
        user_id: str,
        user_message: str,
        response: Mapping[str, Any],
        user_at: str | None = None,
        user_message_id: str | None = None,
        assistant_message_id: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        """Append one user + assistant pair and return their server ids."""
        self.ensure_indexes()
        now = self._clock()
        now_iso = now.isoformat()
        expires_at = now + timedelta(days=self.retention_days)
        uid = str(user_message_id or "").strip() or _new_message_id()
        aid = str(assistant_message_id or "").strip() or _new_message_id()
        user_entry = _build_user_entry(user_message, user_at or now_iso, uid, attachments=attachments)
        assistant_entry = _build_assistant_entry(response, now_iso, aid)
        update = {
            "$setOnInsert": {
                "_id": conversation_id,
                "user_id": str(user_id),
                "created_at": now,
                "title": make_title(user_message),
            },
            "$set": {
                "updated_at": now,
                "expires_at": expires_at,
                "preferences": dict(response.get("preferences") or {}),
            },
            "$push": {
                "messages": {
                    "$each": [user_entry, assistant_entry],
                    "$slice": -MAX_STORED_MESSAGES,
                }
            },
        }
        result = self.collection.update_one({"_id": conversation_id, "user_id": str(user_id)}, update, upsert=True)
        # Guard against a forged/conflicting id (e.g. foreign doc created between
        # the ownership check and this upsert): never append to another user's doc.
        if getattr(result, "upserted_id", None) is None and getattr(result, "matched_count", 1) == 0:
            raise ConversationNotFoundError()
        return {"user_message_id": uid, "assistant_message_id": aid}

    # ------------------------------------------------------------------ #
    # Edit / regenerate planning (read-only, used before running the graph)
    # ------------------------------------------------------------------ #
    def plan_edit(
        self,
        conversation_id: str,
        user_id: str,
        message_id: str,
        new_message: str,
    ) -> dict[str, Any]:
        """Validate ownership/target and describe the history to rewind to.

        ``prefix`` is the public message list *before* the edited user message;
        the runtime uses it to pick the matching LangGraph checkpoint (or seed a
        fresh branch) so prior preferences/recommendations are rewound too.
        """
        doc = self.require_owned(conversation_id, user_id)
        entries = _normalize_entries(doc.get("messages"))
        index = _find_message_index(entries, message_id, role="user")
        target = entries[index]
        graph_message = clean_message(new_message, max_length=2000)
        stored_message = clean_text(new_message, max_length=2000)
        if not graph_message or not stored_message:
            raise InvalidRequestError(
                "message must not be blank",
                user_message="Please type a message so I can help.",
            )
        return {
            "conversation_id": conversation_id,
            "user_id": str(user_id),
            "message_id": target["id"],
            "message": graph_message,
            "stored_message": stored_message,
            "previous_content": target.get("content") or "",
            "target_index": index,
            "prefix": [_public_message(e) for e in entries[:index]],
            # Complete public history as it exists *before* this action. The
            # runtime uses it to remember the checkpoint to fall back to if the
            # rewound graph run fails and the public history is not replaced.
            "all_messages": [_public_message(e) for e in entries],
            "title": doc.get("title") or "Conversation",
        }

    def plan_regenerate(
        self,
        conversation_id: str,
        user_id: str,
        message_id: str,
    ) -> dict[str, Any]:
        """Validate ownership/target and describe the turn to regenerate.

        The assistant message (and anything after it) is replaced. The user
        prompt that produced it is kept intact - no duplicate user message is
        appended - and its id is returned unchanged.
        """
        doc = self.require_owned(conversation_id, user_id)
        entries = _normalize_entries(doc.get("messages"))
        index = _find_message_index(entries, message_id, role="assistant")
        user_index: int | None = None
        for candidate in range(index - 1, -1, -1):
            if entries[candidate].get("role") == "user":
                user_index = candidate
                break
        if user_index is None:
            raise MessageNotFoundError()
        user_entry = entries[user_index]
        graph_message = clean_message(user_entry.get("content") or "", max_length=2000)
        stored_message = clean_text(user_entry.get("content") or "", max_length=2000)
        if not graph_message or not stored_message:
            raise InvalidRequestError(
                "message must not be blank",
                user_message="Please type a message so I can help.",
            )
        return {
            "conversation_id": conversation_id,
            "user_id": str(user_id),
            "message_id": entries[index]["id"],
            "user_message_id": user_entry["id"],
            "user_entry": copy.deepcopy(user_entry),
            "message": graph_message,
            "stored_message": stored_message,
            "user_index": user_index,
            "target_index": index,
            "prefix": [_public_message(e) for e in entries[:user_index]],
            "all_messages": [_public_message(e) for e in entries],
            "title": doc.get("title") or "Conversation",
        }

    # ------------------------------------------------------------------ #
    # Edit / regenerate persistence (atomic replace after graph success)
    # ------------------------------------------------------------------ #
    def _replace_messages(
        self,
        *,
        conversation_id: str,
        user_id: str,
        prefix_entries: list[dict[str, Any]],
        user_entry: dict[str, Any],
        response: Mapping[str, Any],
        assistant_message_id: str | None = None,
        title: str | None = None,
    ) -> dict[str, str]:
        self.ensure_indexes()
        now = self._clock()
        now_iso = now.isoformat()
        expires_at = now + timedelta(days=self.retention_days)
        aid = str(assistant_message_id or "").strip() or _new_message_id()
        assistant_entry = _build_assistant_entry(response, now_iso, aid)
        messages = [*copy.deepcopy(prefix_entries), copy.deepcopy(user_entry), assistant_entry][-MAX_STORED_MESSAGES:]
        set_fields: dict[str, Any] = {
            "messages": messages,
            "updated_at": now,
            "expires_at": expires_at,
            "preferences": dict(response.get("preferences") or {}),
        }
        if title:
            set_fields["title"] = clean_text(title, max_length=MAX_TITLE_LENGTH) or "Conversation"
        try:
            result = self.collection.update_one(
                {"_id": conversation_id, "user_id": str(user_id)},
                {"$set": set_fields},
            )
        except Exception as exc:
            raise AIError("conversation update failed", code="conversation_store_unavailable") from exc
        if getattr(result, "matched_count", 1) == 0:
            raise ConversationNotFoundError()
        return {"user_message_id": str(user_entry["id"]), "assistant_message_id": aid}

    def edit_turn(
        self,
        *,
        conversation_id: str,
        user_id: str,
        message_id: str,
        message: str,
        response: Mapping[str, Any],
        assistant_message_id: str | None = None,
    ) -> dict[str, str]:
        """Rewrite from the target user message onward with the new turn.

        The edited user message keeps its id and original timestamp; a brand
        new assistant message (new id) is created for the regenerated reply.
        """
        doc = self.require_owned(conversation_id, user_id)
        entries = _normalize_entries(doc.get("messages"))
        index = _find_message_index(entries, message_id, role="user")
        previous = entries[index]
        now_iso = self._clock().isoformat()
        user_entry = _build_user_entry(message, now_iso, previous["id"], existing=previous)
        new_title: str | None = None
        # Keep an auto-generated title in sync with the first message; never
        # overwrite a title the user renamed manually.
        if index == 0 and (doc.get("title") or "") == make_title(previous.get("content") or ""):
            new_title = make_title(message)
        return self._replace_messages(
            conversation_id=conversation_id,
            user_id=str(user_id),
            prefix_entries=entries[:index],
            user_entry=user_entry,
            response=response,
            assistant_message_id=assistant_message_id,
            title=new_title,
        )

    def regenerate_turn(
        self,
        *,
        conversation_id: str,
        user_id: str,
        message_id: str,
        response: Mapping[str, Any],
        assistant_message_id: str | None = None,
    ) -> dict[str, str]:
        """Replace an assistant message (and anything after it) with a reply."""
        doc = self.require_owned(conversation_id, user_id)
        entries = _normalize_entries(doc.get("messages"))
        index = _find_message_index(entries, message_id, role="assistant")
        user_index: int | None = None
        for candidate in range(index - 1, -1, -1):
            if entries[candidate].get("role") == "user":
                user_index = candidate
                break
        if user_index is None:
            raise MessageNotFoundError()
        user_entry = copy.deepcopy(entries[user_index])
        user_entry["feedback"] = None
        user_entry["follow_up_suggestions"] = []
        return self._replace_messages(
            conversation_id=conversation_id,
            user_id=str(user_id),
            prefix_entries=entries[:user_index],
            user_entry=user_entry,
            response=response,
            assistant_message_id=assistant_message_id,
            title=None,
        )

    # ------------------------------------------------------------------ #
    # Feedback
    # ------------------------------------------------------------------ #
    def set_feedback(
        self,
        *,
        conversation_id: str,
        user_id: str,
        message_id: str,
        rating: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently attach/thumbs feedback to one assistant message."""
        if rating not in FEEDBACK_RATINGS:
            raise InvalidRequestError("rating must be 'up' or 'down'")
        doc = self.require_owned(conversation_id, user_id)
        entries = _normalize_entries(doc.get("messages"))
        index = _find_message_index(entries, message_id, role="assistant")
        clean_reason = None
        if rating == "down" and reason:
            clean_reason = clean_text(reason, max_length=MAX_FEEDBACK_REASON_LENGTH) or None
        now_iso = self._clock().isoformat()
        entries[index]["feedback"] = {"rating": rating, "reason": clean_reason, "at": now_iso}
        try:
            # Replacing the normalized array also backfills ids onto legacy
            # messages, so later feedback calls can target them reliably.
            result = self.collection.update_one(
                {"_id": conversation_id, "user_id": str(user_id)},
                {"$set": {"messages": entries}},
            )
        except Exception as exc:
            raise AIError("feedback save failed", code="conversation_store_unavailable") from exc
        if getattr(result, "matched_count", 1) == 0:
            raise ConversationNotFoundError()
        return {
            "conversation_id": conversation_id,
            "message_id": entries[index]["id"],
            "rating": rating,
            "reason": clean_reason,
            "updated_at": now_iso,
        }

    # ------------------------------------------------------------------ #
    # Read
    # ------------------------------------------------------------------ #
    def get_conversation(self, conversation_id: str, user_id: str) -> dict[str, Any]:
        doc = self.require_owned(conversation_id, user_id)
        entries = _normalize_entries(doc.get("messages"))
        return {
            "conversation_id": str(doc.get("_id")),
            "title": doc.get("title") or "Conversation",
            "created_at": _iso(doc.get("created_at")),
            "updated_at": _iso(doc.get("updated_at")),
            "expires_at": _iso(doc.get("expires_at")),
            "preferences": dict(doc.get("preferences") or {}),
            "messages": [_public_message(e) for e in entries],
        }

    def list_conversations(
        self,
        user_id: str,
        *,
        limit: int = 20,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """List the owner's live conversations (most recent first).

        ``query`` performs a case-insensitive substring match over the title and
        every stored message body; regex metacharacters are escaped so a search
        term is never interpreted as a pattern.
        """
        now = self._clock()
        flt: dict[str, Any] = {"user_id": str(user_id), "expires_at": {"$gt": now}}
        clean_query = clean_message(query, max_length=MAX_SEARCH_QUERY_LENGTH) if query else ""
        if clean_query:
            pattern = escape_regex(clean_query)
            flt["$or"] = [
                {"title": {"$regex": pattern, "$options": "i"}},
                {"messages.content": {"$regex": pattern, "$options": "i"}},
            ]
        try:
            cursor = (
                self.collection.find(
                    flt,
                    {
                        "_id": 1,
                        "title": 1,
                        "created_at": 1,
                        "updated_at": 1,
                        "expires_at": 1,
                        "messages": 1,
                    },
                )
                .sort("updated_at", -1)
                .limit(max(1, min(50, int(limit))))
            )
            docs = list(cursor)
        except Exception as exc:
            raise AIError("conversation listing failed", code="conversation_store_unavailable") from exc
        return [_summary_from_doc(doc) for doc in docs]

    def get_summary(self, conversation_id: str, user_id: str) -> dict[str, Any]:
        doc = self.require_owned(conversation_id, user_id)
        return _summary_from_doc(doc)

    # ------------------------------------------------------------------ #
    # Rename
    # ------------------------------------------------------------------ #
    def rename_conversation(self, conversation_id: str, user_id: str, title: str) -> dict[str, Any]:
        self.require_owned(conversation_id, user_id)
        clean_title = clean_text(title, max_length=MAX_TITLE_LENGTH)
        if not clean_title:
            raise InvalidRequestError("title must not be blank", user_message="Please enter a title.")
        now = self._clock()
        try:
            result = self.collection.update_one(
                {"_id": conversation_id, "user_id": str(user_id)},
                {"$set": {"title": clean_title, "updated_at": now}},
            )
        except Exception as exc:
            raise AIError("conversation rename failed", code="conversation_store_unavailable") from exc
        if getattr(result, "matched_count", 1) == 0:
            raise ConversationNotFoundError()
        return self.get_summary(conversation_id, user_id)

    # ------------------------------------------------------------------ #
    # Delete
    # ------------------------------------------------------------------ #
    def _delete_documents(self, conversation_id: str) -> None:
        self.collection.delete_one({"_id": conversation_id})
        if self.checkpointer is not None and hasattr(self.checkpointer, "delete_thread"):
            self.checkpointer.delete_thread(conversation_id)

    def discard_unpersisted_thread(self, conversation_id: str) -> bool:
        """Remove LangGraph checkpoints for a failed, never-persisted thread.

        The metadata-document guard makes this safe even if cleanup is invoked
        after a conversation was persisted: existing history is never removed.
        """
        if not conversation_id:
            return False
        try:
            exists = self.collection.find_one({"_id": conversation_id}) is not None
        except Exception as exc:
            logger.warning(
                "unpersisted_thread_lookup_failed error_type=%s", type(exc).__name__
            )
            return False
        if exists:
            return False
        if self.checkpointer is None or not hasattr(self.checkpointer, "delete_thread"):
            return False
        try:
            self.checkpointer.delete_thread(conversation_id)
        except Exception as exc:
            logger.warning(
                "unpersisted_thread_cleanup_failed error_type=%s", type(exc).__name__
            )
            return False
        return True

    def delete_conversation(self, conversation_id: str, user_id: str) -> dict[str, Any]:
        self.require_owned(conversation_id, user_id)
        try:
            self._delete_documents(conversation_id)
        except Exception as exc:
            logger.error("conversation_delete_failed error_type=%s", type(exc).__name__)
            raise AIError("conversation delete failed", code="conversation_store_unavailable") from exc
        return {"conversation_id": conversation_id, "deleted": True}


__all__ = ["ConversationStore", "make_title", "MAX_STORED_MESSAGES"]
