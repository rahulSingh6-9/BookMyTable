# Phase 1 Architecture Restructure Report — `bookmytable-recommendation`

Date: 2026-12-25/26 · Status: **Phase 1 complete** (Phase 2 real-Gemini connectivity still pending; see end).

## 1. Scope and safety

- Only `bookmytable-recommendation/` was modified. `Book-My-Table/` was not touched in Phase 1.
- Pre-change restore point (174 files, full manifest with SHA-256):
  `C:\Users\rahul\AppData\Local\Temp\opencode\bookmytable-recommendation-phase1-backup-20261225-225708.zip`
  (+ `.manifest.json`).
- No API key was printed or logged. `.env.example` was sanitized so it contains only a placeholder
  (`GEMINI_API_KEY=<your-gemini-api-key>`) instead of a real-looking value; `.gitignore` now excludes `.env*`.
- No working code was deleted for cleanliness. Empty directories that were verified unreferenced and
  contained no files were removed: `app/cors`, `app/routers`, `app/schemas` (dir), `app/services`,
  `ml/training`, `notebooks`.

## 2. Final layout

### Canonical packages

```
app/
  main.py, dependencies.py
  api/router.py, api/v1/{health,recommendations,ai_chat}.py
  core/{config,database,exceptions,logging,security,text}.py
  data/repositories/{restaurant_repository,source_repository}.py
  integrations/bmt_backend.py
  retrieval/{constants,embeddings,document_processing,vector_store,retriever,checkpoint,
             atlas_index,indexer,status_service,change_stream,cli,schemas,rag_adapter}.py
  recommendation/{schemas,preferences,evaluation,feature_assembly,business_rules,
                  candidate_merger,ranking,candidate_generation,pipeline}.py
  recommendation/models/ncf_adapter.py
  conversational_ai/{schemas,state,nodes,graph,agents,runtime,rate_limit}.py
  conversational_ai/tools/{__init__,chatbot_tools}.py
  conversational_ai/llm/{__init__,gemini_client}.py
  conversational_ai/memory/{__init__,conversation_store}.py
  conversational_ai/prompts/{__init__,instructions}.py
  conversational_ai/streaming/__init__.py
workers/vector_sync/worker.py   (delegates to app.retrieval.cli)
artifacts/                      (docs + manifest only; no binaries moved)
scripts/verify_phase1.py
```

### Legacy paths

Every legacy module in `ai/` and `vector/` is now a thin shim:

- generic shims forward attribute access to the canonical `app.*` module via `importlib`;
- dedicated shims: `ai/rate_limit.py` (re-exports `SlidingWindowRateLimiter`), `app/db.py`
  (re-exports Mongo helpers from `app.core.database`).

`verify_phase1.py` checks all 34 shims and 7 object-identity assertions (e.g.
`ai.router.get_ai_runtime is app.dependencies.get_ai_runtime`,
`ai.schemas.Preferences is app.recommendation.schemas.Preferences`).

No file under `app/` or `workers/` imports `ai.*` or `vector.*` (AST scan over all modules).

## 3. Module moves and splits

