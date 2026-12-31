"""Phase 1 architecture verification script (no network, no secrets printed).

Checks:
  1. canonical ``app.*`` modules import from the new layout;
  2. legacy ``ai.*`` / ``vector.*`` shims resolve to the same objects;
  3. no module under ``app/`` or ``workers/`` imports legacy ``ai.*`` / ``vector.*``;
  4. FastAPI app exposes the expected routes (via TestClient + OpenAPI);
  5. pinned vector contract (model, 384 dims, BMT_Vector, knowledge_chunks,
     query/passage prefixes);
  6. single recommendation pipeline is used by the 8 chatbot tools;
  7. NCF adapter inference + honest fallback behaviour;
  8. protected ML artifact hashes match ``baseline_hashes_before.json``;
  9. worker CLI imports and ``--help`` exits cleanly.

Exit code 0 = all checks pass. Run from the project root:

    .\\venv\\Scripts\\python.exe scripts\\verify_phase1.py
"""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, "" if detail is None else str(detail)))
    except Exception as exc:  # noqa: BLE001 - report every failure, never abort early
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# 1. Canonical imports
# --------------------------------------------------------------------------- #
def check_canonical_imports():
    import importlib

    modules = [
        "app.main",
        "app.dependencies",
        "app.api.router",
        "app.api.v1.health",
        "app.api.v1.recommendations",
        "app.api.v1.ai_chat",
        "app.core.config",
        "app.core.database",
        "app.core.exceptions",
        "app.core.logging",
        "app.core.security",
        "app.core.text",
        "app.integrations.bmt_backend",
        "app.data.repositories.restaurant_repository",
        "app.data.repositories.source_repository",
        "app.retrieval.constants",
        "app.retrieval.embeddings",
        "app.retrieval.document_processing",
        "app.retrieval.vector_store",
        "app.retrieval.retriever",
        "app.retrieval.checkpoint",
        "app.retrieval.atlas_index",
        "app.retrieval.indexer",
        "app.retrieval.status_service",
        "app.retrieval.change_stream",
        "app.retrieval.cli",
        "app.retrieval.schemas",
        "app.retrieval.rag_adapter",
        "app.recommendation.schemas",
        "app.recommendation.preferences",
        "app.recommendation.evaluation",
        "app.recommendation.feature_assembly",
        "app.recommendation.business_rules",
        "app.recommendation.candidate_merger",
        "app.recommendation.ranking",
        "app.recommendation.candidate_generation",
        "app.recommendation.pipeline",
        "app.recommendation.models.ncf_adapter",
        "app.conversational_ai.schemas",
        "app.conversational_ai.state",
        "app.conversational_ai.nodes",
        "app.conversational_ai.graph",
        "app.conversational_ai.agents",
        "app.conversational_ai.runtime",
        "app.conversational_ai.rate_limit",
        "app.conversational_ai.tools",
        "app.conversational_ai.llm.gemini_client",
        "app.conversational_ai.memory.conversation_store",
        "app.conversational_ai.prompts.instructions",
        "app.conversational_ai.streaming",
    ]
    for name in modules:
        importlib.import_module(name)
    return f"{len(modules)} modules import"


# --------------------------------------------------------------------------- #
# 2. Shim identity
# --------------------------------------------------------------------------- #
SHIM_MAP = {
    "ai.config": "app.core.config",
    "ai.errors": "app.core.exceptions",
    "ai.text_utils": "app.core.text",
    "ai.availability_client": "app.integrations.bmt_backend",
    "ai.repository": "app.data.repositories.restaurant_repository",
    "ai.conversation_store": "app.conversational_ai.memory.conversation_store",
    "ai.gemini_client": "app.conversational_ai.llm.gemini_client",
    "ai.schemas": "app.conversational_ai.schemas",
    "ai.preferences": "app.recommendation.preferences",
    "ai.evaluation": "app.recommendation.evaluation",
    "ai.ranking": "app.recommendation.ranking",
    "ai.ml_adapter": "app.recommendation.models.ncf_adapter",
    "ai.vector_adapter": "app.retrieval.rag_adapter",
    "ai.graph": "app.conversational_ai.graph",
    "ai.tools": "app.conversational_ai.tools",
    "ai.runtime": "app.conversational_ai.runtime",
    "ai.router": "app.api.v1.ai_chat",
    "ai.streaming": "app.conversational_ai.streaming",
    "ai.rate_limit": "app.conversational_ai.rate_limit",
    "vector.constants": "app.retrieval.constants",
    "vector.embedding": "app.retrieval.embeddings",
    "vector.chunks": "app.retrieval.document_processing",
    "vector.vector_store": "app.retrieval.vector_store",
    "vector.search": "app.retrieval.retriever",
    "vector.checkpoint": "app.retrieval.checkpoint",
    "vector.atlas_index": "app.retrieval.atlas_index",
    "vector.indexer": "app.retrieval.indexer",
    "vector.status_service": "app.retrieval.status_service",
    "vector.change_stream": "app.retrieval.change_stream",
    "vector.cli": "app.retrieval.cli",
    "vector.source_repository": "app.data.repositories.source_repository",
    "app.config": "app.core.config",
    "app.schemas": "app.retrieval.schemas",
    "app.db": "app.core.database",
}

