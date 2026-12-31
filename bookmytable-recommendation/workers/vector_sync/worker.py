"""Canonical entry point for the vector sync worker.

Usage (from the project root, with the venv active):

    python -m workers.vector_sync.worker
    python -m workers.vector_sync.worker --from-now

Delegates to the existing, tested implementation in ``app.retrieval.cli worker``
(``vector.change_stream.ChangeStreamWorker``) so there is a single source of
truth. The legacy command ``python -m vector.cli worker`` remains supported.
"""
from __future__ import annotations

import sys
from typing import Sequence

from app.retrieval.cli import main as vector_cli_main


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    return int(vector_cli_main(["worker", *args]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