| Before | After (canonical) | Notes |
|---|---|---|
| `ai/errors.py` | `app/core/exceptions.py` | unchanged exception hierarchy |
| `ai/text_utils.py` | `app/core/text.py` | shared validation/text helpers |
| `vector/constants.py` | `app/retrieval/constants.py` | pinned contract unchanged |
| `vector/embedding.py` | `app/retrieval/embeddings.py` | E5 service, `query:`/`passage:` prefixes |
| `vector/chunks.py` | `app/retrieval/document_processing.py` | deterministic chunking |
| `vector/vector_store.py` | `app/retrieval/vector_store.py` | unchanged |
| `vector/search.py` | `app/retrieval/retriever.py` | unchanged |
| `vector/checkpoint.py`, `atlas_index.py`, `indexer.py`, `status_service.py`, `change_stream.py`, `cli.py` | `app/retrieval/{checkpoint,atlas_index,indexer,status_service,change_stream,cli}.py` | unchanged |
| `vector/source_repository.py` | `app/data/repositories/source_repository.py` | unchanged |
| `app/schemas.py` | `app/retrieval/schemas.py` | `app/schemas.py` kept as shim |
| `ai/vector_adapter.py` | `app/retrieval/rag_adapter.py` | unchanged RAG contract |
| `ai/availability_client.py` | `app/integrations/bmt_backend.py` | read-only availability bridge |
| `ai/repository.py` | `app/data/repositories/restaurant_repository.py` | unchanged read-only queries |
| `ai/conversation_store.py` | `app/conversational_ai/memory/conversation_store.py` | unchanged |
| `ai/gemini_client.py` | `app/conversational_ai/llm/gemini_client.py` + `app/conversational_ai/prompts/instructions.py` | prompt text extracted to `EXTRACTION_SYSTEM_PROMPT` / `REPLY_SYSTEM_PROMPT` |
| `ai/config.py` | merged into `app/core/config.py` | `Settings`/`load_settings` + `AISettings`/`load_ai_settings` (helpers prefixed `_ai_env_*`) |
| `ai/schemas.py` | split: `app/recommendation/schemas.py` + `app/conversational_ai/schemas.py` | union re-export preserved for legacy import |
| `ai/preferences.py`, `ai/evaluation.py` | `app/recommendation/{preferences,evaluation}.py` | unchanged logic |
| `ai/ranking.py` | split: `feature_assembly.py`, `business_rules.py`, `candidate_merger.py`, facade `ranking.py` | identical public helpers |
| `ai/ml_adapter.py` | `app/recommendation/models/ncf_adapter.py` | unchanged model loading/honest fallback |
| — (new) | `app/recommendation/candidate_generation.py` | catalogue candidate generation + dedupe |
| — (new) | `app/recommendation/pipeline.py` | `RecommendationPipeline`: candidates → retrieval → NCF adapter → ranking; used by `ChatbotTools` |
| `ai/tools.py` | `app/conversational_ai/tools/chatbot_tools.py` + package `__init__.py` | all 8 tools preserved; delegate to pipeline; constructor/fakes compatible |
| `ai/graph.py` | split: `state.py` (`ChatState`, `GraphDependencies`), `nodes.py` (pure helpers), `graph.py` (`build_graph`) | workflow behavior unchanged |
| — (new) | `app/conversational_ai/agents.py` | `build_primary_agent` — single primary agent used by runtime |
| `ai/runtime.py` | `app/conversational_ai/runtime.py` | uses `build_primary_agent`; SSE/persistence unchanged |
| `ai/router.py` | `app/api/v1/ai_chat.py` | routes unchanged; deps in `app/dependencies.py`; `ai.router` shim keeps `dependency_overrides` working |
| `ai/streaming.py`, `ai/rate_limit.py` | `app/conversational_ai/streaming/`, `rate_limit.py` | unchanged frame format/limiter |

### Tests relocation

| Before | After |
|---|---|
| `tests/test_ai_{core,graph,evaluation}.py` | `tests/conversational_ai/` |
| `tests/test_ai_{api,streaming}.py`, `tests/test_vector_search_api.py` | `tests/api/` |
| `tests/test_vector_{change_stream,chunking,embedding,embedding_real,indexing}.py` | `tests/retrieval/` |
| `tests/test_{ncf,e1,ranking_metrics}.py` | `tests/recommendation/` |
| `tests/{ai_test_support,vector_fakes}.py` | `tests/helpers/` |
| `tests/eval_ai_offline.py` | `tests/integration/` (direct execution still works) |

`tests/conftest.py` bridges project root, helpers and integration dirs. `BASE_DIR` calculations in the
moved recommendation tests were updated to `parents[2]`.

## 4. Candidate generation and the single pipeline

- `CatalogCandidateGenerator.generate(...)` calls `RestaurantRepository.search_restaurants(...)` with the
  same filters (city/area/cuisines/budget/keyword/limit) and removes duplicate restaurant ids stably.
- `RecommendationPipeline` wraps candidate generation, knowledge retrieval (`VectorAdapter.retrieve`),
  NCF scoring (`MLAdapter.rank`) and ranking (`rank_structured` / `rank_with_ml` / fallback helpers).
- `ChatbotTools` now delegates search, personalized scoring, retrieval, restaurant details and user context
  to one `RecommendationPipeline` instance; existing constructor arguments and test fakes remain valid
  (`pipeline=` is optional).

