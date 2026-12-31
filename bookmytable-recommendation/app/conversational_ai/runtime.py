"""Lazy singleton runtime wiring for the AI discovery service.

Nothing connects to MongoDB, loads the embedding model, loads torch or calls
Gemini at import time. The first request builds the runtime; tests inject
fakes through ``AIRuntime`` / dependency overrides or ``set_shared_runtime``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Iterator, Mapping, Sequence

from app.integrations.bmt_backend import AvailabilityClient
from app.core.config import AISettings
from app.conversational_ai.memory.conversation_store import ConversationStore
from app.core.exceptions import (
    AIConfigurationError as RuntimeConfigurationError,
    AIError,
    ConversationNotFoundError,
    RepositoryUnavailableError,
)
from app.conversational_ai.llm.gemini_client import GeminiClient
from app.conversational_ai.agents import build_primary_agent
from app.conversational_ai.graph import GraphDependencies
from app.recommendation.models.ncf_adapter import MLAdapter
from app.conversational_ai.rate_limit import SlidingWindowRateLimiter
from app.conversational_ai.streaming import STATUS_LABELS, iter_text_chunks, status_label
from app.data.repositories.restaurant_repository import RestaurantRepository
from app.retrieval.rag_adapter import VectorAdapter

logger = logging.getLogger(__name__)

SERVICE_NAME = "bookmytable-ai-assistant"
SERVICE_VERSION = "1.1.0"
STREAM_HEARTBEAT_SECONDS = 10.0


def configure_ai_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    numeric = getattr(logging, str(level).upper(), logging.INFO)
    if not root.handlers:
        logging.basicConfig(level=numeric, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    else:
        root.setLevel(numeric)


class AIRuntime:
    """Owns the settings, shared clients and compiled LangGraph workflow."""

    def __init__(
        self,
        settings: AISettings,
        *,
        llm: Any | None = None,
        repo: Any | None = None,
        vector_adapter: Any | None = None,
        ml_adapter: Any | None = None,
        availability_client: Any | None = None,
        conversation_store: Any | None = None,
        checkpointer: Any | None = None,
        graph: Any | None = None,
        client: Any | None = None,
        store: Any | None = None,
        vector_search_service: Any | None = None,
        rate_limiter: Any | None = None,
        owns_client: bool = False,
    ) -> None:
        self.settings = settings
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            int(settings.service_rate_limit_per_minute), 60.0
        )
        self._client = client
        self._owns_client = owns_client
        self._thread_locks: dict[str, threading.Lock] = {}
        self._thread_locks_guard = threading.Lock()
        # Per-thread checkpoint ids for turns that were cancelled/aborted before
        # their response was persisted. The next turn forks from that checkpoint
        # so LangGraph state never contains an unpersisted ghost turn.
        self._pending_forks: dict[str, str] = {}
        # Compact public history to seed the next turn with when a fallback
        # rewind rebuilt the thread from scratch and then failed (the old
        # checkpoints are gone, so the next turn must re-seed from history).
        self._pending_seeds: dict[str, list[dict[str, Any]]] = {}

        self.repo = repo or RestaurantRepository(store)
        self.llm = llm or GeminiClient(settings)
        self.vector_adapter = vector_adapter or VectorAdapter(vector_search_service, enabled=settings.rag_enabled)
        self.ml_adapter = ml_adapter or MLAdapter()
        self.availability_client = availability_client or AvailabilityClient(
            settings.node_backend_url,
            settings.internal_secret,
            timeout_seconds=settings.node_backend_timeout_seconds,
        )
        self.checkpointer = checkpointer
        self.graph = graph or build_primary_agent(
            GraphDependencies(
                settings=settings,
                repo=self.repo,
                llm=self.llm,
                vector_adapter=self.vector_adapter,
                ml_adapter=self.ml_adapter,
                availability_client=self.availability_client,
            ),
            checkpointer=checkpointer,
        )
        self.conversation_store = conversation_store or ConversationStore(
            store,
            checkpointer,
            collection_name=settings.conversation_collection,
            retention_days=settings.conversation_retention_days,
        )

    # ------------------------------------------------------------------ #
    # Construction for production
    # ------------------------------------------------------------------ #
    @classmethod
    def from_settings(cls, settings: AISettings) -> "AIRuntime":
        from app.core.database import create_mongo_client, get_app_db, get_vector_db
        from langgraph.checkpoint.mongodb import MongoDBSaver

        from app.retrieval.embeddings import get_embedding_service
        from app.retrieval.retriever import SemanticSearchService
        from app.retrieval.vector_store import VectorStore

        client = create_mongo_client(settings)
        store = get_app_db(client, settings)
        vector_db = get_vector_db(client, settings)
        vector_store = VectorStore(vector_db, settings.vector_collection_name)
        search_service = SemanticSearchService(vector_store, get_embedding_service())
        ttl_seconds = int(settings.conversation_retention_days) * 86400
        try:
            checkpointer = MongoDBSaver(
                client,
                db_name=settings.app_db_name,
                checkpoint_collection_name=settings.checkpoint_collection,
                writes_collection_name=settings.checkpoint_writes_collection,
                ttl=ttl_seconds,
            )
        except Exception:
            try:
                client.close()
            except Exception:
                pass
            raise
        runtime = cls(
            settings,
            client=client,
            store=store,
            vector_search_service=search_service,
            checkpointer=checkpointer,
            owns_client=True,
        )
        try:
            runtime.conversation_store.ensure_indexes()
        except Exception as exc:  # pragma: no cover - ensure_indexes already logs
            logger.warning("conversation_index_setup_failed error_type=%s", type(exc).__name__)
        return runtime

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Per-thread serialization
    # ------------------------------------------------------------------ #
    def _lock_for(self, conversation_id: str) -> threading.Lock:
        with self._thread_locks_guard:
            # Keep the lock table bounded; locks in active use are held by callers.
            if len(self._thread_locks) > 512:
                for key in list(self._thread_locks.keys())[:256]:
                    lock = self._thread_locks.get(key)
                    if lock is not None and not lock.locked():
                        self._thread_locks.pop(key, None)
            lock = self._thread_locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._thread_locks[conversation_id] = lock
            return lock

    # ------------------------------------------------------------------ #
    # Chat
    # ------------------------------------------------------------------ #
    def chat(
        self,
        *,
        message: str,
        user_id: str,
        conversation_id: str | None = None,
        client_context: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        corr_id = correlation_id or uuid.uuid4().hex
        started = time.perf_counter()
        is_new_thread = not conversation_id

        # Conversation id is a selector, never authorization.
        cid = self._resolve_conversation_id(conversation_id, user_id)

        lock = self._lock_for(cid)
        with lock:
            try:
                payload = self._turn_payload(
                    message=message,
                    user_id=user_id,
                    cid=cid,
                    client_context=client_context,
                    attachments=attachments,
                    corr_id=corr_id,
                )
                seed = self._pop_pending_seed(cid)
                if seed:
                    payload["messages"] = seed
                config = self._turn_config(cid, self._pop_pending_fork(cid))
                try:
                    state = self.graph.invoke(payload, config=config)
                except AIError as exc:
                    self._log_chat_error(corr_id, cid, started, exc)
                    raise
                except Exception as exc:
                    self._log_chat_unexpected_error(corr_id, cid, started, exc)
                    raise AIError("The AI assistant could not complete this request.") from exc
                return self._complete_turn(
                    state=state,
                    message=message,
                    user_id=user_id,
                    cid=cid,
                    corr_id=corr_id,
                    started=started,
                    stream=False,
                )
            except BaseException:
                if is_new_thread:
                    self._discard_unpersisted_thread(cid)
                raise

    async def achat(
        self,
        *,
        message: str,
        user_id: str,
        conversation_id: str | None = None,
        client_context: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Async chat turn: awaits graph.ainvoke / GeminiClient.aextract/agenerate_reply."""
        corr_id = correlation_id or uuid.uuid4().hex
        started = time.perf_counter()
        is_new_thread = not conversation_id

        # Conversation id is a selector, never authorization.
        cid = await asyncio.to_thread(self._resolve_conversation_id, conversation_id, user_id)
        lock = self._lock_for(cid)
        await asyncio.to_thread(lock.acquire)
        try:
            try:
                payload = self._turn_payload(
                    message=message,
                    user_id=user_id,
                    cid=cid,
                    client_context=client_context,
                    attachments=attachments,
                    corr_id=corr_id,
                )
                seed = self._pop_pending_seed(cid)
                if seed:
                    payload["messages"] = seed
                config = self._turn_config(cid, self._pop_pending_fork(cid))
                try:
                    ainvoke = getattr(self.graph, "ainvoke", None)
                    if callable(ainvoke):
                        state = await ainvoke(payload, config=config)
                    else:  # test doubles / non-LangGraph graphs that only expose invoke
                        state = await asyncio.to_thread(self.graph.invoke, payload, config=config)
                except AIError as exc:
                    self._log_chat_error(corr_id, cid, started, exc)
                    raise
                except Exception as exc:
                    self._log_chat_unexpected_error(corr_id, cid, started, exc)
                    raise AIError("The AI assistant could not complete this request.") from exc
                return await asyncio.to_thread(
                    self._complete_turn,
                    state=state,
                    message=message,
                    user_id=user_id,
                    cid=cid,
                    corr_id=corr_id,
                    started=started,
                    stream=False,
                )
            except BaseException:
                if is_new_thread:
                    await asyncio.to_thread(self._discard_unpersisted_thread, cid)
                raise
        finally:
            lock.release()

    # ------------------------------------------------------------------ #
    # Shared turn helpers
    # ------------------------------------------------------------------ #
    def _discard_unpersisted_thread(self, cid: str) -> None:
        discard = getattr(self.conversation_store, "discard_unpersisted_thread", None)
        if not callable(discard):
            return
        try:
            discard(cid)
        except Exception as exc:
            logger.warning("unpersisted_thread_cleanup_failed error_type=%s", type(exc).__name__)

    def _resolve_conversation_id(self, conversation_id: str | None, user_id: str) -> str:
        if not conversation_id:
            return uuid.uuid4().hex
        try:
            self.conversation_store.require_owned(conversation_id, user_id)
        except (ConversationNotFoundError, AIError):
            raise
        except Exception as exc:
            logger.error("conversation_ownership_check_failed error_type=%s", type(exc).__name__)
            raise RepositoryUnavailableError("conversation store unavailable") from exc
        return conversation_id

    def _turn_payload(
        self,
        *,
        message: str,
        user_id: str,
        cid: str,
        client_context: Mapping[str, Any] | None,
        corr_id: str,
        attachments: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean_attachments = [
            dict(a)
            for a in (attachments or [])
            if isinstance(a, Mapping) and a.get("type") == "restaurant" and a.get("restaurant_id")
        ][:3]
        return {
            "message": message,
            "conversation_id": cid,
            "user_id": user_id,
            "correlation_id": corr_id,
            "client_context": dict(client_context or {}),
            "attachments": clean_attachments,
            "rag_enabled": bool(self.settings.rag_enabled),
        }

    @staticmethod
    def _turn_config(cid: str, checkpoint_id: str | None = None) -> dict[str, Any]:
        configurable: dict[str, Any] = {"thread_id": cid, "checkpoint_ns": ""}
        if checkpoint_id:
            configurable["checkpoint_id"] = checkpoint_id
        return {"configurable": configurable, "recursion_limit": 40}

    # ------------------------------------------------------------------ #
    # LangGraph checkpoint rewind helpers (edit / regenerate / aborted turns)
    # ------------------------------------------------------------------ #
    def _pop_pending_fork(self, cid: str) -> str | None:
        with self._thread_locks_guard:
            return self._pending_forks.pop(cid, None)

    def _set_pending_fork(self, cid: str, checkpoint_id: str | None) -> None:
        if not cid or not checkpoint_id:
            return
        with self._thread_locks_guard:
            if len(self._pending_forks) > 512:
                for key in list(self._pending_forks.keys())[:256]:
                    self._pending_forks.pop(key, None)
            self._pending_forks[cid] = checkpoint_id

    def _clear_pending_fork(self, cid: str) -> None:
        with self._thread_locks_guard:
            self._pending_forks.pop(cid, None)

    def _pop_pending_seed(self, cid: str) -> list[dict[str, Any]] | None:
        with self._thread_locks_guard:
            return self._pending_seeds.pop(cid, None)

    def _set_pending_seed(self, cid: str, messages: Sequence[Mapping[str, Any]] | None) -> None:
        compact = self._compact_history(messages or [])
        if not cid or not compact:
            return
        with self._thread_locks_guard:
            if len(self._pending_seeds) > 512:
                for key in list(self._pending_seeds.keys())[:256]:
                    self._pending_seeds.pop(key, None)
            self._pending_seeds[cid] = compact

    def _clear_pending_seed(self, cid: str) -> None:
        with self._thread_locks_guard:
            self._pending_seeds.pop(cid, None)

    @staticmethod
    def _snapshot_attr(snapshot: Any, name: str, default: Any = None) -> Any:
        if isinstance(snapshot, Mapping):
            return snapshot.get(name, default)
        return getattr(snapshot, name, default)

    @classmethod
    def _checkpoint_id_from_config(cls, config: Any) -> str | None:
        if not isinstance(config, Mapping):
            return None
        configurable = config.get("configurable")
        if not isinstance(configurable, Mapping):
            return None
        checkpoint_id = configurable.get("checkpoint_id")
        return str(checkpoint_id) if checkpoint_id else None

    @staticmethod
    def _normalize_match_text(value: Any) -> str:
        return " ".join(str(value or "").split())

    @classmethod
    def _checkpoint_matches_prefix(cls, checkpoint_messages: Any, prefix: Sequence[Mapping[str, Any]]) -> bool:
        """True when checkpoint history equals the tail of the public prefix.

        ``history_max_messages`` trims the graph's copy of the history, so the
        newest checkpoint for a truncated prefix holds only its last messages.
        """
        if not isinstance(checkpoint_messages, (list, tuple)):
            return False
        messages = [
            m for m in checkpoint_messages if isinstance(m, Mapping) and m.get("role") in {"user", "assistant"}
        ]
        if len(messages) > len(prefix):
            return False
        tail = prefix[len(prefix) - len(messages) :] if messages else []
        for stored, public in zip(messages, tail):
            if stored.get("role") != public.get("role"):
                return False
            if cls._normalize_match_text(stored.get("content")) != cls._normalize_match_text(public.get("content")):
                return False
        return True

    def _latest_checkpoint_id(self, cid: str) -> str | None:
        get_state = getattr(self.graph, "get_state", None)
        if not callable(get_state):
            return None
        try:
            snapshot = get_state(self._turn_config(cid))
        except Exception as exc:
            logger.debug("ai_checkpoint_lookup_failed error_type=%s", type(exc).__name__)
            return None
        return self._checkpoint_id_from_config(self._snapshot_attr(snapshot, "config"))

    def _find_fork_checkpoint(self, cid: str, prefix: Sequence[Mapping[str, Any]]) -> str | None:
        """Find the newest checkpoint whose state matches the truncated prefix.

        For a non-empty prefix only *completed* turns (``next == ()``) are
        eligible so the forked turn executes the whole graph from START. For an
        empty prefix any pre-message state works (including intermediate
        checkpoints, which restart from START when invoked with new input).
        """
        get_history = getattr(self.graph, "get_state_history", None)
        if not callable(get_history):
            return None
        try:
            for snapshot in get_history({"configurable": {"thread_id": cid, "checkpoint_ns": ""}}):
                config = self._snapshot_attr(snapshot, "config")
                checkpoint_id = self._checkpoint_id_from_config(config)
                if not checkpoint_id:
                    continue
                configurable = config.get("configurable") if isinstance(config, Mapping) else None
                if isinstance(configurable, Mapping) and configurable.get("checkpoint_ns") not in (None, ""):
                    continue
                values = self._snapshot_attr(snapshot, "values")
                if not isinstance(values, Mapping):
                    continue
                checkpoint_messages = values.get("messages") or []
                if prefix:
                    next_nodes = self._snapshot_attr(snapshot, "next", ())
                    if next_nodes not in ((), [], None):
                        continue
                    if self._checkpoint_matches_prefix(checkpoint_messages, prefix):
                        return checkpoint_id
                elif not checkpoint_messages:
                    return checkpoint_id
        except Exception as exc:
            logger.warning("ai_checkpoint_history_failed error_type=%s", type(exc).__name__)
            return None
        return None

    @staticmethod
    def _compact_history(prefix: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        compact: list[dict[str, Any]] = []
        for item in prefix:
            if not isinstance(item, Mapping) or item.get("role") not in {"user", "assistant"}:
                continue
            compact.append(
                {
                    "role": item.get("role"),
                    "content": item.get("content") or "",
                    "at": item.get("at"),
                    "intent": item.get("intent"),
                    "recommendations": [],
                    "follow_up_question": item.get("follow_up_question"),
                }
            )
        return compact

    def _delete_thread(self, cid: str) -> None:
        checkpointer = self.checkpointer or getattr(self.conversation_store, "checkpointer", None)
        if checkpointer is None or not hasattr(checkpointer, "delete_thread"):
            return
        try:
            checkpointer.delete_thread(cid)
        except Exception as exc:
            logger.warning("ai_checkpoint_delete_failed error_type=%s", type(exc).__name__)

    def _invoke_rewound_with_seed(
        self,
        payload: dict[str, Any],
        cid: str,
        prefix: Sequence[Mapping[str, Any]],
    ) -> Any:
        """Fallback when no matching checkpoint exists: start a clean branch.

        The truncated public history is passed as initial graph messages so the
        model still sees the prior turns; prior preferences/recommendations are
        reset. If the turn fails the half-written branch is removed so no
        unpersisted state is left behind on the thread.
        """
        self._delete_thread(cid)
        seeded = dict(payload)
        compact = self._compact_history(prefix)
        if compact:
            seeded["messages"] = compact
        try:
            return self.graph.invoke(seeded, config=self._turn_config(cid))
        except BaseException:
            self._delete_thread(cid)
            raise

    @staticmethod
    def _log_chat_error(corr_id: str, cid: str, started: float, exc: AIError) -> None:
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        logger.warning(
            json.dumps(
                {
                    "event": "ai_chat_error",
                    "correlation_id": corr_id,
                    "conversation_id": cid,
                    "error_code": exc.code,
                    "reason": getattr(exc, "reason", None),
                    "latency_ms": elapsed,
                }
            )
        )

    @staticmethod
    def _log_chat_unexpected_error(corr_id: str, cid: str, started: float, exc: Exception) -> None:
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        logger.error(
            json.dumps(
                {
                    "event": "ai_chat_unexpected_error",
                    "correlation_id": corr_id,
                    "conversation_id": cid,
                    "error_type": type(exc).__name__,
                    "latency_ms": elapsed,
                }
            )
        )

    def _persist_response(
        self,
        *,
        response_dict: dict[str, Any],
        state: Mapping[str, Any],
        message: str,
        user_id: str,
        cid: str,
        corr_id: str,
    ) -> dict[str, str] | None:
        """Persist public conversation history (owner verified before the turn).

        Returns the server-assigned ``user_message_id`` / ``assistant_message_id``
        on success, or ``None`` when persistence failed (the response is then
        flagged as degraded, preserving the existing graceful-degradation
        contract).
        """
        user_message_id = uuid.uuid4().hex
        assistant_message_id = uuid.uuid4().hex
        attachments = list(state.get("attachments") or []) if isinstance(state, Mapping) else []
        try:
            stored = self.conversation_store.append_turn(
                conversation_id=cid,
                user_id=user_id,
                user_message=message,
                response=response_dict,
                user_at=self._iso_from_epoch(state.get("turn_started_at")),
                user_message_id=user_message_id,
                assistant_message_id=assistant_message_id,
                attachments=attachments or None,
            )
            return {
                "user_message_id": str((stored or {}).get("user_message_id") or user_message_id),
                "assistant_message_id": str((stored or {}).get("assistant_message_id") or assistant_message_id),
            }
        except Exception as exc:
            logger.error(
                json.dumps(
                    {
                        "event": "ai_conversation_persist_failed",
                        "correlation_id": corr_id,
                        "conversation_id": cid,
                        "error_type": type(exc).__name__,
                    }
                )
            )
            meta = dict(response_dict.get("metadata") or {})
            errors = list(meta.get("errors") or [])
            if {"code": "conversation_persist_failed", "stage": "persistence"} not in errors:
                errors.append({"code": "conversation_persist_failed", "stage": "persistence"})
            meta["errors"] = errors
            meta["degraded"] = True
            response_dict["metadata"] = meta
            return None

    def _log_turn_completed(
        self,
        *,
        stream: bool,
        response_dict: dict[str, Any],
        state: Mapping[str, Any],
        user_id: str,
        corr_id: str,
        cid: str,
        total_ms: float,
    ) -> None:
        meta = response_dict.get("metadata") or {}
        record: dict[str, Any] = {
            "event": "ai_chat_stream_completed" if stream else "ai_chat_completed",
            "correlation_id": corr_id,
            "conversation_id": cid,
            "user_ref": _user_ref(user_id),
            "intent": response_dict.get("intent"),
            "recommendation_count": len(response_dict.get("recommendations") or []),
            "rag_used": bool(meta.get("rag_used")),
        }
        if not stream:
            record["rag_empty"] = bool(meta.get("rag_empty"))
        record.update(
            {
                "ml_used": bool(meta.get("ml_used")),
                "ranking_mode": meta.get("ranking_mode"),
                "degraded": bool(meta.get("degraded")),
                "token_usage": meta.get("token_usage") or {},
                "latency_ms": meta.get("latency_ms") or {},
                "total_latency_ms": total_ms,
                "errors": meta.get("errors") or [],
                "tool_trace": state.get("tool_trace") if isinstance(state, Mapping) else [],
            }
        )
        logger.info(json.dumps(record, default=str))

    def _complete_turn(
        self,
        *,
        state: Mapping[str, Any] | None,
        message: str,
        user_id: str,
        cid: str,
        corr_id: str,
        started: float,
        stream: bool,
    ) -> dict[str, Any]:
        state_map: Mapping[str, Any] = state if isinstance(state, Mapping) else {}
        response = state_map.get("response")
        if not isinstance(response, Mapping) or not response.get("message"):
            raise AIError("The AI assistant returned an empty response.")
        response_dict = dict(response)
        response_dict["conversation_id"] = cid
        ids = self._persist_response(
            response_dict=response_dict,
            state=state_map,
            message=message,
            user_id=user_id,
            cid=cid,
            corr_id=corr_id,
        )
        if ids:
            response_dict["user_message_id"] = ids["user_message_id"]
            response_dict["assistant_message_id"] = ids["assistant_message_id"]
        total_ms = round((time.perf_counter() - started) * 1000, 2)
        self._log_turn_completed(
            stream=stream,
            response_dict=response_dict,
            state=state_map,
            user_id=user_id,
            corr_id=corr_id,
            cid=cid,
            total_ms=total_ms,
        )
        return response_dict

    # ------------------------------------------------------------------ #
    # Streaming chat (SSE)
    # ------------------------------------------------------------------ #
    def stream_chat(
        self,
        *,
        message: str,
        user_id: str,
        conversation_id: str | None = None,
        client_context: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        correlation_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Validate ownership eagerly and return an iterator of SSE event dicts.

        Ownership/configuration failures are raised *before* any byte of the
        stream is sent so the HTTP layer can answer with a normal JSON error.
        Failures inside the workflow are delivered as a final ``error`` event.
        """
        corr_id = correlation_id or uuid.uuid4().hex
        is_new_thread = not conversation_id
        cid = self._resolve_conversation_id(conversation_id, user_id)
        return self._stream_turn(
            message=message,
            user_id=user_id,
            cid=cid,
            client_context=client_context,
            attachments=attachments,
            corr_id=corr_id,
            is_new_thread=is_new_thread,
        )

    async def astream_chat(
        self,
        *,
        message: str,
        user_id: str,
        conversation_id: str | None = None,
        client_context: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        correlation_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Awaitable variant of ``stream_chat`` (async ownership check + async graph).

        Ownership/configuration failures are raised *before* any byte of the
        stream is sent. Inside the returned async iterator the workflow runs via
        ``graph.astream(..., stream_mode="updates")``; ``heartbeat`` events are
        emitted while waiting for the next real node update.
        """
        corr_id = correlation_id or uuid.uuid4().hex
        is_new_thread = not conversation_id
        cid = await asyncio.to_thread(self._resolve_conversation_id, conversation_id, user_id)
        return self._astream_turn(
            message=message,
            user_id=user_id,
            cid=cid,
            client_context=client_context,
            attachments=attachments,
            corr_id=corr_id,
            is_new_thread=is_new_thread,
        )

    def _stream_turn(
        self,
        *,
        message: str,
        user_id: str,
        cid: str,
        client_context: Mapping[str, Any] | None,
        corr_id: str,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        is_new_thread: bool = False,
    ) -> Iterator[dict[str, Any]]:
        started = time.perf_counter()
        persisted = False
        pre_turn_checkpoint_id: str | None = None
        cancel: threading.Event | None = None
        with self._lock_for(cid):
            try:
                yield {
                    "event": "status",
                    "data": {"stage": "accepted", "status": "started", "label": status_label("accepted")},
                }
                payload = self._turn_payload(
                    message=message,
                    user_id=user_id,
                    cid=cid,
                    client_context=client_context,
                    attachments=attachments,
                    corr_id=corr_id,
                )
                seed = self._pop_pending_seed(cid)
                if seed:
                    payload["messages"] = seed
                fork_checkpoint_id = self._pop_pending_fork(cid)
                if not is_new_thread:
                    pre_turn_checkpoint_id = fork_checkpoint_id or self._latest_checkpoint_id(cid)
                config = self._turn_config(cid, fork_checkpoint_id)
                graph_stream = getattr(self.graph, "stream", None)
                events_q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
                cancel = threading.Event()
                cancel_event = cancel

                def _run_graph() -> None:
                    accumulated: dict[str, Any] = {}
                    try:
                        if callable(graph_stream):
                            for chunk in graph_stream(payload, config=config, stream_mode="updates"):
                                if cancel_event.is_set():
                                    return
                                if not isinstance(chunk, Mapping):
                                    continue
                                for node, update in chunk.items():
                                    if isinstance(update, Mapping):
                                        accumulated.update(update)
                                    events_q.put(("update", str(node)))
                            events_q.put(("complete", accumulated))
                        else:
                            state = self.graph.invoke(payload, config=config)
                            if not cancel_event.is_set():
                                events_q.put(("update", "finalize"))
                                events_q.put(("complete", dict(state) if isinstance(state, Mapping) else {}))
                    except Exception as exc:  # forwarded to the streaming thread
                        events_q.put(("error", exc))

                worker = threading.Thread(target=_run_graph, name=f"ai-stream-{cid[:8]}", daemon=True)
                worker.start()

                completed_state: Mapping[str, Any] | None = None
                try:
                    while True:
                        try:
                            kind, value = events_q.get(timeout=STREAM_HEARTBEAT_SECONDS)
                        except queue.Empty:
                            if worker.is_alive():
                                yield {"event": "heartbeat", "data": {}}
                                continue
                            try:
                                kind, value = events_q.get_nowait()
                            except queue.Empty:
                                break
                        if kind == "update":
                            node = str(value)
                            if node in STATUS_LABELS:
                                yield {
                                    "event": "status",
                                    "data": {"stage": node, "status": "completed", "label": status_label(node)},
                                }
                            continue
                        if kind == "error":
                            exc = value
                            if isinstance(exc, AIError):
                                self._log_stream_failure(corr_id, cid, started, exc.code, getattr(exc, "reason", None))
                                yield {"event": "error", "data": exc.to_public()}
                            else:
                                self._log_stream_failure(corr_id, cid, started, "unexpected_error", type(exc).__name__)
                                safe = AIError("The AI assistant could not complete this request.")
                                yield {"event": "error", "data": safe.to_public()}
                            return
                        if kind == "complete":
                            completed_state = value if isinstance(value, Mapping) else {}
                            break
                finally:
                    # Signal the worker to stop if the client disconnected early.
                    # The worker is a daemon: a blocking provider call is not joined.
                    cancel.set()

                state = completed_state or {}
                response = state.get("response") if isinstance(state, Mapping) else None
                if not isinstance(response, Mapping) or not response.get("message"):
                    safe = AIError("The AI assistant returned an empty response.")
                    self._log_stream_failure(corr_id, cid, started, safe.code, "empty_response")
                    yield {"event": "error", "data": safe.to_public()}
                    return

                response_dict = dict(response)
                response_dict["conversation_id"] = cid
                for index, card in enumerate(response_dict.get("recommendations") or []):
                    if isinstance(card, Mapping):
                        yield {"event": "restaurant", "data": {"index": index, "recommendation": dict(card)}}
                for index, chunk in enumerate(iter_text_chunks(str(response_dict.get("message") or ""))):
                    yield {"event": "token", "data": {"token": chunk, "index": index}}

                # Persist only after the content events were emitted and before
                # ``done``: if the client disconnected while reading them (or a
                # stop was pressed) the generator is closed right here and the
                # unfinished turn is never written as completed history.
                ids = self._persist_response(
                    response_dict=response_dict,
                    state=state,
                    message=message,
                    user_id=user_id,
                    cid=cid,
                    corr_id=corr_id,
                )
                if ids:
                    response_dict["user_message_id"] = ids["user_message_id"]
                    response_dict["assistant_message_id"] = ids["assistant_message_id"]
                persisted = ids is not None
                total_ms = round((time.perf_counter() - started) * 1000, 2)
                self._log_turn_completed(
                    stream=True,
                    response_dict=response_dict,
                    state=state,
                    user_id=user_id,
                    corr_id=corr_id,
                    cid=cid,
                    total_ms=total_ms,
                )
                yield {"event": "done", "data": response_dict}
            finally:
                if cancel is not None:
                    cancel.set()
                if not persisted:
                    self._handle_unpersisted_turn(cid, is_new_thread, pre_turn_checkpoint_id)

    def _handle_unpersisted_turn(
        self,
        cid: str,
        is_new_thread: bool,
        pre_turn_checkpoint_id: str | None,
    ) -> None:
        """Keep LangGraph state aligned with public history after an aborted turn.

        * A brand-new thread that never produced a persisted turn is removed
          entirely (same behaviour as a failed first message).
        * An existing conversation keeps its public history untouched, so the
          next turn rewinds to the checkpoint that matched it before the aborted
          turn (``pre_turn_checkpoint_id``).
        * Graphs without checkpoint support are simply left alone; the public
          conversation history stays authoritative.
        """
        if is_new_thread:
            self._discard_unpersisted_thread(cid)
        elif pre_turn_checkpoint_id:
            self._set_pending_fork(cid, pre_turn_checkpoint_id)

    async def _astream_turn(
        self,
        *,
        message: str,
        user_id: str,
        cid: str,
        client_context: Mapping[str, Any] | None,
        corr_id: str,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        is_new_thread: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        started = time.perf_counter()
        lock = self._lock_for(cid)
        await asyncio.to_thread(lock.acquire)
        persisted = False
        pre_turn_checkpoint_id: str | None = None
        producer: asyncio.Task[Any] | None = None
        try:
            yield {
                "event": "status",
                "data": {"stage": "accepted", "status": "started", "label": status_label("accepted")},
            }
            payload = self._turn_payload(
                message=message,
                user_id=user_id,
                cid=cid,
                client_context=client_context,
                attachments=attachments,
                corr_id=corr_id,
            )
            seed = self._pop_pending_seed(cid)
            if seed:
                payload["messages"] = seed
            fork_checkpoint_id = self._pop_pending_fork(cid)
            if not is_new_thread:
                pre_turn_checkpoint_id = fork_checkpoint_id or await asyncio.to_thread(
                    self._latest_checkpoint_id, cid
                )
            config = self._turn_config(cid, fork_checkpoint_id)
            graph_astream = getattr(self.graph, "astream", None)
            graph_ainvoke = getattr(self.graph, "ainvoke", None)
            events_q: "asyncio.Queue[tuple[str, Any]]" = asyncio.Queue()

            async def _consume_astream() -> None:
                accumulated: dict[str, Any] = {}
                try:
                    async for chunk in graph_astream(payload, config=config, stream_mode="updates"):
                        if not isinstance(chunk, Mapping):
                            continue
                        for node, update in chunk.items():
                            if isinstance(update, Mapping):
                                accumulated.update(update)
                            events_q.put_nowait(("update", str(node)))
                    events_q.put_nowait(("complete", accumulated))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    events_q.put_nowait(("error", exc))

            async def _consume_ainvoke() -> None:
                try:
                    state = await graph_ainvoke(payload, config=config)
                    events_q.put_nowait(("update", "finalize"))
                    events_q.put_nowait(("complete", dict(state) if isinstance(state, Mapping) else {}))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    events_q.put_nowait(("error", exc))

            async def _consume_sync_invoke() -> None:
                try:
                    state = await asyncio.to_thread(self.graph.invoke, payload, config=config)
                    events_q.put_nowait(("update", "finalize"))
                    events_q.put_nowait(("complete", dict(state) if isinstance(state, Mapping) else {}))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    events_q.put_nowait(("error", exc))

            if callable(graph_astream):
                producer = asyncio.create_task(_consume_astream())
            elif callable(graph_ainvoke):
                producer = asyncio.create_task(_consume_ainvoke())
            else:
                producer = asyncio.create_task(_consume_sync_invoke())

            completed_state: Mapping[str, Any] | None = None
            try:
                while True:
                    try:
                        kind, value = await asyncio.wait_for(events_q.get(), timeout=STREAM_HEARTBEAT_SECONDS)
                    except asyncio.TimeoutError:
                        yield {"event": "heartbeat", "data": {}}
                        continue
                    if kind == "update":
                        node = str(value)
                        if node in STATUS_LABELS:
                            yield {
                                "event": "status",
                                "data": {"stage": node, "status": "completed", "label": status_label(node)},
                            }
                        continue
                    if kind == "error":
                        exc = value
                        if isinstance(exc, AIError):
                            self._log_stream_failure(corr_id, cid, started, exc.code, getattr(exc, "reason", None))
                            yield {"event": "error", "data": exc.to_public()}
                        else:
                            self._log_stream_failure(corr_id, cid, started, "unexpected_error", type(exc).__name__)
                            safe = AIError("The AI assistant could not complete this request.")
                            yield {"event": "error", "data": safe.to_public()}
                        return
                    if kind == "complete":
                        completed_state = value if isinstance(value, Mapping) else {}
                        break
            finally:
                # Client disconnected early: cancel the graph task, which also
                # cancels any in-flight async Gemini request.
                if not producer.done():
                    producer.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await producer

            state = completed_state or {}
            response = state.get("response") if isinstance(state, Mapping) else None
            if not isinstance(response, Mapping) or not response.get("message"):
                safe = AIError("The AI assistant returned an empty response.")
                self._log_stream_failure(corr_id, cid, started, safe.code, "empty_response")
                yield {"event": "error", "data": safe.to_public()}
                return

            response_dict = dict(response)
            response_dict["conversation_id"] = cid
            for index, card in enumerate(response_dict.get("recommendations") or []):
                if isinstance(card, Mapping):
                    yield {"event": "restaurant", "data": {"index": index, "recommendation": dict(card)}}
            for index, chunk in enumerate(iter_text_chunks(str(response_dict.get("message") or ""))):
                yield {"event": "token", "data": {"token": chunk, "index": index}}

            # Persist only after the content events were emitted and before
            # ``done``. A disconnect during the yields above skips this block
            # entirely, so an aborted reply is never saved as completed history.
            persist_task = asyncio.ensure_future(
                asyncio.to_thread(
                    self._persist_response,
                    response_dict=response_dict,
                    state=state,
                    message=message,
                    user_id=user_id,
                    cid=cid,
                    corr_id=corr_id,
                )
            )
            try:
                ids = await asyncio.shield(persist_task)
            except asyncio.CancelledError:
                # The client went away while the atomic history write was in
                # flight. Let it finish so graph checkpoints and public history
                # agree, then propagate the cancellation.
                ids = None
                try:
                    ids = await persist_task
                except BaseException:
                    ids = None
                if ids:
                    response_dict["user_message_id"] = ids["user_message_id"]
                    response_dict["assistant_message_id"] = ids["assistant_message_id"]
                    persisted = True
                raise
            if ids:
                response_dict["user_message_id"] = ids["user_message_id"]
                response_dict["assistant_message_id"] = ids["assistant_message_id"]
            persisted = ids is not None
            total_ms = round((time.perf_counter() - started) * 1000, 2)
            self._log_turn_completed(
                stream=True,
                response_dict=response_dict,
                state=state,
                user_id=user_id,
                corr_id=corr_id,
                cid=cid,
                total_ms=total_ms,
            )
            yield {"event": "done", "data": response_dict}
        finally:
            try:
                if producer is not None and not producer.done():
                    producer.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await producer
            finally:
                if not persisted:
                    self._handle_unpersisted_turn(cid, is_new_thread, pre_turn_checkpoint_id)
                lock.release()

    @staticmethod
    def _log_stream_failure(corr_id: str, cid: str, started: float, code: str, reason: Any) -> None:
        logger.warning(
            json.dumps(
                {
                    "event": "ai_chat_stream_error",
                    "correlation_id": corr_id,
                    "conversation_id": cid,
                    "error_code": code,
                    "reason": reason,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                },
                default=str,
            )
        )

    @staticmethod
    def _iso_from_epoch(value: Any) -> str | None:
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                return None
        return None

    # ------------------------------------------------------------------ #
    # Conversations
    # ------------------------------------------------------------------ #
    def get_conversation(self, conversation_id: str, user_id: str) -> dict[str, Any]:
        try:
            return self.conversation_store.get_conversation(conversation_id, user_id)
        except AIError:
            raise
        except Exception as exc:
            logger.error("get_conversation_failed error_type=%s", type(exc).__name__)
            raise RepositoryUnavailableError("conversation lookup failed") from exc

    def list_conversations(
        self,
        user_id: str,
        *,
        limit: int = 20,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """List the authenticated user's live conversations (newest first)."""
        try:
            return self.conversation_store.list_conversations(user_id, limit=limit, query=query)
        except AIError:
            raise
        except Exception as exc:
            logger.error("list_conversations_failed error_type=%s", type(exc).__name__)
            raise RepositoryUnavailableError("conversation listing failed") from exc

    def rename_conversation(self, conversation_id: str, user_id: str, title: str) -> dict[str, Any]:
        try:
            return self.conversation_store.rename_conversation(conversation_id, user_id, title)
        except AIError:
            raise
        except Exception as exc:
            logger.error("rename_conversation_failed error_type=%s", type(exc).__name__)
            raise RepositoryUnavailableError("conversation rename failed") from exc

    def set_message_feedback(
        self,
        *,
        conversation_id: str,
        user_id: str,
        message_id: str,
        rating: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        try:
            return self.conversation_store.set_feedback(
                conversation_id=conversation_id,
                user_id=user_id,
                message_id=message_id,
                rating=rating,
                reason=reason,
            )
        except AIError:
            raise
        except Exception as exc:
            logger.error("set_message_feedback_failed error_type=%s", type(exc).__name__)
            raise RepositoryUnavailableError("feedback save failed") from exc

    def edit_message(
        self,
        *,
        conversation_id: str,
        user_id: str,
        message_id: str,
        message: str,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Edit a persisted user message and regenerate the turn from there.

        The conversation's later messages are truncated, the LangGraph thread is
        rewound to the checkpoint matching the history before the edited
        message, and the user message keeps its id/timestamp while a fresh
        assistant message is stored. Runs under the per-conversation lock so
        concurrent edits/chats cannot interleave or duplicate the turn.
        """
        return self._execute_rewind_turn(
            conversation_id=conversation_id,
            user_id=user_id,
            message_id=message_id,
            mode="edit",
            message=message,
            correlation_id=correlation_id,
        )

    def regenerate_message(
        self,
        *,
        conversation_id: str,
        user_id: str,
        message_id: str,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Regenerate an assistant message without duplicating the user turn."""
        return self._execute_rewind_turn(
            conversation_id=conversation_id,
            user_id=user_id,
            message_id=message_id,
            mode="regenerate",
            message=None,
            correlation_id=correlation_id,
        )

    def _execute_rewind_turn(
        self,
        *,
        conversation_id: str,
        user_id: str,
        message_id: str,
        mode: str,
        message: str | None,
        correlation_id: str | None,
    ) -> dict[str, Any]:
        corr_id = correlation_id or uuid.uuid4().hex
        started = time.perf_counter()
        lock = self._lock_for(conversation_id)
        with lock:
            try:
                if mode == "edit":
                    if message is None:
                        raise AIError("message is required", code="invalid_request", http_status=400)
                    plan = self.conversation_store.plan_edit(conversation_id, user_id, message_id, message)
                else:
                    plan = self.conversation_store.plan_regenerate(conversation_id, user_id, message_id)
            except AIError:
                raise
            except Exception as exc:
                logger.error("rewind_plan_failed error_type=%s", type(exc).__name__)
                raise RepositoryUnavailableError("conversation lookup failed") from exc

            cid = conversation_id
            payload = self._turn_payload(
                message=plan["message"],
                user_id=user_id,
                cid=cid,
                client_context=None,
                corr_id=corr_id,
            )
            prefix = plan["prefix"]
            # Checkpoint to fall back to if the rewound run or the public
            # history update fails: the last completed state matching the
            # current public history (before this action).
            all_messages = plan.get("all_messages") or []
            restore_checkpoint_id = self._find_fork_checkpoint(cid, all_messages) if all_messages else None
            fork_checkpoint_id = self._find_fork_checkpoint(cid, prefix)
            try:
                if fork_checkpoint_id:
                    try:
                        state = self.graph.invoke(payload, config=self._turn_config(cid, fork_checkpoint_id))
                    except AIError:
                        # The rewound run may have written partial checkpoints
                        # before failing; point the next turn back at the
                        # last completed state matching the untouched history.
                        self._recover_rewind_failure(
                            cid, fork_checkpoint_id, restore_checkpoint_id, all_messages
                        )
                        raise
                    except Exception:
                        self._recover_rewind_failure(
                            cid, fork_checkpoint_id, restore_checkpoint_id, all_messages
                        )
                        raise
                else:
                    try:
                        state = self._invoke_rewound_with_seed(payload, cid, prefix)
                    except BaseException:
                        self._recover_rewind_failure(
                            cid, fork_checkpoint_id, restore_checkpoint_id, all_messages
                        )
                        raise
            except AIError as exc:
                self._log_chat_error(corr_id, cid, started, exc)
                raise
            except Exception as exc:
                self._log_chat_unexpected_error(corr_id, cid, started, exc)
                raise AIError("The AI assistant could not complete this request.") from exc

            state_map: Mapping[str, Any] = state if isinstance(state, Mapping) else {}
            response = state_map.get("response")
            if not isinstance(response, Mapping) or not response.get("message"):
                self._recover_rewind_failure(
                    cid, fork_checkpoint_id, restore_checkpoint_id, all_messages
                )
                raise AIError("The AI assistant returned an empty response.")

            response_dict = dict(response)
            response_dict["conversation_id"] = cid
            assistant_message_id = uuid.uuid4().hex
            try:
                if mode == "edit":
                    ids = self.conversation_store.edit_turn(
                        conversation_id=cid,
                        user_id=user_id,
                        message_id=plan["message_id"],
                        message=plan["stored_message"],
                        response=response_dict,
                        assistant_message_id=assistant_message_id,
                    )
                else:
                    ids = self.conversation_store.regenerate_turn(
                        conversation_id=cid,
                        user_id=user_id,
                        message_id=plan["message_id"],
                        response=response_dict,
                        assistant_message_id=assistant_message_id,
                    )
            except AIError:
                self._recover_rewind_failure(
                    cid, fork_checkpoint_id, restore_checkpoint_id, all_messages
                )
                raise
            except Exception as exc:
                self._recover_rewind_failure(
                    cid, fork_checkpoint_id, restore_checkpoint_id, all_messages
                )
                logger.error("conversation_update_failed error_type=%s", type(exc).__name__)
                raise RepositoryUnavailableError("conversation update failed") from exc

            # The thread now matches the rewritten public history; any stale
            # pending fork/seed from an older aborted action is obsolete.
            self._clear_pending_fork(cid)
            self._clear_pending_seed(cid)
            response_dict["user_message_id"] = ids["user_message_id"]
            response_dict["assistant_message_id"] = ids["assistant_message_id"]
            total_ms = round((time.perf_counter() - started) * 1000, 2)
            self._log_turn_completed(
                stream=False,
                response_dict=response_dict,
                state=state_map,
                user_id=user_id,
                corr_id=corr_id,
                cid=cid,
                total_ms=total_ms,
            )
            return response_dict

    def _recover_rewind_failure(
        self,
        cid: str,
        fork_checkpoint_id: str | None,
        restore_checkpoint_id: str | None,
        fallback_history: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        """Keep graph state consistent when an edit/regenerate fails midway."""
        if fork_checkpoint_id:
            if restore_checkpoint_id:
                self._set_pending_fork(cid, restore_checkpoint_id)
        else:
            # The fallback branch rebuilt the thread from scratch; drop it so
            # an unpublished turn never lingers in graph memory. The next
            # normal turn re-seeds the compact public history so context is
            # not lost after the thread was deleted.
            self._delete_thread(cid)
            self._clear_pending_fork(cid)
            self._set_pending_seed(cid, fallback_history)

    def delete_conversation(self, conversation_id: str, user_id: str) -> dict[str, Any]:
        # Serialize with in-flight turns for this conversation so a streaming
        # turn cannot re-create checkpoints after deletion.
        lock = self._lock_for(conversation_id)
        with lock:
            try:
                result = self.conversation_store.delete_conversation(conversation_id, user_id)
            except AIError:
                raise
            except Exception as exc:
                logger.error("delete_conversation_failed error_type=%s", type(exc).__name__)
                raise RepositoryUnavailableError("conversation delete failed") from exc
            self._clear_pending_fork(conversation_id)
            self._clear_pending_seed(conversation_id)
            return result

    # ------------------------------------------------------------------ #
    # Health
    # ------------------------------------------------------------------ #
    def health(self, *, probe: str | None = None) -> dict[str, Any]:
        checks: dict[str, Any] = {"mongo": False}
        mongo_error = None
        if self._client is not None:
            try:
                self._client.admin.command("ping")
                checks["mongo"] = True
            except Exception as exc:
                mongo_error = type(exc).__name__
        else:
            checks["mongo"] = True  # injected fakes / no Mongo dependency

        gemini_status = self.llm.status() if hasattr(self.llm, "status") else {
            "configured": bool(self.settings.gemini_api_key),
            "model": self.settings.gemini_model,
        }
        checks["gemini"] = gemini_status
        checks["rag_enabled"] = bool(self.settings.rag_enabled)
        try:
            checks["ml"] = self.ml_adapter.status() if hasattr(self.ml_adapter, "status") else {"loaded": False}
        except Exception:
            checks["ml"] = {"loaded": False, "status_error": True}
        checks["availability_bridge_configured"] = bool(self.settings.node_backend_url and self.settings.internal_secret)

        if probe in {"gemini", "all"} and hasattr(self.llm, "ping"):
            checks["gemini_probe"] = self.llm.ping()
        if probe in {"gemini", "all"} and hasattr(self.llm, "diagnostics"):
            try:
                checks["gemini_diagnostics"] = self.llm.diagnostics()
            except Exception as exc:
                logger.warning("gemini_diagnostics_failed error_type=%s", type(exc).__name__)
                checks["gemini_diagnostics"] = {"error_type": type(exc).__name__}

        healthy = bool(checks.get("mongo")) and bool(gemini_status.get("configured")) and bool(self.settings.internal_secret)
        if probe in {"gemini", "all"} and checks.get("gemini_probe") and not checks["gemini_probe"].get("ok"):
            healthy = False
        return {
            "status": "ok" if healthy else "degraded",
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "config": self.settings.safe_summary(),
            "checks": checks,
            **({"mongo_error_type": mongo_error} if mongo_error else {}),
        }


def _user_ref(user_id: str) -> str:
    text = str(user_id or "")
    if len(text) <= 6:
        return "u_" + text
    return f"u_{text[:3]}…{text[-3:]}"


# --------------------------------------------------------------------------- #
# Shared singleton
# --------------------------------------------------------------------------- #
_shared_lock = threading.Lock()
_shared_runtime: AIRuntime | None = None
_shared_override: AIRuntime | None = None


def get_shared_runtime() -> AIRuntime:
    global _shared_runtime
    if _shared_override is not None:
        return _shared_override
    if _shared_runtime is not None:
        return _shared_runtime
    with _shared_lock:
        if _shared_override is not None:
            return _shared_override
        if _shared_runtime is not None:
            return _shared_runtime
        from app.core.config import load_ai_settings
        from app.core.exceptions import AIConfigurationError as ConfigError

        try:
            settings = load_ai_settings()
        except ConfigError as exc:
            raise RuntimeConfigurationError(str(exc), user_message="The AI assistant is not configured yet. Please try again later.") from exc
        except Exception as exc:
            raise RuntimeConfigurationError("AI settings could not be loaded") from exc
        configure_ai_logging(settings.log_level)
        try:
            _shared_runtime = AIRuntime.from_settings(settings)
        except Exception as exc:
            logger.error("ai_runtime_init_failed error_type=%s", type(exc).__name__)
            raise RuntimeConfigurationError(
                "The AI assistant runtime could not start",
                user_message="The AI assistant is temporarily unavailable. Please try again in a moment.",
            ) from exc
        return _shared_runtime


def peek_shared_runtime() -> AIRuntime | None:
    """Return an already-created/injected runtime without triggering lazy init.

    Used by authentication so a rejected request never builds the runtime
    (MongoDB client, embedding model, checkpointer).
    """
    if _shared_override is not None:
        return _shared_override
    return _shared_runtime


def set_shared_runtime(runtime: AIRuntime | None) -> None:
    """Test helper: inject or clear the process-wide runtime (None restores lazy init)."""
    global _shared_runtime, _shared_override
    with _shared_lock:
        _shared_override = runtime
        if runtime is None:
            old = _shared_runtime
            _shared_runtime = None
        else:
            old = _shared_runtime
    if old is not None and old is not runtime:
        old.close()


def reset_shared_runtime() -> None:
    global _shared_runtime, _shared_override
    with _shared_lock:
        runtime = _shared_runtime
        _shared_runtime = None
        _shared_override = None
    if runtime is not None:
        runtime.close()


__all__ = [
    "AIRuntime",
    "SERVICE_NAME",
    "SERVICE_VERSION",
    "get_shared_runtime",
    "peek_shared_runtime",
    "set_shared_runtime",
    "reset_shared_runtime",
    "configure_ai_logging",
]
