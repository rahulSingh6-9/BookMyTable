"""BookMyTable AI Restaurant Discovery service.

Public surface is intentionally small: FastAPI routers live in ``ai.router``
and the lazy runtime is managed by ``ai.runtime``. Importing this package has
no side effects (no DB connection, no model loading).
"""

__all__ = ["__version__"]
__version__ = "1.0.0"
