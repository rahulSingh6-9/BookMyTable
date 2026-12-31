"""Deterministic chunk builders for BookMyTable source documents.

Only four source types are produced (and therefore ever vectorized):
  - restaurant_description  <- restaurantbranches (one document)
  - menu_category           <- menucategories    (requires parent branch)
  - menu_item               <- menuitems         (requires parent branch)
  - review                  <- reviews           (published, non-empty text only)

Rules:
  - Chunk `_id` is deterministic: "<source_type>:<source_id>:<chunk_index>".
  - `content_hash` is the SHA-256 of the normalized chunk text; it is used to
    skip re-embedding unchanged content.
  - Live prices, booking availability, users, bookings, payments, favorites
    and interaction events are NEVER included in chunk text or metadata.
  - Reviewer identity/PII is never included.
  - Metadata inherited from a missing parent branch is never invented:
    chunks whose parent branch cannot be resolved are skipped.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from app.retrieval.constants import (
    CHUNK_OVERLAP_CHARS,
    EMBEDDING_MODEL_NAME,
    MAX_CHUNK_CHARS,
    MAX_REVIEW_CHARS,
    SOURCE_TYPE_MENU_CATEGORY,
    SOURCE_TYPE_MENU_ITEM,
    SOURCE_TYPE_RESTAURANT,
    SOURCE_TYPE_REVIEW,
)

_WHITESPACE_RE = re.compile(r"\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

FOOD_TYPE_LABELS = {
    "veg": "vegetarian",
    "non_veg": "non-vegetarian",
    "vegan": "vegan",
    "egg": "contains egg",
    "jain": "jain",
}


# ---------------------------------------------------------------------------
# Primitive helpers
# ---------------------------------------------------------------------------
def clean_text(value: Any) -> str:
    """Trim and collapse whitespace; return '' for non-strings/None."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return _WHITESPACE_RE.sub(" ", value).strip()


