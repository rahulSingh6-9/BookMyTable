"""Backward-compatible shim.

The canonical implementation lives in :mod:`app.core.database`. Existing imports
(``from app.db import create_mongo_client`` etc.) keep working unchanged.
"""
from __future__ import annotations

from app.core.database import (
    create_mongo_client,
    get_app_db,
    get_vector_db,
    ping_client,
)

__all__ = ["create_mongo_client", "get_app_db", "get_vector_db", "ping_client"]
