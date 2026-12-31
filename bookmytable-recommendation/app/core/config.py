"""Canonical configuration for the BookMyTable vector pipeline and search API.

Reuses the existing `.env` file in the recommendation project root, which
contains only `MONGO_URI` (never logged or overwritten). All other settings
are optional environment variables with safe defaults.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from app.retrieval.constants import (

    APP_DB_NAME,
    CHECKPOINT_CHANGE_STREAM_ID,
    CHECKPOINT_COLLECTION_NAME,
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL_NAME,
    VECTOR_COLLECTION_NAME,
    VECTOR_DB_NAME,
)

from app.core.logging import configure_logging, get_logger

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ConfigurationError(RuntimeError):
    """Raised when required configuration (e.g. MONGO_URI) is missing."""


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ConfigurationError(f"{name} must be >= {minimum}")
    return value


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number") from exc
    if value < minimum:
        raise ConfigurationError(f"{name} must be >= {minimum}")
    return value


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return tuple(part.strip() for part in str(raw).split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    # Connection (secret; repr is suppressed by masking below)
    mongo_uri: str

    # Databases / collections
    app_db_name: str = APP_DB_NAME
    vector_db_name: str = VECTOR_DB_NAME
    vector_collection_name: str = VECTOR_COLLECTION_NAME
    checkpoint_collection_name: str = CHECKPOINT_COLLECTION_NAME

    # Embedding (pinned model + dimensions; not env-overridable)
    embedding_model: str = EMBEDDING_MODEL_NAME
    embedding_dimensions: int = EMBEDDING_DIMENSIONS

    # Indexing / performance
    batch_size: int = 32
    embedding_batch_size: int = 32
    log_level: str = "INFO"

    # Change stream worker
    checkpoint_id: str = CHECKPOINT_CHANGE_STREAM_ID
    change_stream_max_retries: int = 5
    change_stream_retry_base_seconds: float = 2.0
    change_stream_max_await_ms: int = 1000

    # FastAPI service
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    api_cors_origins: tuple[str, ...] = ("http://localhost:8080", "http://localhost:5173")

    # Mongo timeouts
    mongo_timeout_ms: int = 15000

    def __repr__(self) -> str:  # never leak MONGO_URI through logs/tracebacks
        return (
            "Settings("
            f"app_db_name={self.app_db_name!r}, vector_db_name={self.vector_db_name!r}, "
            f"vector_collection_name={self.vector_collection_name!r}, "
            f"embedding_model={self.embedding_model!r}, "
            f"embedding_dimensions={self.embedding_dimensions}, "
            f"batch_size={self.batch_size}, log_level={self.log_level!r})"
        )

    __str__ = __repr__


def load_settings(env_file: str | os.PathLike[str] | None = None) -> Settings:
    """Load settings from environment (.env is read, never written)."""
    dotenv_path = Path(env_file) if env_file is not None else PROJECT_ROOT / ".env"
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)

    mongo_uri = (os.getenv("MONGO_URI") or "").strip()
    if not mongo_uri:
        raise ConfigurationError(
            "MONGO_URI is not configured. Add it to the recommendation project's .env file "
            "(reuse the existing BookMyTable MongoDB connection string)."
        )

    log_level = (os.getenv("INDEX_LOG_LEVEL") or "INFO").strip().upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        log_level = "INFO"

    app_db_name = (os.getenv("VECTOR_APP_DB_NAME") or APP_DB_NAME).strip() or APP_DB_NAME
    if app_db_name == VECTOR_DB_NAME:
        raise ConfigurationError(
            "VECTOR_APP_DB_NAME must point to the application database, not the vector database"
        )

    return Settings(
        mongo_uri=mongo_uri,
        app_db_name=app_db_name,
        vector_db_name=VECTOR_DB_NAME,
        vector_collection_name=VECTOR_COLLECTION_NAME,
        checkpoint_collection_name=CHECKPOINT_COLLECTION_NAME,
        batch_size=_env_int("INDEX_BATCH_SIZE", 32),
        embedding_batch_size=_env_int("EMBEDDING_BATCH_SIZE", 32),
        log_level=log_level,
        checkpoint_id=(os.getenv("CHANGE_STREAM_CHECKPOINT_ID") or CHECKPOINT_CHANGE_STREAM_ID).strip()
        or CHECKPOINT_CHANGE_STREAM_ID,
        change_stream_max_retries=_env_int("CHANGE_STREAM_MAX_RETRIES", 5, minimum=0),
        change_stream_retry_base_seconds=_env_float("CHANGE_STREAM_RETRY_BASE_SECONDS", 2.0),
        change_stream_max_await_ms=_env_int("CHANGE_STREAM_MAX_AWAIT_MS", 1000, minimum=100),
        api_host=(os.getenv("SEARCH_API_HOST") or "127.0.0.1").strip(),
        api_port=_env_int("SEARCH_API_PORT", 8000),
        api_cors_origins=_env_list(
            "SEARCH_API_CORS_ORIGINS",
            ("http://localhost:8080", "http://localhost:5173"),
        ),
        mongo_timeout_ms=_env_int("MONGO_TIMEOUT_MS", 15000, minimum=1000),
    )



# --------------------------------------------------------------------------- #
# AI Restaurant Discovery settings (merged from legacy ai.config)
# --------------------------------------------------------------------------- #
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


class AIConfigurationError(ValueError):
    pass


def _ai_env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _ai_env_int(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise AIConfigurationError(f"{name} must be an integer") from exc
    if value < minimum:
        raise AIConfigurationError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise AIConfigurationError(f"{name} must be <= {maximum}")
    return value


def _ai_env_float(name: str, default: float, minimum: float = 0.0, maximum: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except ValueError as exc:
        raise AIConfigurationError(f"{name} must be a number") from exc
    if value < minimum:
        raise AIConfigurationError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise AIConfigurationError(f"{name} must be <= {maximum}")
    return value


@dataclass(frozen=True)
class AISettings:
    # Secrets (excluded from repr/str)
    mongo_uri: str = field(repr=False, default="")
    gemini_api_key: str = field(repr=False, default="")
    gemini_key_source: str | None = None
    internal_secret: str = field(repr=False, default="")

    # Reused vector / Mongo contract
    app_db_name: str = "bookmytable"
    vector_db_name: str = "BMT_Vector"
    vector_collection_name: str = "knowledge_chunks"
    vector_index_name: str = "knowledge_chunks_vector_index"
    embedding_model: str = "intfloat/multilingual-e5-small"
    embedding_dimensions: int = 384
    mongo_timeout_ms: int = 15000

    # Gemini
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_timeout_seconds: float = 30.0
    gemini_max_retries: int = 1
    gemini_max_output_tokens: int = 1400
    gemini_thinking_budget: int | None = None

    # Node backend / availability bridge
    node_backend_url: str = "http://127.0.0.1:5000"
    node_backend_timeout_seconds: float = 8.0

    # LangGraph persistence
    checkpoint_collection: str = "ai_checkpoints"
    checkpoint_writes_collection: str = "ai_checkpoint_writes"
    conversation_collection: str = "ai_conversations"
    conversation_retention_days: int = 30

    # Retrieval / ranking controls
    rag_enabled: bool = True
    rag_limit: int = 5
    rag_min_score: float = 0.80
    rag_num_candidates: int = 60
    catalog_limit: int = 40
    max_recommendations: int = 5
    history_max_messages: int = 24
    context_messages_sent: int = 6
    max_message_chars: int = 2000
    max_knowledge_chars: int = 3200

    # Abuse protection (Node also rate-limits)
    service_rate_limit_per_minute: int = 60

    log_level: str = "INFO"

    def safe_summary(self) -> dict:
        """Non-secret configuration summary safe for health endpoints/logs."""
        return {
            "app_db_name": self.app_db_name,
            "vector_db_name": self.vector_db_name,
            "vector_collection_name": self.vector_collection_name,
            "vector_index_name": self.vector_index_name,
            "embedding_model": self.embedding_model,
            "embedding_dimensions": self.embedding_dimensions,
            "gemini_model": self.gemini_model,
            "gemini_configured": bool(self.gemini_api_key),
            "gemini_key_source": self.gemini_key_source,
            "gemini_timeout_seconds": self.gemini_timeout_seconds,
            "gemini_max_retries": self.gemini_max_retries,
            "internal_secret_configured": bool(self.internal_secret),
            "node_backend_configured": bool(self.node_backend_url),
            "rag_enabled": self.rag_enabled,
            "rag_limit": self.rag_limit,
            "rag_min_score": self.rag_min_score,
            "max_recommendations": self.max_recommendations,
            "conversation_retention_days": self.conversation_retention_days,
            "checkpoint_collection": self.checkpoint_collection,
            "checkpoint_writes_collection": self.checkpoint_writes_collection,
            "conversation_collection": self.conversation_collection,
        }

    def __repr__(self) -> str:  # never expose secrets
        return f"AISettings({self.safe_summary()!r})"

    __str__ = __repr__


def _base_from_app_settings(base: Settings) -> dict:
    return {
        "mongo_uri": base.mongo_uri,
        "app_db_name": base.app_db_name,
        "vector_db_name": base.vector_db_name,
        "vector_collection_name": base.vector_collection_name,
        "embedding_model": base.embedding_model,
        "embedding_dimensions": base.embedding_dimensions,
        "mongo_timeout_ms": base.mongo_timeout_ms,
        "rag_enabled": base.rag_enabled if hasattr(base, "rag_enabled") else True,
        "rag_limit": base.ai_rag_limit if hasattr(base, "ai_rag_limit") else 5,
        "rag_min_score": base.ai_rag_min_score if hasattr(base, "ai_rag_min_score") else 0.80,
        "rag_num_candidates": base.ai_rag_num_candidates if hasattr(base, "ai_rag_num_candidates") else 60,
        "max_recommendations": base.ai_max_recommendations if hasattr(base, "ai_max_recommendations") else 5,
        "catalog_limit": base.ai_catalog_limit if hasattr(base, "ai_catalog_limit") else 40,
        "conversation_retention_days": base.ai_conversation_retention_days if hasattr(base, "ai_conversation_retention_days") else 30,
        "checkpoint_collection": base.ai_checkpoint_collection if hasattr(base, "ai_checkpoint_collection") else "ai_checkpoints",
        "checkpoint_writes_collection": base.ai_checkpoint_writes_collection if hasattr(base, "ai_checkpoint_writes_collection") else "ai_checkpoint_writes",
        "conversation_collection": base.ai_conversation_collection if hasattr(base, "ai_conversation_collection") else "ai_conversations",
        "gemini_model": base.ai_gemini_model if hasattr(base, "ai_gemini_model") else DEFAULT_GEMINI_MODEL,
        "gemini_timeout_seconds": base.ai_gemini_timeout_seconds if hasattr(base, "ai_gemini_timeout_seconds") else 30.0,
        "gemini_max_retries": base.ai_gemini_max_retries if hasattr(base, "ai_gemini_max_retries") else 1,
        "gemini_max_output_tokens": base.ai_gemini_max_output_tokens if hasattr(base, "ai_gemini_max_output_tokens") else 1400,
        "gemini_thinking_budget": base.ai_gemini_thinking_budget if hasattr(base, "ai_gemini_thinking_budget") else None,
        "internal_secret": base.ai_internal_secret if hasattr(base, "ai_internal_secret") else "",
        "node_backend_url": base.ai_node_backend_url if hasattr(base, "ai_node_backend_url") else "http://127.0.0.1:5000",
        "node_backend_timeout_seconds": base.ai_node_backend_timeout_seconds if hasattr(base, "ai_node_backend_timeout_seconds") else 8.0,
        "history_max_messages": base.ai_history_max_messages if hasattr(base, "ai_history_max_messages") else 24,
        "context_messages_sent": base.ai_context_messages_sent if hasattr(base, "ai_context_messages_sent") else 6,
        "max_message_chars": base.ai_max_message_chars if hasattr(base, "ai_max_message_chars") else 2000,
        "max_knowledge_chars": base.ai_max_knowledge_chars if hasattr(base, "ai_max_knowledge_chars") else 3200,
        "service_rate_limit_per_minute": base.ai_service_rate_limit_per_minute if hasattr(base, "ai_service_rate_limit_per_minute") else 60,
        "log_level": base.log_level if hasattr(base, "log_level") else "INFO",
    }


def load_ai_settings(env_file: str | os.PathLike[str] | None = None) -> AISettings:
    """Load AI settings by reusing the existing application settings loader."""
    if env_file is not None:
        # load_settings loads the default .env; additionally read an explicit file
        from dotenv import load_dotenv

        path = Path(env_file)
        if not path.exists():
            raise AIConfigurationError(f"Environment file not found: {path}")
        load_dotenv(dotenv_path=path, override=False)

    base = load_settings(env_file) if env_file is not None else load_settings()
    defaults = _base_from_app_settings(base)

    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    key_source = "GEMINI_API_KEY" if gemini_key else None
    if not gemini_key:
        gemini_key = (os.getenv("GOOGLE_API_KEY") or "").strip()
        key_source = "GOOGLE_API_KEY" if gemini_key else None

    def override(name: str, current, cast=None):
        raw = os.getenv(name)
        if raw is None or str(raw).strip() == "":
            return current
        if cast is None:
            return str(raw).strip()
        return cast(name, current)

    app_db_name = (os.getenv("AI_APP_DB_NAME") or defaults["app_db_name"]).strip() or defaults["app_db_name"]
    if app_db_name == "BMT_Vector":
        raise AIConfigurationError("AI_APP_DB_NAME must point to the application database, not the vector database")

    thinking_raw = os.getenv("AI_GEMINI_THINKING_BUDGET")
    thinking_budget: int | None = None
    if thinking_raw is not None and str(thinking_raw).strip() != "":
        try:
            thinking_budget = int(str(thinking_raw).strip())
        except ValueError as exc:
            raise AIConfigurationError("AI_GEMINI_THINKING_BUDGET must be an integer") from exc
        if thinking_budget < 0:
            raise AIConfigurationError("AI_GEMINI_THINKING_BUDGET must be >= 0")

    log_level = (os.getenv("AI_LOG_LEVEL") or defaults["log_level"] or "INFO").strip().upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        log_level = "INFO"

    return AISettings(
        mongo_uri=defaults["mongo_uri"],
        gemini_api_key=gemini_key,
        gemini_key_source=key_source,
        internal_secret=(os.getenv("AI_INTERNAL_SECRET") or defaults["internal_secret"] or "").strip(),
        app_db_name=app_db_name,
        vector_db_name=defaults["vector_db_name"],
        vector_collection_name=defaults["vector_collection_name"],
        embedding_model=defaults["embedding_model"],
        embedding_dimensions=defaults["embedding_dimensions"],
        mongo_timeout_ms=defaults["mongo_timeout_ms"],
        gemini_model=(os.getenv("GEMINI_MODEL") or defaults["gemini_model"] or DEFAULT_GEMINI_MODEL).strip(),
        gemini_timeout_seconds=_ai_env_float("AI_GEMINI_TIMEOUT_SECONDS", float(defaults["gemini_timeout_seconds"]), minimum=1.0, maximum=180.0),
        gemini_max_retries=_ai_env_int("AI_GEMINI_MAX_RETRIES", int(defaults["gemini_max_retries"]), minimum=0, maximum=4),
        gemini_max_output_tokens=_ai_env_int("AI_GEMINI_MAX_OUTPUT_TOKENS", int(defaults["gemini_max_output_tokens"]), minimum=128, maximum=8192),
        gemini_thinking_budget=thinking_budget,
        node_backend_url=(os.getenv("AI_NODE_BACKEND_URL") or defaults["node_backend_url"]).strip().rstrip("/"),
        node_backend_timeout_seconds=_ai_env_float("AI_NODE_TIMEOUT_SECONDS", float(defaults["node_backend_timeout_seconds"]), minimum=1.0, maximum=60.0),
        checkpoint_collection=(os.getenv("AI_CHECKPOINT_COLLECTION") or defaults["checkpoint_collection"]).strip(),
        checkpoint_writes_collection=(os.getenv("AI_CHECKPOINT_WRITES_COLLECTION") or defaults["checkpoint_writes_collection"]).strip(),
        conversation_collection=(os.getenv("AI_CONVERSATION_COLLECTION") or defaults["conversation_collection"]).strip(),
        conversation_retention_days=_ai_env_int("AI_CONVERSATION_RETENTION_DAYS", int(defaults["conversation_retention_days"]), minimum=1, maximum=365),
        rag_enabled=_ai_env_bool("AI_RAG_ENABLED", bool(defaults["rag_enabled"])),
        rag_limit=_ai_env_int("AI_RAG_LIMIT", int(defaults["rag_limit"]), minimum=1, maximum=10),
        rag_min_score=_ai_env_float("AI_RAG_MIN_SCORE", float(defaults["rag_min_score"]), minimum=0.0, maximum=1.0),
        rag_num_candidates=_ai_env_int("AI_RAG_NUM_CANDIDATES", int(defaults["rag_num_candidates"]), minimum=10, maximum=500),
        catalog_limit=_ai_env_int("AI_CATALOG_LIMIT", int(defaults["catalog_limit"]), minimum=5, maximum=80),
        max_recommendations=_ai_env_int("AI_MAX_RECOMMENDATIONS", int(defaults["max_recommendations"]), minimum=1, maximum=10),
        history_max_messages=_ai_env_int("AI_HISTORY_MAX_MESSAGES", int(defaults["history_max_messages"]), minimum=4, maximum=80),
        context_messages_sent=_ai_env_int("AI_CONTEXT_MESSAGES_SENT", int(defaults["context_messages_sent"]), minimum=0, maximum=20),
        max_message_chars=_ai_env_int("AI_MAX_MESSAGE_CHARS", int(defaults["max_message_chars"]), minimum=100, maximum=4000),
        max_knowledge_chars=_ai_env_int("AI_MAX_KNOWLEDGE_CHARS", int(defaults["max_knowledge_chars"]), minimum=500, maximum=8000),
        service_rate_limit_per_minute=_ai_env_int("AI_SERVICE_RATE_LIMIT_PER_MINUTE", int(defaults["service_rate_limit_per_minute"]), minimum=5, maximum=600),
        log_level=log_level,
    )


__all__ = [
    "PROJECT_ROOT",
    "ConfigurationError",
    "Settings",
    "load_settings",
    "configure_logging",
    "get_logger",
    "DEFAULT_GEMINI_MODEL",
    "AIConfigurationError",
    "AISettings",
    "load_ai_settings",
]
