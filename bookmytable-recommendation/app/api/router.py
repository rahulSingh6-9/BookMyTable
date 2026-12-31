"""Aggregated API router mounted by :func:`app.main.create_app`."""
from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.ai_chat import router as ai_chat_router
from app.api.v1.health import router as health_router
from app.api.v1.recommendations import router as recommendations_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(recommendations_router)
api_router.include_router(ai_chat_router)

__all__ = ["api_router"]
