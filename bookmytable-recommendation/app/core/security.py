"""Shared security helpers for the internal FastAPI service.

Kept independent of FastAPI/runtime wiring so the same constant-time secret
comparison, user-id validation and correlation-id sanitising are used by both
the JSON and SSE chat endpoints (and can be unit tested directly).
"""
from __future__ import annotations

import hmac
import re
import uuid
from typing import Any, Mapping

from app.core.exceptions import AIConfigurationError, InvalidRequestError, UnauthorizedServiceError
from app.core.text import mask_correlation_id

USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_SECRET_MISSING_MESSAGE = "AI_INTERNAL_SECRET is not configured"
_SECRET_MISSING_USER_MESSAGE = "The AI assistant is not configured for secure requests yet."


def get_header(headers: Any, name: str) -> str:
    """Case-insensitive header lookup that works for Starlette Headers and plain dicts."""
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name)
        if value is None and isinstance(headers, Mapping):
            wanted = name.lower()
            for key, candidate in headers.items():
                if str(key).lower() == wanted:
                    value = candidate
                    break
    else:
        value = None
    return str(value).strip() if value is not None else ""


def secrets_match(provided: str, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def verify_internal_secret(headers: Any, expected_secret: str | None) -> None:
    """Fail closed when the shared secret is missing or does not match."""
    expected = (expected_secret or "").strip()
    if not expected:
        raise AIConfigurationError(
            _SECRET_MISSING_MESSAGE,
            user_message=_SECRET_MISSING_USER_MESSAGE,
        )
    provided = get_header(headers, "x-internal-secret")
    if not provided or not secrets_match(provided, expected):
        raise UnauthorizedServiceError()


def extract_user_id(headers: Any) -> str:
    """Return the server-verified user identity header (set by the Node backend)."""
    user_id = get_header(headers, "x-user-id")
    if not user_id or not USER_ID_RE.match(user_id):
        raise InvalidRequestError("A valid authenticated user identity header is required.")
    return user_id


def extract_correlation_id(headers: Any) -> str:
    """Sanitised incoming correlation id or a fresh one."""
    return mask_correlation_id(get_header(headers, "x-correlation-id")) or uuid.uuid4().hex


__all__ = [
    "USER_ID_RE",
    "get_header",
    "secrets_match",
    "verify_internal_secret",
    "extract_user_id",
    "extract_correlation_id",
]
