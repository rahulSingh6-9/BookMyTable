"""FastAPI entry point for the BookMyTable vector search and AI assistant.

Routes are assembled in :mod:`app.api.router` from ``app.api.v1`` modules:
  - GET  /health            liveness + pinned configuration (no DB access)
  - POST /search/semantic   E5 query embedding + Atlas `$vectorSearch`
  - GET  /vector/status     vector counts, run summaries, worker heartbeat, index state
  - POST /ai/chat                               (server-to-server, internal secret)
  - POST /ai/chat/stream                        (SSE; same auth + per-user rate limit)
  - GET  /ai/conversations/{conversation_id}    (server-to-server, owner validated)
  - DELETE /ai/conversations/{conversation_id}  (server-to-server, owner validated)
  - GET  /ai/health                             (server-to-server)

Dependencies are created lazily so importing this module (or running unit
tests with dependency overrides) never connects to MongoDB or loads the model.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.ai_chat import ai_error_response
from app.conversational_ai.runtime import reset_shared_runtime
from app.core.exceptions import AIError
from app.api.router import api_router
# Re-exported for existing imports/tests (``from app.main import get_search_service``).
from app.api.v1.health import SERVICE_NAME
from app.api.v1.recommendations import (
    get_search_service,
    get_status_service,
    reset_app_state,
)
from app.core.config import load_settings

logger = logging.getLogger(__name__)


def _cors_origins() -> list[str]:
    try:
        return list(load_settings().api_cors_origins)
    except Exception:
        return ["http://localhost:5173", "http://localhost:8080"]


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            reset_shared_runtime()
            reset_app_state()

    app = FastAPI(
        title="BookMyTable Vector Search & AI Assistant API",
        description=(
            "Semantic search over BookMyTable restaurant, menu and review chunks "
            "stored in MongoDB Atlas (BMT_Vector.knowledge_chunks) and the AI "
            "restaurant discovery assistant."
        ),
        version="1.2.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "Authorization"],
    )

    @app.exception_handler(AIError)
    async def _ai_error_handler(_request: Request, exc: AIError) -> Any:
        # Safe public envelope; details are logged by the runtime, never leaked.
        logger.warning("AI request failed code=%s status=%s", exc.code, exc.http_status)
        return ai_error_response(exc)

    app.include_router(api_router)
    return app


app = create_app()

__all__ = [
    "app",
    "create_app",
    "get_search_service",
    "get_status_service",
    "reset_app_state",
    "SERVICE_NAME",
]
