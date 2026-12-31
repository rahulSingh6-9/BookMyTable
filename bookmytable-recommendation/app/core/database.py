"""Canonical MongoDB client helpers shared by the pipeline, worker and FastAPI app."""
from __future__ import annotations

from pymongo import MongoClient
from pymongo.database import Database

from app.core.config import Settings


def create_mongo_client(settings: Settings) -> MongoClient:
    """Create a MongoClient for the configured (shared) Atlas cluster.

    The client is lazy: no connection is opened until the first operation.
    """
    return MongoClient(
        settings.mongo_uri,
        serverSelectionTimeoutMS=settings.mongo_timeout_ms,
        connectTimeoutMS=settings.mongo_timeout_ms,
        socketTimeoutMS=max(settings.mongo_timeout_ms, 30000),
        appname="bookmytable-vector-pipeline",
    )


def get_app_db(client: MongoClient, settings: Settings) -> Database:
    """Source/application database (default `bookmytable`)."""
    return client[settings.app_db_name]


def get_vector_db(client: MongoClient, settings: Settings) -> Database:
    """Dedicated vector database (`BMT_Vector`)."""
    return client[settings.vector_db_name]


def ping_client(client: MongoClient) -> bool:
    try:
        client.admin.command("ping")
        return True
    except Exception:  # pragma: no cover - depends on live server
        return False


__all__ = ["create_mongo_client", "get_app_db", "get_vector_db", "ping_client"]
