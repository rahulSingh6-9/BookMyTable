"""Canonical FastAPI routes for the BookMyTable AI Restaurant Discovery service.

Endpoints (mounted by ``app.main``):
  POST   /ai/chat
  POST   /ai/chat/stream                       (SSE: status/restaurant/token/done/error)
  GET    /ai/conversations                     (list + optional search ``q``)
  GET    /ai/conversations/{conversation_id}
  PATCH  /ai/conversations/{conversation_id}   (rename)
  DELETE /ai/conversations/{conversation_id}
  POST   /ai/conversations/{conversation_id}/messages/{message_id}/edit
  POST   /ai/conversations/{conversation_id}/messages/{message_id}/regenerate
  PUT    /ai/conversations/{conversation_id}/messages/{message_id}/feedback
  GET    /ai/health

Protection: every route is server-to-server only and requires
``X-Internal-Secret`` (shared with the Node backend). User identity for chat
and conversation routes comes exclusively from the ``X-User-Id`` header set by
the Node backend after verifying the user's JWT. A user id in the request body
is rejected by the strict request schema (``extra="forbid"``).
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, AsyncIterator, Iterable, Iterator

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.exceptions import (
    AIConfigurationError,
    AIError,
    InvalidRequestError,
    UnauthorizedServiceError,
)
from app.conversational_ai.runtime import AIRuntime
from app.dependencies import get_ai_runtime, require_internal_secret
from app.conversational_ai.schemas import (
    MESSAGE_ID_PATTERN,
    ChatRequest,
    ChatResponse,
    ConversationDetail,
    ConversationList,
    ConversationSummary,
    DeleteConversationResult,
    EditMessageRequest,
    MessageFeedbackRequest,
    MessageFeedbackResult,
    RegenerateMessageRequest,
    RenameConversationRequest,
)
from app.conversational_ai.streaming import encode_sse_events, encode_sse_events_async, sse_event
from app.core.security import (
    USER_ID_RE as _USER_ID_RE,
    extract_correlation_id,
    extract_user_id,
    verify_internal_secret,
)
from app.core.text import SAFE_ID_RE

logger = logging.getLogger(__name__)

_CONVERSATION_ID_RE = r"^[A-Za-z0-9_-]{8,64}$"


# Kept as module-level helpers for existing callers/tests; canonical logic is
# in app.core.security.
def _require_user_id(request: Request) -> str:
    return extract_user_id(request.headers)


def _correlation_id(request: Request) -> str:
    return extract_correlation_id(request.headers)


def _enforce_rate_limit(runtime: Any, user_id: str) -> None:
    """Service-side per-user rate limit (independent of Node/Redis availability)."""
    limiter = getattr(runtime, "rate_limiter", None)
    if limiter is None:
        return
    limiter.enforce(f"ai:user:{user_id}")


def _tool_trace_counts(trace: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    if isinstance(trace, list):
        for item in trace:
            if isinstance(item, dict) and item.get("tool"):
                name = str(item["tool"])
                counts[name] = counts.get(name, 0) + 1
    return counts


async def _aiter_sync(iterable: Iterable[Any]) -> AsyncIterator[Any]:
    """Bridge a sync iterator to async without blocking the event loop."""
    iterator: Iterator[Any] = iter(iterable)
    sentinel = object()
    while True:
        item = await asyncio.to_thread(next, iterator, sentinel)
        if item is sentinel:
            break
        yield item


router = APIRouter(prefix="/ai", tags=["ai"])


@router.post("/chat", response_model=ChatResponse)
async def ai_chat(
    payload: ChatRequest,
    request: Request,
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> ChatResponse:
    user_id = _require_user_id(request)
    correlation_id = _correlation_id(request)
    _enforce_rate_limit(runtime, user_id)

    # Identity from the body is impossible (extra="forbid"); explicitly guard that
    # the identity used is only the server-verified header.
    kwargs = {
        "message": payload.message,
        "user_id": user_id,
        "conversation_id": payload.conversation_id,
        "client_context": payload.client_context.model_dump() if payload.client_context else None,
        "attachments": [a.model_dump(exclude_none=True) for a in (payload.attachments or [])],
        "correlation_id": correlation_id,
    }
    achat = getattr(runtime, "achat", None)
    if callable(achat):
        response = await achat(**kwargs)
    else:  # test doubles that only implement the sync surface
        response = await asyncio.to_thread(runtime.chat, **kwargs)
    return ChatResponse.model_validate(response)


@router.post("/chat/stream")
async def ai_chat_stream(
    payload: ChatRequest,
    request: Request,
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> StreamingResponse:
    """Stream one assistant turn as Server-Sent Events.

    Ownership, auth, validation and rate-limit failures are raised before the
    response starts and keep the normal JSON error envelope. Errors inside the
    workflow are delivered as a final ``error`` event on the open stream.
    """
    user_id = _require_user_id(request)
    correlation_id = _correlation_id(request)
    _enforce_rate_limit(runtime, user_id)
    kwargs = {
        "message": payload.message,
        "user_id": user_id,
        "conversation_id": payload.conversation_id,
        "client_context": payload.client_context.model_dump() if payload.client_context else None,
        "attachments": [a.model_dump(exclude_none=True) for a in (payload.attachments or [])],
        "correlation_id": correlation_id,
    }
    astream_chat = getattr(runtime, "astream_chat", None)
    if callable(astream_chat):
        events = await astream_chat(**kwargs)
        frames = encode_sse_events_async(events)
    else:  # test doubles that only implement the sync stream surface
        events = await asyncio.to_thread(runtime.stream_chat, **kwargs)
        frames = _aiter_sync(encode_sse_events(events))

    async def _safe_sse():
        try:
            async for frame in frames:
                yield frame
        except AIError as exc:
            logger.warning("ai_stream_failed code=%s", exc.code)
            yield sse_event("error", exc.to_public())
        except Exception as exc:
            logger.error("ai_stream_failed error_type=%s", type(exc).__name__)
            yield sse_event("error", AIError("The AI assistant could not complete this request.").to_public())

    return StreamingResponse(
        _safe_sse(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/conversations", response_model=ConversationList)
def ai_list_conversations(
    request: Request,
    q: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=20, ge=1, le=50),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> ConversationList:
    """List the authenticated user's live conversations, newest first."""
    user_id = _require_user_id(request)
    query = (q or "").strip() or None
    items = runtime.list_conversations(user_id, limit=limit, query=query)
    return ConversationList.model_validate(
        {"conversations": list(items), "total": len(items), "query": query}
    )


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail)
def ai_get_conversation(
    request: Request,
    conversation_id: str = Path(pattern=_CONVERSATION_ID_RE),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> ConversationDetail:
    user_id = _require_user_id(request)
    data = runtime.get_conversation(conversation_id, user_id)
    return ConversationDetail.model_validate(data)


@router.patch("/conversations/{conversation_id}", response_model=ConversationSummary)
def ai_rename_conversation(
    payload: RenameConversationRequest,
    request: Request,
    conversation_id: str = Path(pattern=_CONVERSATION_ID_RE),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> ConversationSummary:
    user_id = _require_user_id(request)
    data = runtime.rename_conversation(conversation_id, user_id, payload.title)
    return ConversationSummary.model_validate(data)


@router.delete("/conversations/{conversation_id}", response_model=DeleteConversationResult)
def ai_delete_conversation(
    request: Request,
    conversation_id: str = Path(pattern=_CONVERSATION_ID_RE),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> DeleteConversationResult:
    user_id = _require_user_id(request)
    data = runtime.delete_conversation(conversation_id, user_id)
    return DeleteConversationResult.model_validate(data)


@router.post(
    "/conversations/{conversation_id}/messages/{message_id}/edit",
    response_model=ChatResponse,
)
def ai_edit_message(
    payload: EditMessageRequest,
    request: Request,
    conversation_id: str = Path(pattern=_CONVERSATION_ID_RE),
    message_id: str = Path(pattern=MESSAGE_ID_PATTERN),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> ChatResponse:
    """Edit a sent user message, truncate later history and regenerate the reply."""
    user_id = _require_user_id(request)
    correlation_id = _correlation_id(request)
    _enforce_rate_limit(runtime, user_id)
    data = runtime.edit_message(
        conversation_id=conversation_id,
        user_id=user_id,
        message_id=message_id,
        message=payload.message,
        correlation_id=correlation_id,
    )
    return ChatResponse.model_validate(data)


@router.post(
    "/conversations/{conversation_id}/messages/{message_id}/regenerate",
    response_model=ChatResponse,
)
def ai_regenerate_message(
    payload: RegenerateMessageRequest,
    request: Request,
    conversation_id: str = Path(pattern=_CONVERSATION_ID_RE),
    message_id: str = Path(pattern=MESSAGE_ID_PATTERN),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> ChatResponse:
    """Regenerate an assistant reply without duplicating the user message."""
    user_id = _require_user_id(request)
    correlation_id = _correlation_id(request)
    _enforce_rate_limit(runtime, user_id)
    data = runtime.regenerate_message(
        conversation_id=conversation_id,
        user_id=user_id,
        message_id=message_id,
        correlation_id=correlation_id,
    )
    return ChatResponse.model_validate(data)


@router.put(
    "/conversations/{conversation_id}/messages/{message_id}/feedback",
    response_model=MessageFeedbackResult,
)
def ai_submit_message_feedback(
    payload: MessageFeedbackRequest,
    request: Request,
    conversation_id: str = Path(pattern=_CONVERSATION_ID_RE),
    message_id: str = Path(pattern=MESSAGE_ID_PATTERN),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> MessageFeedbackResult:
    """Attach or replace thumbs up/down feedback on an assistant message."""
    user_id = _require_user_id(request)
    data = runtime.set_message_feedback(
        conversation_id=conversation_id,
        user_id=user_id,
        message_id=message_id,
        rating=payload.rating,
        reason=payload.reason,
    )
    return MessageFeedbackResult.model_validate(data)


@router.get("/health")
def ai_health(
    probe: str | None = Query(default=None, pattern=r"^(gemini|all)$"),
    _auth: None = Depends(require_internal_secret),
    runtime: AIRuntime = Depends(get_ai_runtime),
) -> dict[str, Any]:
    return runtime.health(probe=probe)


def ai_error_response(exc: AIError) -> JSONResponse:
    headers: dict[str, str] | None = None
    retry_after = getattr(exc, "retry_after_seconds", None)
    if retry_after:
        headers = {"Retry-After": str(int(retry_after))}
    return JSONResponse(status_code=exc.http_status, content=exc.to_public(), headers=headers)


__all__ = [
    "router",
    "get_ai_runtime",
    "require_internal_secret",
    "ai_error_response",
]
