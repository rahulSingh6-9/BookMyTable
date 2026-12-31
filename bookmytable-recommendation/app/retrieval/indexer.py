"""Indexing pipeline: full reconcile, incremental sync and per-event updates.

Core idea: the vector collection is a deterministic projection of four
application collections. Every run computes the expected chunk documents from
the CURRENT source state and diffs them against stored states:

  - missing chunk / changed content_hash / changed model / wrong dims -> re-embed + replace
  - same content_hash but metadata or source_updated_at changed     -> $set metadata only (no embedding)
  - identical                                                       -> skip (no embedding, no write)

Stale chunk ids (removed source docs, shrunk chunk counts, removed children)
are deleted. Re-running any operation is idempotent.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

import numpy as np

from app.retrieval.document_processing import (
    branch_city,
    branch_cuisines,
    build_category_chunks,
    build_menu_item_chunks,
    build_restaurant_chunks,
    build_review_chunks,
    clean_text,
    doc_id,
    is_branch_active,
)
from app.retrieval.constants import (
    COLLECTION_TO_KIND,
    EMBEDDING_DIMENSIONS,
    SOURCE_COLLECTION_MENU_CATEGORIES,
    SOURCE_COLLECTION_MENU_ITEMS,
    SOURCE_COLLECTION_RESTAURANTS,
    SOURCE_COLLECTION_REVIEWS,
    SOURCE_TYPE_MENU_CATEGORY,
    SOURCE_TYPE_MENU_ITEM,
    SOURCE_TYPE_RESTAURANT,
    SOURCE_TYPE_REVIEW,
    STATUS_LAST_FULL_INDEX_ID,
    STATUS_LAST_INCREMENTAL_SYNC_ID,
)
from app.retrieval.embeddings import EmbeddingDimensionError
from app.retrieval.vector_store import (
    VectorStore,
    batched,
    build_vector_document,
    metadata_fields_for,
    utcnow,
)

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 32
DEFAULT_EMBEDDING_BATCH_SIZE = 32


class IndexingError(RuntimeError):
    """Raised when indexing cannot complete (e.g. embedding failure)."""

    def __init__(self, message: str, summary: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.summary = summary or {}


class IndexingPipeline:
    def __init__(
        self,
        source_repo,
        vector_store: VectorStore,
        embedder,
        checkpoint_store=None,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        embedding_batch_size: int = DEFAULT_EMBEDDING_BATCH_SIZE,
        embed_retries: int = 2,
        retry_base_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.source_repo = source_repo
        self.vector_store = vector_store
        self.embedder = embedder
        self.checkpoint_store = checkpoint_store
        self.batch_size = max(1, int(batch_size))
        self.embedding_batch_size = max(1, int(embedding_batch_size))
        self.embed_retries = max(0, int(embed_retries))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self._sleep = sleep

    # ------------------------------------------------------------------ #
    # Full reconcile / incremental sync
    # ------------------------------------------------------------------ #
    def run_full_index(self, *, force_reembed: bool = False) -> dict[str, Any]:
        return self.run_reconcile(
            mode="full",
            status_key=STATUS_LAST_FULL_INDEX_ID,
            force_reembed=force_reembed,
        )

    def run_incremental_sync(self, *, force_reembed: bool = False) -> dict[str, Any]:
        return self.run_reconcile(
            mode="incremental",
            status_key=STATUS_LAST_INCREMENTAL_SYNC_ID,
            force_reembed=force_reembed,
        )

    def run_worker_initial_sync(self) -> dict[str, Any]:
        """Reconciliation run performed by the Change Stream worker before tailing."""
        return self.run_reconcile(
            mode="worker_initial_sync",
            status_key=STATUS_LAST_INCREMENTAL_SYNC_ID,
            force_reembed=False,
            raise_on_failure=True,
        )

    def run_reconcile(
        self,
        *,
        mode: str = "full",
        status_key: str | None = STATUS_LAST_FULL_INDEX_ID,
        force_reembed: bool = False,
        raise_on_failure: bool = False,
    ) -> dict[str, Any]:
        started = utcnow()
        started_perf = time.perf_counter()

        self.vector_store.ensure_schema()
        candidates, source_stats, skipped = self.collect_expected_chunks()
        stats = self.reconcile(
            candidates,
            cleanup_keys=None,
            force_reembed=force_reembed,
            raise_on_failure=False,
        )

        finished = utcnow()
        summary: dict[str, Any] = {
            "run_id": uuid.uuid4().hex,
            "mode": mode,
            "status": "success" if not stats["errors"] else "partial",
            "started_at": _iso(started),
            "finished_at": _iso(finished),
            "duration_seconds": round(time.perf_counter() - started_perf, 3),
            "sources": source_stats,
            "skipped": skipped,
            "expected_chunks": len(candidates),
            "new_chunks": stats["new_chunks"],
            "changed_chunks": stats["changed_chunks"],
            "embedded_chunks": stats["embedded_chunks"],
            "metadata_updated_chunks": stats["metadata_updated_chunks"],
            "unchanged_chunks": stats["unchanged_chunks"],
            "deleted_chunks": stats["deleted_chunks"],
            "failed_chunks": stats["failed_chunks"],
            "embedding_batches": stats["embedding_batches"],
            "vector_count_after": self._safe_vector_count(),
            "errors": stats["errors"][:20],
        }

        if self.checkpoint_store is not None and status_key:
            try:
                self.checkpoint_store.save_run_summary(status_key, summary)
            except Exception as exc:  # status persistence must not hide indexing results
                logger.error("Failed to persist run summary %s: %s", status_key, _safe_error(exc))

        self._log_summary(summary)

        if raise_on_failure and stats["errors"]:
            raise IndexingError(
                f"Indexing run ({mode}) completed with {stats['failed_chunks']} failed chunk(s) "
                f"and {len(stats['errors'])} error(s)",
                summary=summary,
            )
        return summary

    # ------------------------------------------------------------------ #
    # Building the expected chunk set from source collections
    # ------------------------------------------------------------------ #
    def collect_expected_chunks(
        self,
    ) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int]]:
        branches = self.source_repo.list_branches()
        categories = self.source_repo.list_categories()
        items = self.source_repo.list_menu_items()
        reviews = self.source_repo.list_reviews()

        branch_by_id = {doc_id(branch): branch for branch in branches if doc_id(branch)}
        category_by_id = {
            doc_id(category): category for category in categories if doc_id(category)
        }

        item_names_by_category: dict[str, list[str]] = {}
        for item in items:
            category_id = doc_id(item.get("category"))
            item_name = clean_text(item.get("name"))
            if category_id and item_name:
                item_names_by_category.setdefault(category_id, []).append(item_name)

        chunks: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def add(new_chunks: Sequence[Mapping[str, Any]]) -> None:
            for chunk in new_chunks:
                chunk_id = str(chunk["_id"])
                if chunk_id in seen_ids:
                    raise IndexingError(f"Deterministic chunk id collision: {chunk_id}")
                seen_ids.add(chunk_id)
                chunks.append(dict(chunk))

        source_stats = {
            "branches": len(branches),
            "branches_active": 0,
            "branches_with_city": 0,
            "branches_with_cuisine": 0,
            "categories": len(categories),
            "menu_items": len(items),
            "reviews": len(reviews),
            "reviews_published": 0,
            "reviews_indexed": 0,
        }
        skipped = {
            "categories_missing_parent": 0,
            "items_missing_parent": 0,
            "reviews_missing_parent": 0,
            "reviews_unpublished": 0,
            "reviews_empty": 0,
        }

        for branch in branches:
            if is_branch_active(branch):
                source_stats["branches_active"] += 1
            if branch_city(branch):
                source_stats["branches_with_city"] += 1
            if branch_cuisines(branch):
                source_stats["branches_with_cuisine"] += 1
            add(build_restaurant_chunks(branch))

        for category in categories:
            category_id = doc_id(category)
            branch = branch_by_id.get(doc_id(category.get("branch")))
            built = build_category_chunks(
                category,
                branch,
                item_names_by_category.get(category_id or "", []),
            )
            if built:
                add(built)
            elif branch is None:
                skipped["categories_missing_parent"] += 1

        for item in items:
            branch = branch_by_id.get(doc_id(item.get("branch")))
            category = category_by_id.get(doc_id(item.get("category")))
            built = build_menu_item_chunks(item, branch, category)
            if built:
                add(built)
            elif branch is None:
                skipped["items_missing_parent"] += 1

        for review in reviews:
            status = clean_text(review.get("status") or "published").lower()
            if status != "published":
                skipped["reviews_unpublished"] += 1
                continue
            source_stats["reviews_published"] += 1
            if not clean_text(review.get("review")):
                skipped["reviews_empty"] += 1
                continue
            branch = branch_by_id.get(doc_id(review.get("restaurant")))
            built = build_review_chunks(review, branch)
            if built:
                add(built)
                source_stats["reviews_indexed"] += 1
            elif branch is None:
                skipped["reviews_missing_parent"] += 1

        return chunks, source_stats, skipped

    # ------------------------------------------------------------------ #
    # Core diff + embed + write routine
    # ------------------------------------------------------------------ #
    def reconcile(
        self,
        candidates: Sequence[Mapping[str, Any]],
        *,
        cleanup_keys: set[tuple[str, str]] | None = None,
        existing_states: dict[str, dict[str, Any]] | None = None,
        force_reembed: bool = False,
        raise_on_failure: bool = False,
    ) -> dict[str, Any]:
        """Reconcile the vector collection with `candidates`.

        `cleanup_keys=None` performs global obsolete cleanup (full reconcile).
        Otherwise only existing chunks whose `(source_type, source_id)` is in
        `cleanup_keys` are eligible for deletion (per-source/event reconcile).
        """
        now = utcnow()
        existing = existing_states if existing_states is not None else self.vector_store.load_states()
        candidate_list = [dict(chunk) for chunk in candidates]
        candidate_ids = {str(chunk["_id"]) for chunk in candidate_list}

        embed_queue: list[dict[str, Any]] = []
        metadata_queue: list[dict[str, Any]] = []
        unchanged = 0
        new_chunks = 0
        changed_chunks = 0

        for chunk in candidate_list:
            chunk_id = str(chunk["_id"])
            state = existing.get(chunk_id)
            action = decide_action(chunk, state, force_reembed=force_reembed)
            if action == "embed":
                embed_queue.append(chunk)
                if state is None:
                    new_chunks += 1
                else:
                    changed_chunks += 1
            elif action == "metadata_update":
                metadata_queue.append(chunk)
            else:
                unchanged += 1

        # ---- Stale / obsolete ids ------------------------------------- #
        if cleanup_keys is None:
            stale_ids = [chunk_id for chunk_id in existing if chunk_id not in candidate_ids]
        else:
            stale_ids = [
                chunk_id
                for chunk_id, state in existing.items()
                if chunk_id not in candidate_ids
                and (state.get("source_type"), state.get("source_id")) in cleanup_keys
            ]

        errors: list[str] = []
        embedded_written = 0
        failed_chunks = 0
        embedding_batches = 0

        # ---- Embed (batched) + write ---------------------------------- #
        for batch in batched(embed_queue, self.embedding_batch_size):
            embedding_batches += 1
            try:
                vectors = self._embed_with_retries([chunk["text"] for chunk in batch])
                documents = [
                    build_vector_document(chunk, vector, now=now)
                    for chunk, vector in zip(batch, vectors)
                ]
            except Exception as exc:
                failed_chunks += len(batch)
                message = f"Embedding failed for {len(batch)} chunk(s): {_safe_error(exc)}"
                errors.append(message)
                logger.error(message)
                continue

            for write_batch in batched(documents, self.batch_size):
                try:
                    embedded_written += self.vector_store.replace_chunks(write_batch)
                except Exception as exc:
                    failed_chunks += len(write_batch)
                    message = f"Vector write failed for {len(write_batch)} chunk(s): {_safe_error(exc)}"
                    errors.append(message)
                    logger.error(message)

        # ---- Metadata-only updates (no embedding) --------------------- #
        metadata_updated = 0
        if metadata_queue:
            updates = [
                (
                    str(chunk["_id"]),
                    {
                        **metadata_fields_for(chunk),
                        "embedding_dim": EMBEDDING_DIMENSIONS,
                        "updated_at": now,
                    },
                )
                for chunk in metadata_queue
            ]
            for update_batch in batched(updates, self.batch_size):
                try:
                    metadata_updated += self.vector_store.update_chunk_metadata(update_batch)
                except Exception as exc:
                    message = f"Metadata update failed for {len(update_batch)} chunk(s): {_safe_error(exc)}"
                    errors.append(message)
                    logger.error(message)

        # ---- Delete stale / obsolete chunks --------------------------- #
        deleted = 0
        if stale_ids:
            try:
                deleted = int(self.vector_store.delete_ids(stale_ids) or 0)
            except Exception as exc:
                message = f"Stale chunk deletion failed for {len(stale_ids)} chunk(s): {_safe_error(exc)}"
                errors.append(message)
                logger.error(message)

        result: dict[str, Any] = {
            "new_chunks": new_chunks,
            "changed_chunks": changed_chunks,
            "embedded_chunks": embedded_written,
            "metadata_updated_chunks": metadata_updated,
            "unchanged_chunks": unchanged,
            "deleted_chunks": deleted,
            "failed_chunks": failed_chunks,
            "embedding_batches": embedding_batches,
            "errors": errors,
            "cleanup_scope": "all" if cleanup_keys is None else "sources",
        }

        if raise_on_failure and errors:
            raise IndexingError(
                f"Reconcile failed with {failed_chunks} failed chunk(s): {errors[0]}",
                summary=result,
            )
        return result

    # ------------------------------------------------------------------ #
    # Change Stream event application (source of truth = latest DB state)
    # ------------------------------------------------------------------ #
    def apply_change(self, collection: str, operation_type: str, document_id: Any) -> dict[str, Any]:
        """Bring all vector chunks affected by one source change up to date."""
        kind = COLLECTION_TO_KIND.get(collection)
        if kind is None:
            raise IndexingError(
                f"Refusing to vectorize collection {collection!r}; only {sorted(COLLECTION_TO_KIND)} are allowed"
            )
        if kind == "restaurant":
            stats = self.reconcile_restaurant(document_id)
        elif kind == "category":
            stats = self.reconcile_category(document_id)
        elif kind == "menu_item":
            stats = self.reconcile_menu_item(document_id)
        elif kind == "review":
            stats = self.reconcile_review(document_id)
        else:  # pragma: no cover - guarded by COLLECTION_TO_KIND
            raise IndexingError(f"Unsupported source kind: {kind}")
        stats["collection"] = collection
        stats["operation_type"] = operation_type
        stats["document_id"] = str(document_id)
        return stats

    def _source_reconcile(
        self,
        candidates: Sequence[Mapping[str, Any]],
        cleanup_keys: set[tuple[str, str]],
        *,
        existing_states: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return self.reconcile(
            candidates,
            cleanup_keys=cleanup_keys,
            existing_states=existing_states,
            raise_on_failure=True,
        )

    def _branch_for(self, branch_id: Any, cache: dict[str, dict[str, Any] | None]) -> dict[str, Any] | None:
        key = str(branch_id) if branch_id is not None else ""
        if key not in cache:
            cache[key] = self.source_repo.get_branch(branch_id)
        return cache[key]

    def reconcile_restaurant(self, branch_id: Any) -> dict[str, Any]:
        branch_id_str = str(branch_id)
        branch = self.source_repo.get_branch(branch_id_str)
        categories = self.source_repo.list_branch_categories(branch_id_str)
        items = self.source_repo.list_branch_items(branch_id_str)
        # Include unpublished reviews too: build_review_chunks() skips them, while
        # cleanup_keys must still cover their ids so a previously published (now
        # hidden) review chunk can never linger after a branch reconciliation.
        reviews = self.source_repo.list_branch_reviews(branch_id_str, published_only=False)

        category_by_id = {doc_id(cat): cat for cat in categories if doc_id(cat)}
        item_names_by_category: dict[str, list[str]] = {}
        for item in items:
            category_id = doc_id(item.get("category"))
            item_name = clean_text(item.get("name"))
            if category_id and item_name:
                item_names_by_category.setdefault(category_id, []).append(item_name)

        candidates: list[dict[str, Any]] = []
        cleanup_keys: set[tuple[str, str]] = {(SOURCE_TYPE_RESTAURANT, branch_id_str)}

        if branch is not None:
            candidates.extend(build_restaurant_chunks(branch))

        for category in categories:
            category_id = doc_id(category)
            if not category_id:
                continue
            cleanup_keys.add((SOURCE_TYPE_MENU_CATEGORY, category_id))
            candidates.extend(
                build_category_chunks(
                    category,
                    branch,
                    item_names_by_category.get(category_id, []),
                )
            )

        for item in items:
            item_id = doc_id(item)
            if not item_id:
                continue
            cleanup_keys.add((SOURCE_TYPE_MENU_ITEM, item_id))
            candidates.extend(
                build_menu_item_chunks(
                    item,
                    branch,
                    category_by_id.get(doc_id(item.get("category"))),
                )
            )

        for review in reviews:
            review_id = doc_id(review)
            if not review_id:
                continue
            cleanup_keys.add((SOURCE_TYPE_REVIEW, review_id))
            candidates.extend(build_review_chunks(review, branch))

        return self._source_reconcile(candidates, cleanup_keys)

    def reconcile_category(self, category_id: Any) -> dict[str, Any]:
        category_id_str = str(category_id)
        category = self.source_repo.get_category(category_id_str)
        items = self.source_repo.list_category_items(category_id_str)
        branch_cache: dict[str, dict[str, Any] | None] = {}

        candidates: list[dict[str, Any]] = []
        cleanup_keys: set[tuple[str, str]] = {(SOURCE_TYPE_MENU_CATEGORY, category_id_str)}
        category_branch = None

        if category is not None:
            category_branch = self._branch_for(category.get("branch"), branch_cache)
            item_names = [
                clean_text(item.get("name"))
                for item in items
                if clean_text(item.get("name"))
            ]
            candidates.extend(build_category_chunks(category, category_branch, item_names))

        for item in items:
            item_id = doc_id(item)
            if not item_id:
                continue
            cleanup_keys.add((SOURCE_TYPE_MENU_ITEM, item_id))
            item_branch = (
                category_branch
                if doc_id(branch_of(category_branch)) == doc_id(item.get("branch"))
                else self._branch_for(item.get("branch"), branch_cache)
            )
            candidates.extend(build_menu_item_chunks(item, item_branch, category))

        return self._source_reconcile(candidates, cleanup_keys)

    def reconcile_menu_item(self, item_id: Any) -> dict[str, Any]:
        item_id_str = str(item_id)
        existing_states = self.vector_store.load_states()
        old_category_ids = {
            str(state.get("metadata", {}).get("category_id"))
            for state in existing_states.values()
            if state.get("source_type") == SOURCE_TYPE_MENU_ITEM
            and state.get("source_id") == item_id_str
            and isinstance(state.get("metadata"), Mapping)
            and state.get("metadata", {}).get("category_id")
        }

        item = self.source_repo.get_menu_item(item_id_str)
        branch_cache: dict[str, dict[str, Any] | None] = {}
        candidates: list[dict[str, Any]] = []
        cleanup_keys: set[tuple[str, str]] = {(SOURCE_TYPE_MENU_ITEM, item_id_str)}
        category_ids = set(old_category_ids)

        if item is not None:
            item_branch = self._branch_for(item.get("branch"), branch_cache)
            category = self.source_repo.get_category(item.get("category"))
            candidates.extend(build_menu_item_chunks(item, item_branch, category))
            new_category_id = doc_id(category) or doc_id(item.get("category"))
            if new_category_id:
                category_ids.add(new_category_id)

        # Category chunks summarize their dish names: refresh any affected category.
        for category_id in category_ids:
            cleanup_keys.add((SOURCE_TYPE_MENU_CATEGORY, category_id))
            category = self.source_repo.get_category(category_id)
            if category is None:
                continue
            category_branch = self._branch_for(category.get("branch"), branch_cache)
            item_names = [
                clean_text(other.get("name"))
                for other in self.source_repo.list_category_items(category_id)
                if clean_text(other.get("name"))
            ]
            candidates.extend(build_category_chunks(category, category_branch, item_names))

        return self._source_reconcile(
            candidates,
            cleanup_keys,
            existing_states=existing_states,
        )

    def reconcile_review(self, review_id: Any) -> dict[str, Any]:
        review_id_str = str(review_id)
        review = self.source_repo.get_review(review_id_str)
        candidates: list[dict[str, Any]] = []
        if review is not None:
            branch = self.source_repo.get_branch(review.get("restaurant"))
            candidates.extend(build_review_chunks(review, branch))
        cleanup_keys = {(SOURCE_TYPE_REVIEW, review_id_str)}
        return self._source_reconcile(candidates, cleanup_keys)

    # ------------------------------------------------------------------ #
    # Embedding helpers
    # ------------------------------------------------------------------ #
    def _embed_with_retries(self, texts: Sequence[str]) -> np.ndarray:
        attempts = 0
        last_error: Exception | None = None
        while attempts <= self.embed_retries:
            attempts += 1
            try:
                vectors = self.embedder.embed_passages(
                    list(texts), batch_size=self.embedding_batch_size
                )
                return self._validate_vectors(vectors, len(texts))
            except Exception as exc:
                last_error = exc
                if attempts > self.embed_retries:
                    break
                delay = self.retry_base_seconds * (2 ** (attempts - 1))
                logger.warning(
                    "Embedding batch of %d chunk(s) failed (attempt %d/%d): %s; retrying in %.2fs",
                    len(texts),
                    attempts,
                    self.embed_retries + 1,
                    _safe_error(exc),
                    delay,
                )
                if delay > 0:
                    self._sleep(delay)
        assert last_error is not None
        raise last_error

    @staticmethod
    def _validate_vectors(vectors: Any, expected_count: int) -> np.ndarray:
        array = np.asarray(vectors, dtype=np.float64)
        if array.ndim != 2 or array.shape[0] != expected_count:
            raise EmbeddingDimensionError(
                f"Embedding batch shape mismatch: got {array.shape}, expected ({expected_count}, {EMBEDDING_DIMENSIONS})"
            )
        if array.shape[1] != EMBEDDING_DIMENSIONS:
            raise EmbeddingDimensionError(
                f"Embedding dimension mismatch: got {array.shape[1]}, expected {EMBEDDING_DIMENSIONS}"
            )
        if not np.all(np.isfinite(array)):
            raise EmbeddingDimensionError("Embedding batch contains NaN/infinite values")
        norms = np.linalg.norm(array, axis=1, keepdims=True)
        if np.any(norms <= 0):
            raise EmbeddingDimensionError("Embedding batch contains a zero vector")
        normalized = (array / norms).astype(np.float32)
        return normalized

    # ------------------------------------------------------------------ #
    # Misc helpers
    # ------------------------------------------------------------------ #
    def _safe_vector_count(self) -> int | None:
        try:
            return int(self.vector_store.count_all())
        except Exception:
            return None

    def _log_summary(self, summary: Mapping[str, Any]) -> None:
        logger.info(
            "Indexing run complete: mode=%s status=%s expected=%d embedded=%d changed=%d metadata_updated=%d "
            "unchanged=%d deleted=%d failed=%d duration=%.2fs vector_count=%s",
            summary.get("mode"),
            summary.get("status"),
            summary.get("expected_chunks", 0),
            summary.get("embedded_chunks", 0),
            summary.get("changed_chunks", 0),
            summary.get("metadata_updated_chunks", 0),
            summary.get("unchanged_chunks", 0),
            summary.get("deleted_chunks", 0),
            summary.get("failed_chunks", 0),
            float(summary.get("duration_seconds", 0.0) or 0.0),
            summary.get("vector_count_after"),
        )


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------- #
def decide_action(
    chunk: Mapping[str, Any],
    state: Mapping[str, Any] | None,
    *,
    force_reembed: bool = False,
) -> str:
    """Decide how a candidate chunk differs from its stored state.

    Returns one of: "embed", "metadata_update", "unchanged".
    """
    if force_reembed or state is None:
        return "embed"
    if state.get("content_hash") != chunk.get("content_hash"):
        return "embed"
    if state.get("embedding_model") != chunk.get("embedding_model"):
        return "embed"
    if int(state.get("embedding_dim") or 0) != EMBEDDING_DIMENSIONS:
        return "embed"
    expected = metadata_fields_for(chunk)
    for field in ("restaurant_id", "metadata", "source_updated_at"):
        if state.get(field) != expected.get(field):
            return "metadata_update"
    return "unchanged"


def branch_of(branch: Mapping[str, Any] | None) -> Any:
    return branch.get("_id") if isinstance(branch, Mapping) else None


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _safe_error(exc: BaseException) -> str:
    import re

    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"mongodb(\+srv)?://\S+", "[redacted-uri]", text)
    return text[:300]
