"""Typed, safe error hierarchy for the AI discovery service.

Every error carries a machine readable ``code`` and a user-safe message. Raw
exception text (which may contain connection strings, API key fragments or
internal stack details) is never placed in ``user_message``; it may only be
kept in the exception ``message`` for structured server-side logs.
"""
from __future__ import annotations

from typing import Any


class AIError(Exception):
    code: str = "ai_error"
    http_status: int = 500
    default_user_message: str = "The AI assistant could not complete this request."

    def __init__(
        self,
        message: str | None = None,
        *,
        user_message: str | None = None,
        code: str | None = None,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or self.default_user_message)
        if code:
            self.code = code
        if http_status:
            self.http_status = http_status
        self.user_message = user_message or self.default_user_message
        self.details = details or {}

    def to_public(self) -> dict[str, Any]:
        return {"success": False, "code": self.code, "message": self.user_message}


class AIConfigurationError(AIError):
    code = "ai_not_configured"
    http_status = 503
    default_user_message = "The AI assistant is not configured yet. Please try again later."


class GeminiUnavailableError(AIError):
    """Gemini could not be reached or refused the request.

    ``reason`` is a safe classification such as ``missing_api_key``,
    ``invalid_api_key``, ``quota_exceeded``, ``model_unavailable``,
    ``service_unavailable``, ``network_timeout`` or ``network_error``.
    """

    code = "ai_unavailable"
    http_status = 503
    default_user_message = (
        "The AI assistant is temporarily unavailable. Please try again in a moment "
        "— regular restaurant search and booking still work."
    )

    def __init__(
        self,
        message: str | None = None,
        *,
        reason: str = "service_unavailable",
        user_message: str | None = None,
    ) -> None:
        super().__init__(message, user_message=user_message)
        self.reason = reason
        self.details = {"reason": reason}


class RateLimitExceededError(AIError):
    code = "rate_limited"
    http_status = 429
    default_user_message = "You are sending requests a little too quickly. Please wait a moment and try again."

    def __init__(self, retry_after_seconds: int = 60, **kwargs: Any) -> None:
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__(**kwargs)
        self.details = {"retry_after_seconds": self.retry_after_seconds}


class ConversationNotFoundError(AIError):
    code = "conversation_not_found"
    http_status = 404
    default_user_message = "Conversation not found."


class MessageNotFoundError(AIError):
    code = "message_not_found"
    http_status = 404
    default_user_message = "Message not found."


class UnauthorizedServiceError(AIError):
    code = "unauthorized"
    http_status = 401
    default_user_message = "Unauthorized AI service request."


class InvalidRequestError(AIError):
    code = "invalid_request"
    http_status = 400
    default_user_message = "The request was invalid."


class RetrievalUnavailableError(AIError):
    code = "rag_unavailable"
    http_status = 503
    default_user_message = "Restaurant knowledge search is temporarily unavailable."


class MLUnavailableError(AIError):
    code = "ml_unavailable"
    http_status = 503
    default_user_message = "The recommendation model is temporarily unavailable."


class AvailabilityUnavailableError(AIError):
    code = "availability_unavailable"
    http_status = 503
    default_user_message = (
        "Live table availability could not be checked right now, so availability "
        "cannot be confirmed. Please try again or use the restaurant's booking page."
    )


class RepositoryUnavailableError(AIError):
    code = "catalog_unavailable"
    http_status = 503
    default_user_message = "The restaurant catalog is temporarily unavailable."


# --------------------------------------------------------------------------- #
# Gemini failure classification
# --------------------------------------------------------------------------- #
_RETRYABLE_REASONS = {"network_timeout", "network_error", "service_unavailable", "quota_exceeded"}


def _exception_chain_text(exc: BaseException) -> str:
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < 6:
        seen.add(id(current))
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return " | ".join(parts)


def classify_gemini_exception(exc: BaseException) -> tuple[str, bool]:
    """Return ``(reason, retryable)`` for a Gemini / transport exception.

    Classification uses status codes and documented provider error markers
    only. The exception text is never returned to users.
    """
    text = _exception_chain_text(exc)
    lowered = text.lower()
    status_code: int | None = None
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            status_code = value
            break

    if isinstance(exc, (TimeoutError,)) or "timeout" in type(exc).__name__.lower():
        return "network_timeout", True
    if "deadline_exceeded" in lowered or "deadline expired" in lowered or "timed out" in lowered or "timeout" in lowered:
        return "network_timeout", True
    if (
        "api_key_invalid" in lowered
        or "api key not valid" in lowered
        or "api key expired" in lowered
        or "invalid api key" in lowered
        or "permission denied" in lowered
        or "unauthenticated" in lowered
        or status_code in (401, 403)
    ):
        return "invalid_api_key", False
    if "resource_exhausted" in lowered or "quota" in lowered or "rate limit" in lowered or status_code == 429:
        return "quota_exceeded", True
    if (
        "not_found" in lowered
        or "is no longer available" in lowered
        or "no longer available to new users" in lowered
        or "is not found for api version" in lowered
        or status_code == 404
    ):
        return "model_unavailable", False
    if (
        "unavailable" in lowered
        or "high demand" in lowered
        or "overloaded" in lowered
        or "internal" in lowered
        or "service_unavailable" in lowered
        or status_code in (500, 502, 503)
    ):
        return "service_unavailable", True
    if (
        "connection" in lowered
        or "network" in lowered
        or "name resolution" in lowered
        or "getaddrinfo" in lowered
        or "ssl" in lowered
        or "proxy" in lowered
        or status_code in (408, 504)
    ):
        return "network_error", True
    if "invalid json" in lowered or "parsing" in lowered or "validation" in lowered:
        return "invalid_model_output", True
    return "service_unavailable", True


_REASON_USER_MESSAGES = {
    "missing_api_key": "The AI assistant is not configured yet. Please try again later.",
    "invalid_api_key": "The AI assistant is temporarily unavailable due to a configuration issue.",
    "quota_exceeded": "The AI assistant is receiving a lot of requests right now. Please try again in a moment.",
    "model_unavailable": "The configured AI model is not available right now. Please try again later.",
    "service_unavailable": "The AI assistant is temporarily unavailable. Please try again in a moment.",
    "network_timeout": "The AI assistant took too long to respond. Please try again.",
    "network_error": "The AI assistant could not be reached. Please try again in a moment.",
    "invalid_model_output": "The AI assistant returned an unexpected response. Please try again.",
}


def gemini_error_for_reason(reason: str, *, internal_detail: str | None = None) -> GeminiUnavailableError:
    message = internal_detail or f"Gemini request failed ({reason})"
    return GeminiUnavailableError(
        message,
        reason=reason,
        user_message=_REASON_USER_MESSAGES.get(reason, _REASON_USER_MESSAGES["service_unavailable"]),
    )


def is_retryable_reason(reason: str) -> bool:
    return reason in _RETRYABLE_REASONS
