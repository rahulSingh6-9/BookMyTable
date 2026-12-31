"""Shared logging helpers (idempotent configuration, concise format)."""
from __future__ import annotations

import logging


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging once (idempotent, concise format)."""
    root = logging.getLogger()
    numeric = getattr(logging, str(level).upper(), logging.INFO)
    if not root.handlers:
        logging.basicConfig(
            level=numeric,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )
    else:
        root.setLevel(numeric)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


__all__ = ["configure_logging", "get_logger"]
