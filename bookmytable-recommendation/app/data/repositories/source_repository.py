"""Read-only access to the application (source) database.

Only the four vectorizable collections are exposed here:
  restaurantbranches, menucategories, menuitems, reviews
No writes are ever made to the application database.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from bson import ObjectId
from bson.errors import InvalidId

from app.retrieval.constants import (
    SOURCE_COLLECTION_MENU_CATEGORIES,
    SOURCE_COLLECTION_MENU_ITEMS,
    SOURCE_COLLECTION_RESTAURANTS,
    SOURCE_COLLECTION_REVIEWS,
)

logger = logging.getLogger(__name__)


def coerce_id(value: Any) -> Any:
    """Convert 24-hex strings to ObjectId; leave other values (and ObjectIds) as-is."""
    if isinstance(value, ObjectId):
        return value
    if isinstance(value, str):
        try:
            if ObjectId.is_valid(value) and len(value) == 24:
                return ObjectId(value)
        except (InvalidId, TypeError):
            return value
    return value


class SourceRepository:
    """Thin, mockable wrapper around the application collections."""

    def __init__(self, app_db) -> None:
        self._db = app_db
        self._accessed: set[str] = set()

    @property
    def database(self):
        """Underlying app DB handle (used read-only, e.g. to open a change stream)."""
        return self._db

    # ------------------------------------------------------------------ #
    # Collection handles (lazy)
    # ------------------------------------------------------------------ #
    def _collection(self, name: str):
        self._accessed.add(name)
        return self._db[name]

    @property
    def restaurants(self):
        return self._collection(SOURCE_COLLECTION_RESTAURANTS)

    @property
    def menu_categories(self):
        return self._collection(SOURCE_COLLECTION_MENU_CATEGORIES)

    @property
    def menu_items(self):
        return self._collection(SOURCE_COLLECTION_MENU_ITEMS)

    @property
    def reviews(self):
        return self._collection(SOURCE_COLLECTION_REVIEWS)

    @property
    def accessed_collections(self) -> set[str]:
        return set(self._accessed)

    # ------------------------------------------------------------------ #
    # Restaurants / branches
    # ------------------------------------------------------------------ #
    def get_branch(self, branch_id: Any) -> dict[str, Any] | None:
        if branch_id is None:
            return None
        return self.restaurants.find_one({"_id": coerce_id(branch_id)})

    def list_branches(self) -> list[dict[str, Any]]:
        return list(self.restaurants.find({}))

    # ------------------------------------------------------------------ #
    # Menu categories
    # ------------------------------------------------------------------ #
    def get_category(self, category_id: Any) -> dict[str, Any] | None:
        if category_id is None:
            return None
        return self.menu_categories.find_one({"_id": coerce_id(category_id)})

    def list_categories(self) -> list[dict[str, Any]]:
        return list(self.menu_categories.find({}))

    def list_branch_categories(self, branch_id: Any) -> list[dict[str, Any]]:
        return list(self.menu_categories.find({"branch": coerce_id(branch_id)}))

    # ------------------------------------------------------------------ #
    # Menu items
    # ------------------------------------------------------------------ #
    def get_menu_item(self, item_id: Any) -> dict[str, Any] | None:
        if item_id is None:
            return None
        return self.menu_items.find_one({"_id": coerce_id(item_id)})

    def list_menu_items(self) -> list[dict[str, Any]]:
        return list(self.menu_items.find({}))

    def list_branch_items(self, branch_id: Any) -> list[dict[str, Any]]:
        return list(self.menu_items.find({"branch": coerce_id(branch_id)}))

    def list_category_items(self, category_id: Any) -> list[dict[str, Any]]:
        return list(self.menu_items.find({"category": coerce_id(category_id)}))

    # ------------------------------------------------------------------ #
    # Reviews
    # ------------------------------------------------------------------ #
    def get_review(self, review_id: Any) -> dict[str, Any] | None:
        if review_id is None:
            return None
        return self.reviews.find_one({"_id": coerce_id(review_id)})

    def list_reviews(self) -> list[dict[str, Any]]:
        return list(self.reviews.find({}))

    def list_branch_reviews(self, branch_id: Any, published_only: bool = True) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"restaurant": coerce_id(branch_id)}
        if published_only:
            query["status"] = "published"
        return list(self.reviews.find(query))


def chunk_ids_for_source(chunks: Iterable[dict[str, Any]]) -> set[str]:
    return {chunk["_id"] for chunk in chunks if chunk.get("_id")}
