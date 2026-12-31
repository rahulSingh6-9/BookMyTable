"""Durable checkpoints and status documents (`BMT_Vector.indexer_checkpoints`).

Documents stored in this collection (all inside the vector database):
  - `change_stream`       : resume token + last processed event metadata
  - `last_full_index`     : summary of the most recent full indexing run
  - `last_incremental_sync`: summary of the most recent reconcile/initial sync
  - `worker_status`       : heartbeat + state of the Change Stream worker
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Mapping

from app.retrieval.document_processing import to_iso
from app.retrieval.constants import (
    CHECKPOINT_CHANGE_STREAM_ID,
    CHECKPOINT_COLLECTION_NAME,
    STATUS_LAST_FULL_INDEX_ID,
    STATUS_LAST_INCREMENTAL_SYNC_ID,
    STATUS_WORKER_ID,
)

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def serialize_document(doc: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Make a checkpoint document JSON-friendly (datetimes -> ISO strings)."""
    if doc is None:
        return None
    result: dict[str, Any] = {}
    for key, value in doc.items():
        if isinstance(value, datetime):
            result[key] = to_iso(value)
        elif isinstance(value, Mapping):
            result[key] = serialize_document(value)
        elif isinstance(value, (list, tuple)):
            result[key] = [
                to_iso(item) if isinstance(item, datetime) else item for item in value
            ]
        else:
            result[key] = value
    return result


class CheckpointStore:
    """Small, defensive wrapper for checkpoint/status documents."""

    def __init__(
        self,
        vector_db,
        collection_name: str = CHECKPOINT_COLLECTION_NAME,
        checkpoint_id: str = CHECKPOINT_CHANGE_STREAM_ID,
    ) -> None:
        self._db = vector_db
        self.collection_name = collection_name
        self.collection = vector_db[collection_name]
        self.checkpoint_id = checkpoint_id

    # ------------------------------------------------------------------ #
    # Change stream resume token
    # ------------------------------------------------------------------ #
    def get_checkpoint_document(self) -> dict[str, Any] | None:
        return self.collection.find_one({"_id": self.checkpoint_id})

    def get_resume_token(self) -> Any | None:
        doc = self.collection.find_one({"_id": self.checkpoint_id}, {"resume_token": 1})
        if not doc:
            return None
        return doc.get("resume_token")

    def save_resume_token(
        self,
        token: Any,
        *,
        event: Mapping[str, Any] | None = None,
        now: datetime | None = None,
        skipped: bool = False,
    ) -> None:
        """Persist the resume token. Call ONLY after vector work succeeded."""
        if token is None:
            raise ValueError("refusing to store an empty resume token")
        timestamp = now or utcnow()
        previous_event: dict[str, Any] = {}
        if not event:
            # Keep the last known collection/operation/document details when
            # only the skipped flag is being advanced.
            existing = self.collection.find_one({"_id": self.checkpoint_id}) or {}
            previous = existing.get("last_event")
            if isinstance(previous, Mapping):
                previous_event = {key: value for key, value in previous.items() if key != "skipped"}
        event_summary = {**previous_event, **dict(event or {})}
        event_summary["skipped"] = bool(skipped)
        update = {
            "$set": {
                "kind": "change_stream_checkpoint",
                "resume_token": token,
                "updated_at": timestamp,
                "last_event_at": timestamp,
                "last_event": event_summary,
                "last_event_skipped": bool(skipped),
            },
            "$inc": {"events_processed": 1},
            "$setOnInsert": {"created_at": timestamp},
        }
        self.collection.update_one({"_id": self.checkpoint_id}, update, upsert=True)

    def clear_resume_token(self, *, reason: str = "", now: datetime | None = None) -> None:
        """Forget the resume token (e.g. token expired) so the next open starts fresh."""
        timestamp = now or utcnow()
        update = {
            "$set": {
                "kind": "change_stream_checkpoint",
                "updated_at": timestamp,
                "cleared_at": timestamp,
                "cleared_reason": str(reason)[:200],
            },
            "$unset": {"resume_token": ""},
            "$setOnInsert": {"created_at": timestamp},
        }
        self.collection.update_one({"_id": self.checkpoint_id}, update, upsert=True)

    def get_checkpoint_info(self) -> dict[str, Any]:
        """Sanitized checkpoint info for status endpoints (never the raw token)."""
        doc = self.get_checkpoint_document()
        if not doc:
            return {"resume_token_saved": False}
        info = {
            "resume_token_saved": doc.get("resume_token") is not None,
            "events_processed": int(doc.get("events_processed", 0) or 0),
            "created_at": doc.get("created_at"),
            "updated_at": doc.get("updated_at"),
            "last_event_at": doc.get("last_event_at"),
            "last_event": doc.get("last_event"),
            "cleared_at": doc.get("cleared_at"),
            "cleared_reason": doc.get("cleared_reason"),
        }
        return serialize_document(info) or {"resume_token_saved": False}

    # ------------------------------------------------------------------ #
    # Run summaries
    # ------------------------------------------------------------------ #
    def save_run_summary(self, key: str, summary: Mapping[str, Any]) -> None:
        if key not in (STATUS_LAST_FULL_INDEX_ID, STATUS_LAST_INCREMENTAL_SYNC_ID):
            raise ValueError(f"unsupported run summary key: {key!r}")
        doc = dict(summary)
        doc["_id"] = key
        doc["kind"] = "run_summary"
        doc["updated_at"] = summary.get("finished_at") or to_iso(utcnow())
        self.collection.replace_one({"_id": key}, doc, upsert=True)

    def get_run_summary(self, key: str) -> dict[str, Any] | None:
        return serialize_document(self.collection.find_one({"_id": key}))

    # ------------------------------------------------------------------ #
    # Worker status / heartbeat
    # ------------------------------------------------------------------ #
    def set_worker_status(self, *, now: datetime | None = None, **fields: Any) -> None:
        timestamp = now or utcnow()
        update_fields = dict(fields)
        update_fields["heartbeat_at"] = timestamp
        update_fields["kind"] = "worker_status"
        update = {
            "$set": update_fields,
            "$setOnInsert": {"started_at": timestamp},
        }
        self.collection.update_one({"_id": STATUS_WORKER_ID}, update, upsert=True)

    def get_worker_status(self) -> dict[str, Any] | None:
        doc = self.collection.find_one({"_id": STATUS_WORKER_ID})
        if not doc:
            return None
        return serialize_document(doc)
