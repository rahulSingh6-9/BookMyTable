"""Atlas Vector Search index inspection / creation for BMT_Vector.knowledge_chunks.

Safety rules:
  - Always inspect existing search indexes before creating anything.
  - Never overwrite/recreate a mismatched index unless `recreate=True`.
  - Never silently create a second vector index when the pinned name exists
    with a different definition.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Mapping

from app.retrieval.constants import ATLAS_VECTOR_INDEX_DEFINITION, ATLAS_VECTOR_INDEX_NAME

logger = logging.getLogger(__name__)

INDEX_POLL_INTERVAL_SECONDS = 2.0
DELETE_WAIT_TIMEOUT_SECONDS = 90.0


class AtlasIndexError(RuntimeError):
    """Base error for Atlas Search index management."""


class AtlasIndexMismatchError(AtlasIndexError):
    """Existing index definition differs from the expected pinned definition."""


class AtlasIndexTimeoutError(AtlasIndexError):
    """The index did not reach the expected state in time."""


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #
def _privilege_hint(exc: BaseException) -> str:
    return (
        "Could not inspect Atlas Search indexes on the vector collection. "
        "Managing Atlas Search / Vector Search indexes requires sufficient Atlas "
        "project permissions (Project Owner, Organization Owner, or a custom role "
        "with search index permissions). You can also create the index manually "
        "in the Atlas UI (Atlas Search -> Vector Search -> Create Search Index -> "
        "JSON Editor). "
        f"Underlying error: {type(exc).__name__}: {str(exc)[:300]}"
    )


def _normalize_raw_index(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        raw = dict(item)
    else:
        document = getattr(item, "document", None)
        raw = dict(document) if isinstance(document, Mapping) else {}
    definition = raw.get("latestDefinition") or raw.get("definition") or {}
    return {
        "name": raw.get("name"),
        "type": raw.get("type") or "search",
        "status": str(raw.get("status") or "UNKNOWN").upper(),
        "queryable": raw.get("queryable"),
        "latestDefinition": definition if isinstance(definition, Mapping) else {},
    }


def inspect_search_indexes(collection) -> tuple[list[dict[str, Any]], str]:
    """List search indexes; returns (normalized indexes, method used).

    Raises AtlasIndexError with privilege guidance when the driver/server
    refuses the operation (e.g. insufficient Atlas permissions or non-Atlas
    deployment).
    """
    raw: list[Any] | None = None
    method = ""
    try:
        raw = list(collection.aggregate([{"$listSearchIndexes": {}}]))
        method = "aggregate:$listSearchIndexes"
    except Exception as aggregate_error:  # pragma: no cover - depends on server
        agg_error = aggregate_error
        try:
            listed = collection.list_search_indexes()
            raw = list(listed) if listed is not None else []
            method = "listSearchIndexes"
        except Exception as list_error:
            raise AtlasIndexError(
                _privilege_hint(list_error) + f" (aggregate fallback error: {agg_error})"
            ) from list_error

    normalized = [_normalize_raw_index(item) for item in (raw or [])]
    normalized = [entry for entry in normalized if entry.get("name")]
    return normalized, method


# --------------------------------------------------------------------------- #
# Definition comparison
# --------------------------------------------------------------------------- #
def _canonical_fields(fields: Any) -> list[str]:
    if not isinstance(fields, (list, tuple)):
        return []
    canonical = [
        json.dumps(field, sort_keys=True, default=str)
        for field in fields
        if isinstance(field, Mapping)
    ]
    canonical.sort()
    return canonical


def desired_definition() -> dict[str, Any]:
    return dict(ATLAS_VECTOR_INDEX_DEFINITION["definition"])


def definition_matches(existing: Mapping[str, Any], expected: Mapping[str, Any] | None = None) -> bool:
    """True when an inspected index has the pinned type and field definition."""
    expected = expected or desired_definition()
    if existing.get("type") != ATLAS_VECTOR_INDEX_DEFINITION["type"]:
        return False
    existing_def = existing.get("latestDefinition") or {}
    existing_fields = _canonical_fields(existing_def.get("fields"))
    expected_fields = _canonical_fields(expected.get("fields"))
    return bool(existing_fields) and existing_fields == expected_fields


def summarize_definition(definition: Mapping[str, Any]) -> dict[str, Any]:
    fields = []
    for field in definition.get("fields") or []:
        if isinstance(field, Mapping):
            fields.append(dict(field))
    return {"fields": fields}


# --------------------------------------------------------------------------- #
# Create / drop adapters
# --------------------------------------------------------------------------- #
def _create_search_index(collection, model: Mapping[str, Any]):
    create_many = getattr(collection, "create_search_indexes", None)
    if callable(create_many):
        try:
            return create_many([dict(model)])
        except TypeError:
            pass
    return collection.create_search_index(dict(model))


def _drop_search_index(collection, name: str):
    return collection.drop_search_index(name)


# --------------------------------------------------------------------------- #
# Waiting helpers
# --------------------------------------------------------------------------- #
def wait_for_index_ready(
    collection,
    name: str,
    *,
    timeout_seconds: float = 180.0,
    poll_interval: float = INDEX_POLL_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    inspect: Callable[[Any], tuple[list[dict[str, Any]], str]] = inspect_search_indexes,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    last_entry: dict[str, Any] | None = None
    last_error: str | None = None
    while True:
        try:
            indexes, _ = inspect(collection)
            last_error = None
            last_entry = next((entry for entry in indexes if entry["name"] == name), None)
            if last_entry is not None:
                status = last_entry["status"]
                if status == "READY":
                    return last_entry
                if status in ("FAILED", "DOES_NOT_EXIST"):
                    raise AtlasIndexError(
                        f"Atlas vector index {name!r} entered status {status}: "
                        f"{json.dumps(last_entry.get('latestDefinition') or {}, default=str)[:400]}"
                    )
        except AtlasIndexError:
            raise
        except Exception as exc:  # transient polling error
            last_error = f"{type(exc).__name__}: {str(exc)[:200]}"

        if time.monotonic() >= deadline:
            status = last_entry["status"] if last_entry else "NOT_FOUND"
            raise AtlasIndexTimeoutError(
                f"Atlas vector index {name!r} did not become READY within "
                f"{timeout_seconds:.0f}s (last status: {status}"
                + (f", last error: {last_error}" if last_error else "")
                + "). Check the Atlas UI; index builds are asynchronous."
            )
        sleep(poll_interval)


def _wait_until_index_absent(
    collection,
    name: str,
    *,
    timeout_seconds: float = DELETE_WAIT_TIMEOUT_SECONDS,
    poll_interval: float = INDEX_POLL_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    inspect: Callable[[Any], tuple[list[dict[str, Any]], str]] = inspect_search_indexes,
) -> None:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        indexes, _ = inspect(collection)
        entry = next((item for item in indexes if item["name"] == name), None)
        if entry is None or entry["status"] == "DOES_NOT_EXIST":
            return
        if time.monotonic() >= deadline:
            raise AtlasIndexTimeoutError(
                f"Timed out waiting for Atlas vector index {name!r} to be deleted "
                f"(last status: {entry['status']}). Re-run the command once deletion finishes."
            )
        sleep(poll_interval)


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #
def ensure_vector_search_index(
    collection,
    *,
    recreate: bool = False,
    wait_ready: bool = True,
    timeout_seconds: float = 180.0,
    poll_interval: float = INDEX_POLL_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    inspect: Callable[[Any], tuple[list[dict[str, Any]], str]] = inspect_search_indexes,
) -> dict[str, Any]:
    """Inspect, then create/recreate if needed, the pinned vector search index."""
    target_name = ATLAS_VECTOR_INDEX_DEFINITION["name"]
    expected_def = desired_definition()

    indexes, method = inspect(collection)
    report: dict[str, Any] = {
        "index_name": target_name,
        "inspection_method": method,
        "existing_indexes_before": [
            {"name": entry["name"], "type": entry["type"], "status": entry["status"]}
            for entry in indexes
        ],
        "action": None,
        "created": False,
        "dropped": False,
        "recreated": False,
        "status": None,
        "queryable": None,
        "definition": summarize_definition(expected_def),
    }

    same_name = next((entry for entry in indexes if entry["name"] == target_name), None)
    matches = definition_matches(same_name, expected_def) if same_name else False

    if same_name is not None and matches and not recreate:
        report["action"] = "unchanged"
        report["status"] = same_name["status"]
        report["queryable"] = same_name.get("queryable")
        entry = same_name
    else:
        if same_name is not None:
            if not recreate and not matches:
                raise AtlasIndexMismatchError(
                    f"Atlas search index {target_name!r} already exists with a different "
                    "definition than the pinned 384-dimension cosine vector index. "
                    "Refusing to modify it automatically. Re-run with --recreate to drop "
                    f"and rebuild it.\nExisting  : {json.dumps(same_name.get('latestDefinition') or {}, default=str)}\n"
                    f"Expected  : {json.dumps(expected_def, default=str)}"
                )
            logger.info("Dropping existing Atlas search index %s (recreate requested)", target_name)
            _drop_search_index(collection, target_name)
            report["dropped"] = True
            _wait_until_index_absent(
                collection,
                target_name,
                poll_interval=poll_interval,
                sleep=sleep,
                inspect=inspect,
            )

        logger.info("Creating Atlas vector search index %s", target_name)
        try:
            _create_search_index(collection, ATLAS_VECTOR_INDEX_DEFINITION)
        except Exception as exc:
            raise AtlasIndexError(
                "Failed to create the Atlas vector search index. "
                + _privilege_hint(exc)
            ) from exc
        report["created"] = True
        report["recreated"] = bool(report["dropped"])
        report["action"] = "recreated" if report["dropped"] else "created"
        entry = {"name": target_name, "status": "PENDING", "queryable": False}
        report["status"] = entry["status"]

    already_ready = report["action"] == "unchanged" and report["status"] == "READY"
    if already_ready:
        report["observed_definition_matches"] = definition_matches(same_name, expected_def)
    elif wait_ready:
        if report["action"] == "unchanged":
            # We just observed a non-READY index; wait one interval before
            # polling again instead of re-inspecting immediately.
            sleep(poll_interval)
        final_entry = wait_for_index_ready(
            collection,
            target_name,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
            sleep=sleep,
            inspect=inspect,
        )
        report["status"] = final_entry["status"]
        report["queryable"] = final_entry.get("queryable")
        report["observed_definition_matches"] = definition_matches(final_entry, expected_def)

    return report


def atlas_index_overview(
    collection,
    *,
    inspect: Callable[[Any], tuple[list[dict[str, Any]], str]] = inspect_search_indexes,
) -> dict[str, Any]:
    """Compact, read-only summary used by status endpoints/CLI."""
    target_name = ATLAS_VECTOR_INDEX_NAME
    indexes, method = inspect(collection)
    entry = next((item for item in indexes if item["name"] == target_name), None)
    result: dict[str, Any] = {
        "name": target_name,
        "present": entry is not None,
        "status": entry["status"] if entry else "MISSING",
        "queryable": entry.get("queryable") if entry else None,
        "inspection_method": method,
        "other_search_indexes": [
            {"name": item["name"], "type": item["type"], "status": item["status"]}
            for item in indexes
            if item["name"] != target_name
        ],
    }
    if entry is not None:
        result["definition_matches"] = definition_matches(entry)
    return result