IDENTITY_ATTRS = [
    ("ai.schemas", "Preferences", "app.recommendation.schemas", "Preferences"),
    ("ai.ranking", "rank_structured", "app.recommendation.candidate_merger", "rank_structured"),
    ("ai.tools", "ChatbotTools", "app.conversational_ai.tools", "ChatbotTools"),
    ("ai.graph", "build_graph", "app.conversational_ai.graph", "build_graph"),
    ("ai.router", "get_ai_runtime", "app.dependencies", "get_ai_runtime"),
    ("ai.rate_limit", "SlidingWindowRateLimiter", "app.conversational_ai.rate_limit", "SlidingWindowRateLimiter"),
    ("vector.constants", "EMBEDDING_DIMENSIONS", "app.retrieval.constants", "EMBEDDING_DIMENSIONS"),
]


def check_shims():
    import importlib

    for legacy_name, canonical_name in SHIM_MAP.items():
        legacy = importlib.import_module(legacy_name)
        canonical = importlib.import_module(canonical_name)
        target = getattr(legacy, "_canonical", None)
        if target is not None:
            assert target is canonical, f"{legacy_name} -> {target.__name__} != {canonical_name}"
        else:
            # Dedicated shim (ai/rate_limit.py, app/db.py) re-exports named attrs.
            for attr in getattr(legacy, "__all__", []):
                assert getattr(legacy, attr) is getattr(canonical, attr), f"{legacy_name}.{attr}"
    for legacy_mod, attr, canonical_mod, canonical_attr in IDENTITY_ATTRS:
        lmod = importlib.import_module(legacy_mod)
        cmod = importlib.import_module(canonical_mod)
        assert getattr(lmod, attr) is getattr(cmod, canonical_attr), f"{legacy_mod}.{attr}"
    return f"{len(SHIM_MAP)} shims + {len(IDENTITY_ATTRS)} identity checks"


# --------------------------------------------------------------------------- #
# 3. No legacy imports inside app/ or workers/
# --------------------------------------------------------------------------- #
def check_no_legacy_imports():
    offenders: list[str] = []
    for base in ("app", "workers"):
        for path in (ROOT / base).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == "ai" or node.module.startswith("ai.") or node.module == "vector" or node.module.startswith("vector."):
                        offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}:{node.module}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "ai" or alias.name.startswith("ai.") or alias.name == "vector" or alias.name.startswith("vector."):
                            offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}:{alias.name}")
    assert not offenders, "legacy imports: " + ", ".join(offenders[:10])
    return "no ai.*/vector.* imports under app/ or workers/"


# --------------------------------------------------------------------------- #
# 4. Routes
# --------------------------------------------------------------------------- #
def check_routes():
    from fastapi.testclient import TestClient

    import app.main as main_module

    client = TestClient(main_module.app)
    resp = client.get("/health")
    assert resp.status_code == 200, resp.status_code
    body = resp.json()
    assert body.get("status") == "ok"
    expected = {
        "/health",
        "/search/semantic",
        "/vector/status",
        "/ai/chat",
        "/ai/chat/stream",
        "/ai/conversations/{conversation_id}",
        "/ai/health",
    }
    paths = set(main_module.app.openapi()["paths"])
    missing = expected - paths
    assert not missing, f"missing routes: {sorted(missing)}"
    return f"/health=200, {len(paths)} OpenAPI paths"


# --------------------------------------------------------------------------- #
# 5. Vector contract
# --------------------------------------------------------------------------- #
def check_vector_contract():
    from app.retrieval import constants as c

    assert c.EMBEDDING_MODEL_NAME == "intfloat/multilingual-e5-small"
    assert c.EMBEDDING_DIMENSIONS == 384
    assert c.VECTOR_DB_NAME == "BMT_Vector"
    assert c.VECTOR_COLLECTION_NAME == "knowledge_chunks"
    assert c.QUERY_PREFIX == "query: "
    assert c.PASSAGE_PREFIX == "passage: "
    from ml.deep_learning.config import NCFConfig  # noqa: F401  (ML package reachable)

    return (
        f"{c.EMBEDDING_MODEL_NAME}, dims={c.EMBEDDING_DIMENSIONS}, "
        f"{c.VECTOR_DB_NAME}.{c.VECTOR_COLLECTION_NAME}, index={c.ATLAS_VECTOR_INDEX_NAME}"
    )