def normalize_cuisines(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in value:
        text = clean_text(item)
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def normalize_string_list(value: Any, limit: int = 20) -> list[str]:
    """Normalize a list of tags/labels, also splitting comma-joined entries.

    Some legacy branch documents store a single comma-joined string inside
    their `tags` array (e.g. ["family,-premium"]); those are expanded here.
    """
    if not isinstance(value, (list, tuple, set)):
        return []
    parts: list[str] = []
    for item in value:
        text = clean_text(item)
        if not text:
            continue
        parts.extend(part.strip() for part in text.split(",") if part.strip())
    return normalize_cuisines(parts)[:limit]


def to_iso(value: Any) -> str | None:
    """Serialize a datetime (or pass through a short string) deterministically."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, str):
        return value.strip()[:64] or None
    return None


def doc_id(value: Any) -> str | None:
    """Return the string id of a document or raw id value."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        raw = value.get("_id")
    else:
        raw = value
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        # e.g. {"$oid": "..."}
        raw = raw.get("$oid") or raw.get("_id")
    text = str(raw).strip()
    return text or None


def content_hash(text: str) -> str:
    normalized = clean_text(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def make_chunk_id(source_type: str, source_id: str, chunk_index: int) -> str:
    return f"{source_type}:{source_id}:{int(chunk_index)}"


# ---------------------------------------------------------------------------
# Chunk splitting
# ---------------------------------------------------------------------------
def _overlap_tail(text: str, overlap: int) -> str:
    if overlap <= 0 or not text:
        return ""
    tail = text[-overlap:]
    space = tail.find(" ")
    if space != -1 and space < len(tail) - 1:
        tail = tail[space + 1 :]
    return tail.strip()


def split_text(
    text: str,
    max_chars: int = MAX_CHUNK_CHARS,
    overlap: int = CHUNK_OVERLAP_CHARS,
) -> list[str]:
    """Deterministically split text into <= max_chars chunks.

    Sentence-aware packing with a hard-split fallback for very long sentences.
    Returns [] for empty/whitespace-only input.
    """
    normalized = clean_text(text)
    if not normalized:
        return []
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if len(normalized) <= max_chars:
        return [normalized]

    overlap = max(0, min(int(overlap), max_chars - 1))

    # 1. Break into sentence-ish units; hard-split anything larger than a chunk.
    units: list[str] = []
    for sentence in _SENTENCE_SPLIT_RE.split(normalized):
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(sentence) <= max_chars:
            units.append(sentence)
            continue
        step = max(1, max_chars - overlap)
        start = 0
        while start < len(sentence):
            piece = sentence[start : start + max_chars].strip()
            if piece:
                units.append(piece)
            if start + max_chars >= len(sentence):
                break
            start += step

    # 2. Greedy packing with optional overlap tail.
    chunks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit[:max_chars].strip()
            continue
        candidate = f"{current} {unit}"
        if len(candidate) <= max_chars:
            current = candidate
            continue

        chunks.append(current)
        tail = _overlap_tail(current, overlap)
        with_tail = f"{tail} {unit}".strip() if tail else unit
        current = (with_tail if len(with_tail) <= max_chars else unit)[:max_chars].strip()

    if current and (not chunks or chunks[-1] != current):
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# Chunk document factory
# ---------------------------------------------------------------------------
def _build_chunk(
    *,
    source_type: str,
    source_id: str,
    restaurant_id: str,
    chunk_index: int,
    text: str,
    metadata: Mapping[str, Any],
    source_updated_at: Any = None,
) -> dict[str, Any]:
    normalized_text = clean_text(text)
    chunk_id = make_chunk_id(source_type, source_id, chunk_index)
    meta = {key: value for key, value in metadata.items() if value is not None}
    meta["embedding_model"] = EMBEDDING_MODEL_NAME
    return {
        "_id": chunk_id,
        "chunk_id": chunk_id,
        "restaurant_id": str(restaurant_id),
        "source_type": source_type,
        "source_id": str(source_id),
        "chunk_index": int(chunk_index),
        "text": normalized_text,
        "content_hash": content_hash(normalized_text),
        "embedding_model": EMBEDDING_MODEL_NAME,
        "metadata": meta,
        "source_updated_at": to_iso(source_updated_at),
    }


def _expand_chunks(
    *,
    source_type: str,
    source_id: str,
    restaurant_id: str,
    text: str,
    metadata: Mapping[str, Any],
    source_updated_at: Any = None,
    max_chars: int = MAX_CHUNK_CHARS,
) -> list[dict[str, Any]]:
    pieces = split_text(text, max_chars=max_chars)
    return [
        _build_chunk(
            source_type=source_type,
            source_id=source_id,
            restaurant_id=restaurant_id,
            chunk_index=index,
            text=piece,
            metadata=metadata,
            source_updated_at=source_updated_at,
        )
        for index, piece in enumerate(pieces)
    ]


# ---------------------------------------------------------------------------
# Restaurant / branch
# ---------------------------------------------------------------------------
def is_branch_active(branch: Mapping[str, Any]) -> bool:
    """A restaurant is publicly active only when approved, active and not deleted."""
    if not isinstance(branch, Mapping):
        return False
    return (
        bool(branch.get("isActive", True))
        and branch.get("status") == "approved"
        and not bool(branch.get("isDeleted", False))
    )


def _branch_address(branch: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = branch.get("address")
    return raw if isinstance(raw, Mapping) else {}


def _branch_location(branch: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = branch.get("location")
    return raw if isinstance(raw, Mapping) else {}


def branch_city(branch: Mapping[str, Any]) -> str:
    """City from either supported branch shape (`address.city` or `location.city`)."""
    return clean_text(_branch_address(branch).get("city")) or clean_text(
        _branch_location(branch).get("city")
    )


def branch_cuisines(branch: Mapping[str, Any]) -> list[str]:
    """Cuisines from both supported branch shapes.

    - legacy/branch shape: `cuisines: ["Indian", "Chinese"]`
    - brand/branch shape: `cuisine: "Indian"`, `cuisineTypes: [...]`
    """
    combined: list[str] = []
    single = clean_text(branch.get("cuisine"))
    if single:
        combined.append(single)
    combined.extend(normalize_cuisines(branch.get("cuisineTypes")))
    combined.extend(normalize_cuisines(branch.get("cuisines")))
    return normalize_cuisines(combined)


def branch_service_modes(branch: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("serviceModes", "services"):
        raw = branch.get(key)
        if isinstance(raw, Mapping):
            return raw
    return {}


def branch_base_metadata(branch: Mapping[str, Any]) -> dict[str, Any]:
    address = _branch_address(branch)
    meta: dict[str, Any] = {
        "city": branch_city(branch) or None,
        "cuisine": branch_cuisines(branch),
        "is_active": is_branch_active(branch),
    }
    area = clean_text(address.get("area")) or clean_text(address.get("landmark"))
    if area:
        meta["area"] = area
    status = clean_text(branch.get("status"))
    if status:
        meta["status"] = status
    branch_type = clean_text(branch.get("branchType"))
    if branch_type:
        meta["branch_type"] = branch_type
    return meta


def _branch_name(branch: Mapping[str, Any]) -> str:
    return clean_text(branch.get("branchName") or branch.get("name")) or "Restaurant"


def _cuisine_label(branch: Mapping[str, Any]) -> str:
    cuisines = branch_cuisines(branch)
    return ", ".join(cuisines) if cuisines else "multi-cuisine"


def _city_label(branch: Mapping[str, Any]) -> str:
    return branch_city(branch) or "the city"


def build_restaurant_chunks(branch: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One `restaurant_description` chunk (split only if text exceeds limit)."""
    branch_id = doc_id(branch)
    if not branch_id:
        return []

    address = _branch_address(branch)
    name = _branch_name(branch)
    area = clean_text(address.get("area"))
    city = branch_city(branch)

    location = f"in {area}, {city}" if area and city else (f"in {city}" if city else "")
    intro = f"{name} is a {_cuisine_label(branch)} restaurant {location}.".replace("  ", " ").strip()
    parts = [intro]

    description = clean_text(branch.get("description"))
    if description:
        parts.append(description)

    tags = normalize_string_list(branch.get("tags"))
    if tags:
        parts.append("Highlights: " + ", ".join(tags) + ".")

    service_modes = branch_service_modes(branch)
    services = [
        label
        for key, label in (("dineIn", "dine-in"), ("takeaway", "takeaway"), ("delivery", "delivery"))
        if service_modes.get(key)
    ]
    if services:
        parts.append("Service options: " + ", ".join(services) + ".")

    branch_type = clean_text(branch.get("branchType"))
    if branch_type and branch_type != "branch":
        parts.append(f"Outlet type: {branch_type.replace('_', ' ')}.")

    metadata = branch_base_metadata(branch)
    metadata["restaurant_name"] = name

    return _expand_chunks(
        source_type=SOURCE_TYPE_RESTAURANT,
        source_id=branch_id,
        restaurant_id=branch_id,
        text=" ".join(parts),
        metadata=metadata,
        source_updated_at=branch.get("updatedAt"),
    )


# ---------------------------------------------------------------------------
# Menu category
# ---------------------------------------------------------------------------
def build_category_chunks(
    category: Mapping[str, Any],
    branch: Mapping[str, Any] | None,
    item_names: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """`menu_category` chunk; skipped when the parent branch is missing."""
    category_id = doc_id(category)
    branch_id = doc_id(branch)
    if not category_id or not branch_id or not isinstance(branch, Mapping):
        return []

    name = clean_text(category.get("name")) or "Menu"
    branch_name = _branch_name(branch)
    city = _city_label(branch)

    parts = [f"{name} menu section at {branch_name}, a {_cuisine_label(branch)} restaurant in {city}."]

    description = clean_text(category.get("description"))
    if description:
        parts.append(description)

    cleaned_item_names = [clean_text(item) for item in (item_names or []) if clean_text(item)]
    if cleaned_item_names:
        parts.append("Dishes in this section: " + ", ".join(cleaned_item_names[:30]) + ".")

    metadata = branch_base_metadata(branch)
    metadata["is_active"] = bool(metadata["is_active"]) and bool(category.get("isActive", True))
    metadata["restaurant_name"] = branch_name
    metadata["category_name"] = name

    return _expand_chunks(
        source_type=SOURCE_TYPE_MENU_CATEGORY,
        source_id=category_id,
        restaurant_id=branch_id,
        text=" ".join(parts),
        metadata=metadata,
        source_updated_at=category.get("updatedAt"),
    )


# ---------------------------------------------------------------------------
# Menu item
# ---------------------------------------------------------------------------
def build_menu_item_chunks(
    item: Mapping[str, Any],
    branch: Mapping[str, Any] | None,
    category: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """`menu_item` chunk; prices/availability values are intentionally excluded."""
    item_id = doc_id(item)
    branch_id = doc_id(branch)
    if not item_id or not branch_id or not isinstance(branch, Mapping):
        return []

    name = clean_text(item.get("name")) or "Dish"
    branch_name = _branch_name(branch)
    city = _city_label(branch)
    category_name = clean_text(category.get("name")) if isinstance(category, Mapping) else ""

    parts = [f"{name} is served at {branch_name}, a {_cuisine_label(branch)} restaurant in {city}."]

    if category_name:
        parts.append(f"Menu section: {category_name}.")

    food_type = clean_text(item.get("foodType"))
    if food_type:
        parts.append(f"Dietary type: {FOOD_TYPE_LABELS.get(food_type, food_type.replace('_', ' '))}.")

    description = clean_text(item.get("description")) or clean_text(item.get("shortDescription"))
    if description:
        parts.append(description)

    flags = []
    if item.get("isChefSpecial"):
        flags.append("chef's special")
    if item.get("isFeatured"):
        flags.append("bestseller")
    if item.get("isRecommended"):
        flags.append("recommended")
    if flags:
        parts.append("Featured as: " + ", ".join(flags) + ".")

    tags = normalize_string_list(item.get("tags"))
    if tags:
        parts.append("Tags: " + ", ".join(tags) + ".")

    branch_meta = branch_base_metadata(branch)
    branch_active = bool(branch_meta["is_active"])
    category_active = bool(category.get("isActive", True)) if isinstance(category, Mapping) else True
    metadata = dict(branch_meta)
    metadata["is_active"] = (
        branch_active
        and category_active
        and bool(item.get("isActive", True))
        and bool(item.get("isAvailable", True))
    )
    metadata["restaurant_name"] = branch_name
    metadata["item_name"] = name
    category_id = doc_id(category) if isinstance(category, Mapping) else None
    if category_id:
        metadata["category_id"] = category_id
    if category_name:
        metadata["category_name"] = category_name
    if food_type:
        metadata["food_type"] = food_type

    return _expand_chunks(
        source_type=SOURCE_TYPE_MENU_ITEM,
        source_id=item_id,
        restaurant_id=branch_id,
        text=" ".join(parts),
        metadata=metadata,
        source_updated_at=item.get("updatedAt"),
    )


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------
def build_review_chunks(
    review: Mapping[str, Any],
    branch: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """`review` chunk for published, non-empty review text only (no reviewer PII)."""
    review_id = doc_id(review)
    branch_id = doc_id(branch)
    if not review_id or not branch_id or not isinstance(branch, Mapping):
        return []

    if clean_text(review.get("status") or "published").lower() != "published":
        return []

    review_text = clean_text(review.get("review"))
    if not review_text:
        return []
    review_text = review_text[:MAX_REVIEW_CHARS]

    branch_name = _branch_name(branch)
    city = _city_label(branch)
    parts = []
    rating = review.get("overallRating")
    if isinstance(rating, (int, float)) and not isinstance(rating, bool):
        parts.append(f"Rated {float(rating):.1f} out of 5.")
    parts.append(f"Guest review of {branch_name} in {city}: {review_text}")

    metadata = branch_base_metadata(branch)
    metadata["restaurant_name"] = branch_name
    if isinstance(rating, (int, float)) and not isinstance(rating, bool):
        metadata["rating"] = round(float(rating), 2)

    return _expand_chunks(
        source_type=SOURCE_TYPE_REVIEW,
        source_id=review_id,
        restaurant_id=branch_id,
        text=" ".join(parts),
        metadata=metadata,
        source_updated_at=review.get("updatedAt"),
    )
