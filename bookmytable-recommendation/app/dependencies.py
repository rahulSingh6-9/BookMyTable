"""Shared FastAPI dependencies for the internal service routes."""
from __future__ import annotations

import os
from typing import Any

from dotenv import load_dotenv
from fastapi import Request

from app.conversational_ai.runtime import AIRuntime, get_shared_runtime, peek_shared_runtime
from app.core.config import PROJECT_ROOT
from app.core.security import verify_internal_secret


def get_ai_runtime() -> AIRuntime:
    """Dependency provider (overridable in tests via app.dependency_overrides)."""
    return get_shared_runtime()


def _secret_from_runtime(runtime: Any) -> str | None:
    """Return the runtime's configured secret, or ``None`` if unavailable."""
    if runtime is None:
        return None
    settings = getattr(runtime, "settings", None)
    if settings is None:
        return None
    return str(getattr(settings, "internal_secret", "") or "").strip()


def _expected_internal_secret(request: Request) -> str:
    """Resolve the configured shared secret without initialising the AI runtime.

    Authentication must run before ``get_ai_runtime`` so an unauthenticated
    request never triggers MongoDB / embedding-model initialisation. Sources,
    in order:

    1. An explicit ``app.dependency_overrides[get_ai_runtime]`` provider (tests
       and custom wiring), so tests can supply the expected secret through a
       stub runtime without touching the environment.
    2. An already-created or injected shared runtime (peek only, no lazy init).
    3. The process environment or project ``.env`` (``AI_INTERNAL_SECRET``).
    """
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override = overrides.get(get_ai_runtime)
    if callable(override):
        secret = _secret_from_runtime(override())
        if secret is not None:
            return secret

    secret = _secret_from_runtime(peek_shared_runtime())
    if secret is not None:
        return secret

    dotenv_path = PROJECT_ROOT / ".env"
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)
    return (os.getenv("AI_INTERNAL_SECRET") or "").strip()


def require_internal_secret(request: Request) -> None:
    """FastAPI dependency: fail closed on missing/wrong X-Internal-Secret.

    Deliberately does not depend on ``Depends(get_ai_runtime)``. Routes declare
    this dependency before the runtime parameter, so rejected requests return
    401/503 without constructing the runtime.
    """
    verify_internal_secret(request.headers, _expected_internal_secret(request))


__all__ = ["get_ai_runtime", "require_internal_secret"]
