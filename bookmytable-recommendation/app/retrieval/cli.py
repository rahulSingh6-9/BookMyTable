"""Command line entry point for the BookMyTable vector pipeline.

Usage (run from the `bookmytable-recommendation` project root):

    python -m app.retrieval.cli index [--force]
    python -m app.retrieval.cli sync [--force]
    python -m app.retrieval.cli worker
    python -m app.retrieval.cli status [--no-atlas-index]
    python -m app.retrieval.cli search "cozy italian place in mumbai" [filters...]
    python -m app.retrieval.cli atlas-index [--recreate] [--no-wait] [--timeout 180]
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Sequence

from app.core.config import ConfigurationError, configure_logging, load_settings
from app.core.database import create_mongo_client, get_app_db, get_vector_db
from app.retrieval.atlas_index import AtlasIndexError, ensure_vector_search_index
from app.retrieval.change_stream import ChangeStreamWorker, ChangeStreamWorkerError
from app.retrieval.checkpoint import CheckpointStore
from app.retrieval.constants import SOURCE_TYPES
from app.retrieval.embeddings import get_embedding_service
from app.retrieval.indexer import IndexingPipeline
from app.retrieval.retriever import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SemanticSearchService,
    SemanticSearchUnavailable,
)
from app.data.repositories.source_repository import SourceRepository
from app.retrieval.status_service import StatusService
from app.retrieval.vector_store import VectorStore


def _print_json(payload: Any) -> None:
    text = json.dumps(payload, indent=2, default=str, ensure_ascii=False)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        # Windows consoles/redirects may use cp1252; fall back to escaped JSON
        # so non-ASCII menu names / emoji never crash the CLI.
        text = json.dumps(payload, indent=2, default=str, ensure_ascii=True)
    print(text)


def _build_components(settings):
    """Create client, DB handles and shared stores for one CLI invocation."""
    client = create_mongo_client(settings)
    app_db = get_app_db(client, settings)
    vector_db = get_vector_db(client, settings)
    vector_store = VectorStore(vector_db, settings.vector_collection_name)
    checkpoint_store = CheckpointStore(
        vector_db,
        settings.checkpoint_collection_name,
        settings.checkpoint_id,
    )
    source_repo = SourceRepository(app_db)
    return client, app_db, vector_db, vector_store, checkpoint_store, source_repo


def _build_pipeline(settings, vector_store, checkpoint_store, source_repo) -> IndexingPipeline:
    return IndexingPipeline(
        source_repo,
        vector_store,
        get_embedding_service(),
        checkpoint_store,
        batch_size=settings.batch_size,
        embedding_batch_size=settings.embedding_batch_size,
    )


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def command_index(args) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    client, _app_db, _vector_db, vector_store, checkpoint_store, source_repo = _build_components(settings)
    try:
        vector_store.ensure_schema()
        pipeline = _build_pipeline(settings, vector_store, checkpoint_store, source_repo)
        summary = pipeline.run_full_index(force_reembed=bool(args.force))
        _print_json(summary)
        return 0 if summary.get("status") == "success" else 1
    finally:
        client.close()


def command_sync(args) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    client, _app_db, _vector_db, vector_store, checkpoint_store, source_repo = _build_components(settings)
    try:
        vector_store.ensure_schema()
        pipeline = _build_pipeline(settings, vector_store, checkpoint_store, source_repo)
        summary = pipeline.run_incremental_sync(force_reembed=bool(args.force))
        _print_json(summary)
        return 0 if summary.get("status") == "success" else 1
    finally:
        client.close()


def command_worker(args) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    client, app_db, _vector_db, vector_store, checkpoint_store, source_repo = _build_components(settings)
    try:
        vector_store.ensure_schema()
        pipeline = _build_pipeline(settings, vector_store, checkpoint_store, source_repo)
        worker = ChangeStreamWorker(
            source_repo=source_repo,
            pipeline=pipeline,
            checkpoint_store=checkpoint_store,
            settings=settings,
            app_db=app_db,
            install_signal_handlers=True,
        )
        try:
            stats = worker.run()
        except KeyboardInterrupt:
            stats = worker.stats
        _print_json(stats)
        return 0
    except ChangeStreamWorkerError as exc:
        print(f"Change stream worker stopped with an error: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


def command_status(args) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    client, _app_db, _vector_db, vector_store, checkpoint_store, _source_repo = _build_components(settings)
    try:
        service = StatusService(
            vector_store,
            checkpoint_store,
            vector_db_name=settings.vector_db_name,
            embedding_model=settings.embedding_model,
            embedding_dimensions=settings.embedding_dimensions,
        )
        status = service.get_status(include_atlas_index=not bool(args.no_atlas_index))
        _print_json(status)
        return 0
    finally:
        client.close()


def command_search(args) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    client, _app_db, _vector_db, vector_store, _checkpoint_store, _source_repo = _build_components(settings)
    try:
        service = SemanticSearchService(vector_store, get_embedding_service())
        results = service.search(
            args.query,
            limit=int(args.limit),
            restaurant_id=args.restaurant_id,
            source_type=args.source_type,
            city=args.city,
            cuisine=args.cuisine,
            active_only=not bool(args.include_inactive),
            num_candidates=args.num_candidates,
            min_score=args.min_score,
        )
        _print_json({"query": args.query, "count": len(results), "results": results})
        return 0
    except ValueError as exc:
        print(f"Invalid search request: {exc}", file=sys.stderr)
        return 2
    except SemanticSearchUnavailable as exc:
        print(f"Semantic search unavailable: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


def command_atlas_index(args) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    client, _app_db, _vector_db, vector_store, _checkpoint_store, _source_repo = _build_components(settings)
    try:
        report = ensure_vector_search_index(
            vector_store.collection,
            recreate=bool(args.recreate),
            wait_ready=not bool(args.no_wait),
            timeout_seconds=float(args.timeout),
        )
        _print_json(report)
        if report.get("action") == "unchanged" and report.get("status") not in (None, "READY") and not args.no_wait:
            return 1
        return 0
    except AtlasIndexError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        client.close()


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.retrieval.cli",
        description="BookMyTable vector pipeline (BMT_Vector.knowledge_chunks, intfloat/multilingual-e5-small).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    index_parser = subparsers.add_parser(
        "index",
        help="Full reconcile: embed new/changed chunks, update metadata, remove obsolete chunks (skips unchanged).",
    )
    index_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-embed every chunk even if content_hash is unchanged.",
    )
    index_parser.set_defaults(func=command_index)

    sync_parser = subparsers.add_parser(
        "sync",
        help="Incremental reconciliation (same diff logic as index; recorded separately in status).",
    )
    sync_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-embed every chunk even if content_hash is unchanged.",
    )
    sync_parser.set_defaults(func=command_sync)

    worker_parser = subparsers.add_parser(
        "worker",
        help="Run the Change Stream worker (foreground; stops gracefully on SIGINT/SIGTERM).",
    )
    worker_parser.set_defaults(func=command_worker)

    status_parser = subparsers.add_parser(
        "status",
        help="Show vector counts, last run summaries, worker heartbeat and Atlas index state.",
    )
    status_parser.add_argument(
        "--no-atlas-index",
        action="store_true",
        help="Skip Atlas Search index inspection (useful without search-index permissions).",
    )
    status_parser.set_defaults(func=command_status)

    search_parser = subparsers.add_parser(
        "search",
        help="Run a semantic search query (embeds with the E5 `query: ` prefix).",
    )
    search_parser.add_argument("query", help="Natural-language search query.")
    search_parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"Max results (1-{MAX_LIMIT}).")
    search_parser.add_argument("--restaurant-id", default=None, help="Restrict to one restaurant/branch id.")
    search_parser.add_argument(
        "--source-type",
        default=None,
        help=f"Restrict to one source type: {', '.join(SOURCE_TYPES)}.",
    )
    search_parser.add_argument("--city", default=None, help="Restrict to a city.")
    search_parser.add_argument("--cuisine", default=None, help="Restrict to a cuisine.")
    search_parser.add_argument(
        "--include-inactive",
        action="store_true",
        help="Include content marked metadata.is_active=false (default: active only).",
    )
    search_parser.add_argument("--num-candidates", type=int, default=None, help="Atlas numCandidates (>= limit).")
    search_parser.add_argument("--min-score", type=float, default=None, help="Minimum Atlas vectorSearchScore (0..1).")
    search_parser.set_defaults(func=command_search)

    atlas_parser = subparsers.add_parser(
        "atlas-index",
        help="Inspect existing Atlas Search indexes, then create the pinned vector search index if needed.",
    )
    atlas_parser.add_argument(
        "--recreate",
        action="store_true",
        help="Drop and rebuild the index even if it already exists (use only when the definition is wrong).",
    )
    atlas_parser.add_argument(
        "--no-wait",
        action="store_true",
        help="Return right after creating the index without waiting for READY.",
    )
    atlas_parser.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="Seconds to wait for the index to become READY (default: 180).",
    )
    atlas_parser.set_defaults(func=command_atlas_index)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ConfigurationError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
