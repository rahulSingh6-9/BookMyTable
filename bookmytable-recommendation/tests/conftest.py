"""Shared pytest path setup for the restructured test suite."""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
HELPERS_DIR = TESTS_DIR / "helpers"
INTEGRATION_DIR = TESTS_DIR / "integration"

for path in (PROJECT_ROOT, HELPERS_DIR, INTEGRATION_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