# --------------------------------------------------------------------------- #
# 6. Single pipeline + 8 tools
# --------------------------------------------------------------------------- #
def check_tools_and_pipeline():
    from app.conversational_ai.tools import TOOL_NAMES, ChatbotTools
    from app.recommendation.pipeline import RecommendationPipeline

    assert len(TOOL_NAMES) == 8, TOOL_NAMES
    expected = {
        "search_restaurants",
        "get_personalized_recommendations",
        "retrieve_restaurant_knowledge",
        "get_restaurant_details",
        "get_menu_details",
        "check_restaurant_availability",
        "get_user_preferences",
        "get_recommendation_explanation",
    }
    assert set(TOOL_NAMES) == expected, TOOL_NAMES
    import inspect

    source = inspect.getsource(ChatbotTools.__init__)
    assert "RecommendationPipeline(" in source
    return f"{len(TOOL_NAMES)} tools reuse RecommendationPipeline"


# --------------------------------------------------------------------------- #
# 7. NCF adapter: honest fallback for live ObjectId-style ids
# --------------------------------------------------------------------------- #
def check_ncf_adapter():
    from app.core.config import load_ai_settings
    from app.recommendation.models.ncf_adapter import MLAdapter

    settings = load_ai_settings()
    adapter = MLAdapter(settings)
    result = adapter.rank(
        "665f1c2ab0e4f3a1b2c3d4e5",
        ["665f1c2ab0e4f3a1b2c3d4e6", "665f1c2ab0e4f3a1b2c3d4e7"],
        {"665f1c2ab0e4f3a1b2c3d4e6": 0.8, "665f1c2ab0e4f3a1b2c3d4e7": 0.4},
        has_history=True,
    )
    assert result.get("ml_used") is False, result
    assert result.get("fallback_reason"), result
    return f"ml_used=False, fallback={result.get('fallback_reason')}"


# --------------------------------------------------------------------------- #
# 8. Protected artifacts
# --------------------------------------------------------------------------- #
def check_protected_hashes():
    before_path = ROOT / "outputs" / "phase_6_1" / "e1" / "baseline_hashes_before.json"
    before = json.loads(before_path.read_text(encoding="utf-8"))
    mismatches = []
    for rel, expected in before.items():
        path = ROOT / rel
        if not path.exists():
            mismatches.append(f"missing {rel}")
            continue
        actual = sha256_file(path)
        if actual != expected:
            mismatches.append(f"changed {rel}")
    assert not mismatches, "; ".join(mismatches)
    return f"{len(before)} protected files match baseline SHA-256"


# --------------------------------------------------------------------------- #
# 9. Worker CLI
# --------------------------------------------------------------------------- #
def check_worker_cli():
    proc = subprocess.run(
        [sys.executable, "-m", "workers.vector_sync.worker", "--help"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"exit={proc.returncode} stderr={proc.stderr[-400:]}"
    out = (proc.stdout or "") + (proc.stderr or "")
    assert "worker" in out.lower()
    return "python -m workers.vector_sync.worker --help exit=0"


# --------------------------------------------------------------------------- #
# 10. Evidence docs
# --------------------------------------------------------------------------- #
def check_docs():
    required = [
        ROOT / ".gitignore",
        ROOT / "artifacts" / "README.md",
        ROOT / "artifacts" / "manifest.json",
        ROOT / "artifacts" / "preference" / "README.md",
        ROOT / "artifacts" / "collaborative" / "README.md",
        ROOT / "artifacts" / "two_tower" / "README.md",
        ROOT / "artifacts" / "context" / "README.md",
        ROOT / "artifacts" / "ranking" / "README.md",
    ]
    missing = [str(p.relative_to(ROOT)) for p in required if not p.exists()]
    assert not missing, f"missing: {missing}"
    return f"{len(required)} files present"


def main() -> int:
    check("canonical imports", check_canonical_imports)
    check("legacy shim identity", check_shims)
    check("no legacy imports in app/workers", check_no_legacy_imports)
    check("FastAPI routes", check_routes)
    check("vector contract constants", check_vector_contract)
    check("single pipeline + 8 tools", check_tools_and_pipeline)
    check("NCF adapter fallback", check_ncf_adapter)
    check("protected artifact hashes", check_protected_hashes)
    check("worker CLI --help", check_worker_cli)
    check("artifacts docs", check_docs)

    failed = 0
    for name, ok, detail in RESULTS:
        mark = "PASS" if ok else "FAIL"
        if not ok:
            failed += 1
        print(f"[{mark}] {name}: {detail}")
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
