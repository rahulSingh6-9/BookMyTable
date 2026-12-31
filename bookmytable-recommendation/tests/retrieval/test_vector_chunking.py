"""Unit tests for deterministic chunking, hashing and source builders."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bson import ObjectId

from vector.chunks import (
    branch_city,
    branch_cuisines,
    build_category_chunks,
    build_menu_item_chunks,
    build_restaurant_chunks,
    build_review_chunks,
    clean_text,
    content_hash,
    doc_id,
    is_branch_active,
    make_chunk_id,
    normalize_string_list,
    split_text,
    to_iso,
)
from vector.constants import (
    EMBEDDING_MODEL_NAME,
    MAX_CHUNK_CHARS,
    MAX_REVIEW_CHARS,
    SOURCE_TYPE_MENU_CATEGORY,
    SOURCE_TYPE_MENU_ITEM,
    SOURCE_TYPE_RESTAURANT,
    SOURCE_TYPE_REVIEW,
)

BRANCH_LEGACY = {
    "_id": "b1",
    "branchName": "Spice Garden",
    "description": "Cozy family restaurant serving North Indian classics.",
    "cuisines": ["Indian", "North Indian"],
    "address": {"city": "Jaipur", "landmark": "MI Road"},
    "serviceModes": {"dineIn": True, "takeaway": True, "delivery": False},
    "tags": ["family", "premium,outdoor"],
    "status": "approved",
    "isActive": True,
    "isDeleted": False,
    "updatedAt": datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
}

BRANCH_BRAND = {
    "_id": "b2",
    "name": "Sushi Bay",
    "description": "Modern Japanese kitchen with seasonal sushi.",
    "cuisine": "Japanese",
    "cuisineTypes": ["Sushi", "Asian"],
    "location": {"city": "Mumbai", "coordinates": [72.87, 19.07]},
    "services": {"dineIn": True, "takeaway": False, "delivery": True},
    "tags": ["date-night"],
    "status": "approved",
    "isActive": True,
    "updatedAt": datetime(2026, 1, 3, 11, 30, tzinfo=timezone.utc),
}


# --------------------------------------------------------------------------- #
# Primitive helpers
# --------------------------------------------------------------------------- #
def test_split_text_handles_empty_short_and_exact_limit():
    assert split_text("") == []
    assert split_text("   \n\t ") == []
    assert split_text("Hello world") == ["Hello world"]
    exact = "a" * 50
    assert split_text(exact, max_chars=50) == [exact]


def test_split_text_is_deterministic_and_bounded():
    sentences = " ".join(f"Sentence number {i} talks about delicious food." for i in range(80))
    first = split_text(sentences, max_chars=300, overlap=40)
    second = split_text(sentences, max_chars=300, overlap=40)
    assert first == second
    assert len(first) > 1
    assert all(0 < len(piece) <= 300 for piece in first)
    # No content is lost: every sentence appears in some chunk.
    rejoined = " ".join(first)
    for i in range(80):
        assert f"Sentence number {i} talks about delicious food." in rejoined


def test_split_text_hard_splits_unbreakable_text():
    text = "x" * 2500
    pieces = split_text(text, max_chars=900, overlap=120)
    assert len(pieces) >= 3
    assert all(len(piece) <= 900 for piece in pieces)
    assert pieces[0].startswith("x" * 100)
    assert pieces[-1].endswith("x" * 100)


def test_split_text_rejects_non_positive_max_chars():
    try:
        split_text("hello", max_chars=0)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_content_hash_is_sha256_of_normalized_text():
    assert content_hash("  Hello   World \n") == content_hash("Hello World")
    assert len(content_hash("Hello World")) == 64
    assert content_hash("Hello World") != content_hash("Hello World!")
    assert content_hash("") == content_hash("   ")


def test_make_chunk_id_is_deterministic():
    assert make_chunk_id("menu_item", "abc", 0) == "menu_item:abc:0"
    assert make_chunk_id("review", "abc", 12) == "review:abc:12"


def test_clean_text_and_doc_id_variants():
    assert clean_text(None) == ""
    assert clean_text("  a \n b  ") == "a b"
    assert clean_text(123) == "123"
    oid = ObjectId()
    assert doc_id(oid) == str(oid)
    assert doc_id({"_id": oid}) == str(oid)
    assert doc_id({"_id": {"$oid": "abc"}}) == "abc"
    assert doc_id("  xyz ") == "xyz"
    assert doc_id(None) is None


def test_to_iso_normalizes_timezones():
    naive = datetime(2026, 1, 2, 10, 0)
    assert to_iso(naive) == "2026-01-02T10:00:00+00:00"
    shifted = datetime(2026, 1, 2, 15, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert to_iso(shifted) == "2026-01-02T10:00:00+00:00"
    assert to_iso(None) is None
    assert to_iso(" 2026-01-02 ") == "2026-01-02"


def test_normalize_string_list_splits_comma_joined_tags_and_dedupes():
    tags = normalize_string_list(["family", "premium,outdoor", "Family", " outdoor ", ""])
    assert tags == ["family", "premium", "outdoor"]
    assert normalize_string_list(None) == []


# --------------------------------------------------------------------------- #
# Branch shapes / metadata
# --------------------------------------------------------------------------- #
def test_branch_helpers_support_both_schemas():
    assert branch_city(BRANCH_LEGACY) == "Jaipur"
    assert branch_city(BRANCH_BRAND) == "Mumbai"
    assert branch_cuisines(BRANCH_LEGACY) == ["Indian", "North Indian"]
    assert branch_cuisines(BRANCH_BRAND) == ["Japanese", "Sushi", "Asian"]
    assert is_branch_active(BRANCH_LEGACY) is True
    assert is_branch_active({**BRANCH_LEGACY, "status": "pending"}) is False
    assert is_branch_active({**BRANCH_LEGACY, "isActive": False}) is False
    assert is_branch_active({**BRANCH_LEGACY, "isDeleted": True}) is False


def test_restaurant_chunks_legacy_shape():
    chunks = build_restaurant_chunks(BRANCH_LEGACY)
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk["_id"] == "restaurant_description:b1:0"
    assert chunk["chunk_id"] == chunk["_id"]
    assert chunk["source_type"] == SOURCE_TYPE_RESTAURANT
    assert chunk["source_id"] == "b1"
    assert chunk["restaurant_id"] == "b1"
    assert chunk["chunk_index"] == 0
    assert chunk["embedding_model"] == EMBEDDING_MODEL_NAME
    assert chunk["metadata"]["embedding_model"] == EMBEDDING_MODEL_NAME
    assert chunk["metadata"]["city"] == "Jaipur"
    assert chunk["metadata"]["cuisine"] == ["Indian", "North Indian"]
    assert chunk["metadata"]["is_active"] is True
    assert chunk["metadata"]["area"] == "MI Road"
    assert chunk["metadata"]["restaurant_name"] == "Spice Garden"
    assert chunk["content_hash"] == content_hash(chunk["text"])
    assert chunk["source_updated_at"] == "2026-01-02T10:00:00+00:00"
    text = chunk["text"]
    for expected in ("Spice Garden", "Indian, North Indian", "Jaipur", "Cozy family restaurant", "family", "outdoor", "dine-in", "takeaway"):
        assert expected in text
    assert "delivery" not in text


def test_restaurant_chunks_brand_shape_and_inactive_flag():
    chunks = build_restaurant_chunks(BRANCH_BRAND)
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk["metadata"]["city"] == "Mumbai"
    assert chunk["metadata"]["cuisine"] == ["Japanese", "Sushi", "Asian"]
    assert chunk["metadata"]["is_active"] is True
    assert "Sushi Bay" in chunk["text"]
    assert "Japanese, Sushi, Asian" in chunk["text"]
    assert "delivery" in chunk["text"]

    inactive = build_restaurant_chunks({**BRANCH_BRAND, "status": "suspended"})[0]
    assert inactive["metadata"]["is_active"] is False
    # The text does not mention the moderation status, so the content hash is stable
    # across activation changes (metadata-only update in the indexer).
    assert inactive["content_hash"] == chunk["content_hash"]


def test_restaurant_chunk_ids_are_order_independent():
    reordered = {key: BRANCH_LEGACY[key] for key in reversed(list(BRANCH_LEGACY.keys()))}
    first = build_restaurant_chunks(BRANCH_LEGACY)[0]
    second = build_restaurant_chunks(reordered)[0]
    assert first["_id"] == second["_id"]
    assert first["content_hash"] == second["content_hash"]


def test_long_restaurant_description_splits_into_multiple_deterministic_chunks():
    long_branch = {
        **BRANCH_LEGACY,
        "_id": "b-long",
        "description": " ".join(f"Detail sentence {i} about the dining room and menu." for i in range(80)),
    }
    chunks = build_restaurant_chunks(long_branch)
    assert len(chunks) > 1
    assert [c["_id"] for c in chunks] == [f"restaurant_description:b-long:{i}" for i in range(len(chunks))]
    assert [c["chunk_index"] for c in chunks] == list(range(len(chunks)))
    assert all(len(c["text"]) <= MAX_CHUNK_CHARS for c in chunks)
    assert len({c["content_hash"] for c in chunks}) == len(chunks)
    assert build_restaurant_chunks(long_branch) == chunks


# --------------------------------------------------------------------------- #
# Menu category
# --------------------------------------------------------------------------- #
def test_category_chunk_includes_branch_context_and_dish_names():
    category = {
        "_id": "c1",
        "name": "Main Course",
        "description": "Hearty curries.",
        "branch": "b1",
        "isActive": True,
        "updatedAt": datetime(2026, 1, 4, 9, 0, tzinfo=timezone.utc),
    }
    chunks = build_category_chunks(category, BRANCH_LEGACY, ["Paneer Butter Masala", "Garlic Naan", " ", None])
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk["_id"] == f"{SOURCE_TYPE_MENU_CATEGORY}:c1:0"
    assert chunk["restaurant_id"] == "b1"
    assert chunk["metadata"]["category_name"] == "Main Course"
    assert chunk["metadata"]["city"] == "Jaipur"
    assert chunk["metadata"]["cuisine"] == ["Indian", "North Indian"]
    assert chunk["metadata"]["is_active"] is True
    for expected in ("Main Course", "Spice Garden", "Jaipur", "Hearty curries", "Paneer Butter Masala", "Garlic Naan"):
        assert expected in chunk["text"]


def test_category_chunk_skipped_when_parent_branch_missing():
    category = {"_id": "c-orphan", "name": "Orphan Section", "branch": "missing", "isActive": True}
    assert build_category_chunks(category, None, ["Dish"]) == []


def test_category_inactive_and_unapproved_branch_mark_chunk_inactive():
    category = {"_id": "c1", "name": "Main Course", "branch": "b1", "isActive": False}
    chunk = build_category_chunks(category, BRANCH_LEGACY, [])[0]
    assert chunk["metadata"]["is_active"] is False
    active_category = {**category, "isActive": True}
    pending_branch_chunk = build_category_chunks(active_category, {**BRANCH_LEGACY, "status": "pending"}, [])[0]
    assert pending_branch_chunk["metadata"]["is_active"] is False


# --------------------------------------------------------------------------- #
# Menu item
# --------------------------------------------------------------------------- #
def test_menu_item_chunk_includes_context_and_excludes_price():
    item = {
        "_id": "i1",
        "name": "Paneer Butter Masala",
        "description": "Creamy tomato gravy with soft paneer cubes.",
        "foodType": "veg",
        "branch": "b1",
        "category": "c1",
        "price": 499,
        "isActive": True,
        "isAvailable": True,
        "isChefSpecial": True,
        "isFeatured": True,
        "isRecommended": True,
        "tags": ["bestseller", "creamy"],
        "updatedAt": datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc),
    }
    category = {"_id": "c1", "name": "Main Course", "isActive": True}
    chunks = build_menu_item_chunks(item, BRANCH_LEGACY, category)
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk["_id"] == f"{SOURCE_TYPE_MENU_ITEM}:i1:0"
    assert chunk["restaurant_id"] == "b1"
    assert chunk["metadata"]["item_name"] == "Paneer Butter Masala"
    assert chunk["metadata"]["category_id"] == "c1"
    assert chunk["metadata"]["category_name"] == "Main Course"
    assert chunk["metadata"]["food_type"] == "veg"
    assert chunk["metadata"]["city"] == "Jaipur"
    assert chunk["metadata"]["is_active"] is True
    for expected in (
        "Paneer Butter Masala",
        "Spice Garden",
        "Jaipur",
        "Menu section: Main Course",
        "Dietary type: vegetarian",
        "Creamy tomato gravy",
        "chef's special",
        "bestseller",
        "recommended",
        "creamy",
    ):
        assert expected in chunk["text"]
    # Live price / stock values are deliberately excluded.
    assert "499" not in chunk["text"]
    assert "price" not in chunk["metadata"]
    assert "499" not in str(chunk["metadata"])


def test_menu_item_without_category_and_or_missing_branch():
    item = {
        "_id": "i2",
        "name": "Masala Chai",
        "foodType": "veg",
        "branch": "b1",
        "isActive": True,
        "isAvailable": True,
    }
    chunk = build_menu_item_chunks(item, BRANCH_LEGACY, None)[0]
    assert "Menu section:" not in chunk["text"]
    assert "category_id" not in chunk["metadata"]
    assert "category_name" not in chunk["metadata"]
    assert build_menu_item_chunks(item, None, None) == []


def test_menu_item_inactive_flags_inherit_branch_and_category():
    item = {"_id": "i3", "name": "Dish", "branch": "b1", "category": "c1", "isActive": True, "isAvailable": True}
    category_on = {"_id": "c1", "name": "Cat", "isActive": True}
    category_off = {"_id": "c1", "name": "Cat", "isActive": False}
    assert build_menu_item_chunks(item, BRANCH_LEGACY, category_on)[0]["metadata"]["is_active"] is True
    assert build_menu_item_chunks(item, BRANCH_LEGACY, category_off)[0]["metadata"]["is_active"] is False
    assert build_menu_item_chunks({**item, "isActive": False}, BRANCH_LEGACY, category_on)[0]["metadata"]["is_active"] is False
    assert build_menu_item_chunks({**item, "isAvailable": False}, BRANCH_LEGACY, category_on)[0]["metadata"]["is_active"] is False
    assert build_menu_item_chunks(item, {**BRANCH_LEGACY, "status": "pending"}, category_on)[0]["metadata"]["is_active"] is False
    # Deactivating a category does not change item text -> metadata-only update upstream.
    assert (
        build_menu_item_chunks(item, BRANCH_LEGACY, category_on)[0]["content_hash"]
        == build_menu_item_chunks(item, BRANCH_LEGACY, category_off)[0]["content_hash"]
    )


# --------------------------------------------------------------------------- #
# Reviews
# --------------------------------------------------------------------------- #
def test_review_chunk_published_text_only_and_no_reviewer_pii():
    review = {
        "_id": "r1",
        "restaurant": "b1",
        "user": "user-should-never-appear",
        "booking": "booking-should-never-appear",
        "review": "Amazing paneer and warm service. Will visit again!",
        "overallRating": 4.5,
        "status": "published",
        "updatedAt": datetime(2026, 1, 6, 8, 0, tzinfo=timezone.utc),
    }
    chunks = build_review_chunks(review, BRANCH_LEGACY)
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk["_id"] == f"{SOURCE_TYPE_REVIEW}:r1:0"
    assert chunk["restaurant_id"] == "b1"
    assert chunk["metadata"]["restaurant_name"] == "Spice Garden"
    assert chunk["metadata"]["city"] == "Jaipur"
    assert chunk["metadata"]["rating"] == 4.5
    assert chunk["metadata"]["is_active"] is True
    assert "Rated 4.5 out of 5." in chunk["text"]
    assert "Guest review of Spice Garden in Jaipur: Amazing paneer" in chunk["text"]
    assert "user-should-never-appear" not in chunk["text"]
    assert "booking-should-never-appear" not in chunk["text"]
    assert "user" not in chunk["metadata"]
    assert "booking" not in chunk["metadata"]


def test_review_skips_unpublished_empty_and_missing_parent():
    base = {"_id": "r1", "restaurant": "b1", "review": "Lovely food.", "status": "published", "overallRating": 5}
    assert build_review_chunks({**base, "status": "pending"}, BRANCH_LEGACY) == []
    assert build_review_chunks({**base, "status": "hidden"}, BRANCH_LEGACY) == []
    assert build_review_chunks({**base, "review": "   "}, BRANCH_LEGACY) == []
    assert build_review_chunks({**base, "review": None}, BRANCH_LEGACY) == []
    assert build_review_chunks(base, None) == []


def test_review_text_truncated_and_long_review_split_into_chunks():
    long_text = " ".join(f"Tasty dish number {i} was wonderful." for i in range(300))
    review = {"_id": "r-long", "restaurant": "b1", "review": long_text, "status": "published", "overallRating": 4}
    chunks = build_review_chunks(review, BRANCH_LEGACY)
    assert len(chunks) > 1
    assert [c["_id"] for c in chunks] == [f"review:r-long:{i}" for i in range(len(chunks))]
    assert all(len(c["text"]) <= MAX_CHUNK_CHARS for c in chunks)
    # The review portion is capped at MAX_REVIEW_CHARS before chunking.
    joined = " ".join(c["text"] for c in chunks)
    assert "Tasty dish number 299" not in joined
    assert "Tasty dish number 0" in joined
    assert len(long_text[:MAX_REVIEW_CHARS]) <= MAX_REVIEW_CHARS


def test_review_rating_optional_and_non_numeric_ignored():
    review = {"_id": "r2", "restaurant": "b1", "review": "Good.", "status": "published", "overallRating": "five"}
    chunk = build_review_chunks(review, BRANCH_LEGACY)[0]
    assert "Rated" not in chunk["text"]
    assert "rating" not in chunk["metadata"]
