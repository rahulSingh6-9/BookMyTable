"""Backward-compatible shim for :mod:`app.api.v1.ai_chat`.

The canonical implementation now lives under ``app/``. This module forwards
attribute access so existing imports keep working without duplicating code.
"""
from __future__ import annotations

import importlib
from typing import Any

_canonical = importlib.import_module("app.api.v1.ai_chat")
for _name in getattr(_canonical, "__all__", []):
    globals()[_name] = getattr(_canonical, _name)

def __getattr__(name: str) -> Any:
    return getattr(_canonical, name)

def __dir__():
    return sorted(set(globals()) | set(dir(_canonical)))