## 5. Preserved ML assets and historical metrics

Protected relative paths (26) recorded in `outputs/phase_6_1/e1/baseline_hashes_before.json`:

- `ml/deep_learning/{config,dataset,negative_sampling,ncf_model,train_ncf,evaluate_ncf,inference,e1_experiment}.py`
- `ml/evaluation/ranking_utils.py`, `ml/evaluation/PHASE_5_EVALUATION_REPORT.md`,
  `ml/evaluation/PHASE_6_1_AUDIT_AND_IMPROVEMENT_PLAN.md`
- `models/deep_learning/*` (4 checkpoints/metadata), `outputs/deep_learning/*` (6 CSVs)
- `datasets/processed/{train_interactions,test_interactions,ranking_model_evaluation,restaurant_ranking_features,users,restaurants}.csv`

Verification: `tests/recommendation/test_e1.py::test_baseline_artifacts_unchanged` passed in the full suite,
and `scripts/verify_phase1.py` recomputed all 26 hashes — all match.

Five ML components mapped without moving binaries: see `artifacts/README.md`, `artifacts/manifest.json`,
and `artifacts/{preference,collaborative,two_tower,context,ranking}/README.md`.

Historical metric snapshots retained unchanged (examples):
- CF comparison: User-Based CF NDCG@5 0.0397, Item-Based CF 0.0454, MF 0.0363, Hybrid 0.0380 (76 users).
- Phase 6.1 E1 selection: `E1b_k4`, validation NDCG@5 0.2753, validation AUC 0.5819.
- NCF checkpoint `ncf_best.pt`: synthetic vocabulary `U001..U100` / `R001..R050`; live ids get the honest
  `user_not_in_model_vocabulary` structured/history-informed fallback with `ml_used=false`.

No trained artifact was retrained, re-embedded or re-indexed. `BMT_Vector.knowledge_chunks` and the existing
Atlas index remain the only vector architecture.

## 6. Verification evidence

| Check | Command | Result |
|---|---|---|
| Full Python suite | `.\venv\Scripts\python.exe -m pytest -q` | **327 passed in 82.44s** |
| Phase 1 verifier | `.\venv\Scripts\python.exe scripts\verify_phase1.py` | **10/10 checks passed** |
| Worker CLI | `.\venv\Scripts\python.exe -m workers.vector_sync.worker --help` | exit 0, usage printed |
| Offline eval harness | `.\venv\Scripts\python.exe tests\integration\eval_ai_offline.py` | ran; intent 1.0, tool F1 1.0, faithfulness 1.0, robustness 11/11 (offline fixture, not live Gemini) |
| `/health` via TestClient | inside verifier | 200 ok; 7 OpenAPI paths |

Test collection breakdown (327 total): `tests/conversational_ai` 93, `tests/api` 88,
`tests/retrieval` 84, `tests/recommendation` 62.

Pre-move baseline recorded 325 passed across two commands; the full-suite collection now includes 2 tests
from `tests/retrieval/test_vector_embedding_real.py`, giving 327 (both pass). No test was removed.

## 7. Documentation / repo hygiene added

- `.gitignore` (secrets, venv, caches, logs).
- `artifacts/README.md`, `artifacts/manifest.json`, five component READMEs.
- `scripts/verify_phase1.py`.
- `README.md` architecture/test sections updated; `app/conversational_ai/__init__.py` docstring corrected.
- `.env.example` Gemini key placeholder sanitized.

## 8. Deliberately unchanged / known limitations

- `app/recommendation/preferences.py` imports `LLMExtraction` from `app.conversational_ai.schemas`
  (directional dependency noted; harmless union schema).
- Legacy `ai/*` / `vector/*` shims remain to guarantee import compatibility; they contain no logic.
- **Live Gemini generation is not yet verified.** Previous probes timed out at the provider/network layer
  (TCP reachable, `ChatGoogleGenerativeAI` invoke raised `network_timeout`/`GoogleAPIError`). Phase 2
  connectivity diagnostic (independent `google-genai` SDK/REST + layers A–D) is the next required step;
  Phase 3/4 fixes and the final 13-section report follow only after an actual `GEMINI_OK` response is printed.
