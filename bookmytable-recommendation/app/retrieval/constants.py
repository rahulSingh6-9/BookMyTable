"""Fixed constants for the BookMyTable vector pipeline.

Names that are part of the contract with Atlas / the app database are pinned
here (not configurable via env) so that an indexing run, the change-stream
worker and the search API can never disagree about where data lives.
"""
from __future__ import annotations

# ---------------------------------------------------------------------------
# Embedding model (E5 family: passages and queries use distinct prefixes)
# ---------------------------------------------------------------------------
EMBEDDING_MODEL_NAME = "intfloat/multilingual-e5-small"
EMBEDDING_DIMENSIONS = 384
PASSAGE_PREFIX = "passage: "
QUERY_PREFIX = "query: "

# ---------------------------------------------------------------------------
# Databases & collections
# ---------------------------------------------------------------------------
# Application (source) database — inspected live as `bookmytable`
# (overridable with VECTOR_APP_DB_NAME for non-production deployments).
APP_DB_NAME = "bookmytable"

# Vector database + collection — pinned exactly as requested.
VECTOR_DB_NAME = "BMT_Vector"
VECTOR_COLLECTION_NAME = "knowledge_chunks"
CHECKPOINT_COLLECTION_NAME = "indexer_checkpoints"

# Atlas Vector Search index name on BMT_Vector.knowledge_chunks
ATLAS_VECTOR_INDEX_NAME = "knowledge_chunks_vector_index"

# ---------------------------------------------------------------------------
# Source collections (the ONLY collections that may ever be vectorized)
# ---------------------------------------------------------------------------
SOURCE_COLLECTION_RESTAURANTS = "restaurantbranches"
SOURCE_COLLECTION_MENU_CATEGORIES = "menucategories"
SOURCE_COLLECTION_MENU_ITEMS = "menuitems"
SOURCE_COLLECTION_REVIEWS = "reviews"

WATCHED_COLLECTIONS = (
    SOURCE_COLLECTION_RESTAURANTS,
    SOURCE_COLLECTION_MENU_CATEGORIES,
    SOURCE_COLLECTION_MENU_ITEMS,
    SOURCE_COLLECTION_REVIEWS,
)

# Explicitly forbidden source collections (documentation + guard tests).
# Bookings, users, payments, favorites and interaction events are NEVER
# read for vectorization.
FORBIDDEN_SOURCE_COLLECTIONS = (
    "bookings",
    "users",
    "payments",
    "favorites",
    "user_interactions",
    "restaurantbranches_private",
)

COLLECTION_TO_KIND = {
    SOURCE_COLLECTION_RESTAURANTS: "restaurant",
    SOURCE_COLLECTION_MENU_CATEGORIES: "category",
    SOURCE_COLLECTION_MENU_ITEMS: "menu_item",
    SOURCE_COLLECTION_REVIEWS: "review",
}

# Chunk `source_type` values stored in the vector collection
SOURCE_TYPE_RESTAURANT = "restaurant_description"
SOURCE_TYPE_MENU_CATEGORY = "menu_category"
SOURCE_TYPE_MENU_ITEM = "menu_item"
SOURCE_TYPE_REVIEW = "review"

SOURCE_TYPES = (
    SOURCE_TYPE_RESTAURANT,
    SOURCE_TYPE_MENU_CATEGORY,
    SOURCE_TYPE_MENU_ITEM,
    SOURCE_TYPE_REVIEW,
)

# ---------------------------------------------------------------------------
# Chunking limits
# ---------------------------------------------------------------------------
MAX_CHUNK_CHARS = 900
CHUNK_OVERLAP_CHARS = 120
MAX_REVIEW_CHARS = 2000

# ---------------------------------------------------------------------------
# Checkpoint / status document ids (inside CHECKPOINT_COLLECTION_NAME)
# ---------------------------------------------------------------------------
CHECKPOINT_CHANGE_STREAM_ID = "change_stream"
STATUS_LAST_FULL_INDEX_ID = "last_full_index"
STATUS_LAST_INCREMENTAL_SYNC_ID = "last_incremental_sync"
STATUS_WORKER_ID = "worker_status"

# ---------------------------------------------------------------------------
# Atlas Vector Search index definition
# ---------------------------------------------------------------------------
# The Atlas Search index field limit is 40 fields; this definition uses 7.
ATLAS_VECTOR_INDEX_DEFINITION = {
    "name": ATLAS_VECTOR_INDEX_NAME,
    "type": "vectorSearch",
    "definition": {
        "fields": [
            {
                "type": "vector",
                "path": "embedding",
                "numDimensions": EMBEDDING_DIMENSIONS,
                "similarity": "cosine",
            },
            {"type": "filter", "path": "restaurant_id"},
            {"type": "filter", "path": "source_type"},
            {"type": "filter", "path": "metadata.city"},
            {"type": "filter", "path": "metadata.cuisine"},
            {"type": "filter", "path": "metadata.is_active"},
            {"type": "filter", "path": "metadata.embedding_model"},
        ]
    },
}

# Secondary (non-vector) indexes created on the vector collection to make
# cleanup / lookups efficient. Purely additive; created if absent.
VECTOR_COLLECTION_SECONDARY_INDEXES = (
    ([("restaurant_id", 1), ("source_type", 1)], "restaurant_source_type"),
    ([("source_type", 1), ("source_id", 1)], "source_type_source_id"),
    ([("content_hash", 1)], "content_hash"),
)
