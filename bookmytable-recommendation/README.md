# bookmytable-recommendation

FastAPI service for BookMyTable's semantic search, vector pipeline and the **AI Restaurant Discovery assistant**
(LangGraph + Gemini + MongoDB Atlas). It is called server-to-server by the Node backend in
`../Book-My-Table/Bookmytable-Backend`; the browser never talks to this service directly.

> Phase 1 architecture restructure: [`PHASE_1_ARCHITECTURE_REPORT.md`](./PHASE_1_ARCHITECTURE_REPORT.md)
> Chatbot status, evidence and limitations: [`AI_CHATBOT_IMPLEMENTATION_REPORT.md`](./AI_CHATBOT_IMPLEMENTATION_REPORT.md)

## Architecture (post Phase 1 restructure)

All canonical code lives under `app/` and `workers/`. Legacy `ai/*` and `vector/*` modules are
thin import-compatible shims that forward to the canonical modules, so existing imports keep
working without duplicating code.

```
app/
  main.py                         FastAPI app factory (api router, AIError handler, lifespan reset)
  dependencies.py                 Shared FastAPI deps: get_ai_runtime, require_internal_secret
  api/
    router.py                     Aggregates v1 routers
    v1/health.py                  GET /health
    v1/recommendations.py         POST /search/semantic, GET /vector/status
    v1/ai_chat.py                 /ai/chat, /ai/chat/stream, /ai/conversations/{id}, /ai/health
  core/
    config.py                     Unified Settings/load_settings + AISettings/load_ai_settings
    database.py                   Mongo client helpers (app DB vs BMT_Vector)
    exceptions.py                 AIError hierarchy
    logging.py                    Logging helpers
    security.py                   Internal-secret check, user-id/correlation-id handling
    text.py                       Shared text/validation helpers
  data/repositories/
    restaurant_repository.py      Read-only app-DB catalogue/user-context queries
    source_repository.py          Read-only source collections for the vector pipeline
  integrations/
    bmt_backend.py                Node internal availability bridge (read-only)
  retrieval/                      Vector pipeline (moved from vector/)
    constants.py                  Pinned E5 model, 384 dims, BMT_Vector, knowledge_chunks, prefixes
    embeddings.py                 E5 embedding service (query:/passage: prefixes)
    document_processing.py        Chunking (from vector/chunks.py)
    vector_store.py, retriever.py, checkpoint.py, atlas_index.py, indexer.py
    status_service.py, change_stream.py, cli.py, schemas.py, rag_adapter.py
  recommendation/                 Single ML recommendation pipeline (shared by tools + API)
    schemas.py, preferences.py, evaluation.py
    feature_assembly.py, business_rules.py, candidate_merger.py, ranking.py (facade)
    candidate_generation.py, pipeline.py (RecommendationPipeline)
    models/ncf_adapter.py         Existing NCF NeuMF adapter with honest fallback
  conversational_ai/              Single primary LangGraph assistant
    state.py, nodes.py, graph.py, agents.py
    tools/chatbot_tools.py        8 controlled read-only tools
    llm/gemini_client.py          Gemini extraction / grounded reply / diagnostics
    memory/conversation_store.py  Ownership, TTL retention, delete + checkpointer cleanup
    prompts/instructions.py       System instructions (extraction + reply)
    streaming/                    SSE frame helpers, status labels, lossless text chunking
    rate_limit.py                 Per-user sliding-window limiter
    runtime.py, schemas.py
  config.py, db.py, schemas.py    Backward-compatible shims (app.core.*, app.retrieval.schemas)

ai/                               Backward-compatible shims -> app.* (one shim per legacy module)
vector/                           Backward-compatible shims -> app.retrieval.* / app.data.repositories

artifacts/                        Reference registry only (no binaries moved)
  README.md, manifest.json        Component map, protected hashes, legacy->canonical map
  preference/, collaborative/, two_tower/, context/, ranking/   Component detail sheets
scripts/
  verify_phase1.py                Offline architecture/hash verification script
workers/
  vector_sync/worker.py           Canonical worker entry: python -m workers.vector_sync.worker
ml/, models/, datasets/, outputs/ Existing training/evaluation assets (preserved, hash-guarded)
tests/                            Pytest suites by domain (api, conversational_ai, retrieval, recommendation)
```

The `.gitignore` excludes `venv/`, `.env*` (except `.env.example`), caches and logs.

### Recommendation pipeline

`app.recommendation.pipeline.RecommendationPipeline` is the single recommendation engine:
candidate generation from the verified catalogue → conditional knowledge retrieval
(`BMT_Vector.knowledge_chunks`) → existing NCF adapter scores (honest
`structured_fallback` / `history_informed_fallback` with `ml_used=false` when live ids are
outside the synthetic checkpoint vocabulary) → deterministic ranking in
`candidate_merger.py`. The chatbot tools delegate to this pipeline; there is no second engine.

### Preserved vector contract

Source DB `bookmytable` (collections `restaurantbranches`, `menucategories`, `menuitems`,
`reviews` only) → separate `BMT_Vector.knowledge_chunks`; model `intfloat/multilingual-e5-small`,
384 dimensions, prefixes `query: ` (queries) / `passage: ` (index), existing Atlas vector index
`knowledge_chunks_vector_index`. No re-embedding or re-indexing was performed.

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | none | Liveness + pinned vector configuration |
| POST | `/search/semantic` | none (existing contract) | E5 query embedding + Atlas `$vectorSearch` |
| GET | `/vector/status` | none (existing contract) | Vector counts, checkpoints, index state |
| POST | `/ai/chat` | `X-Internal-Secret` + `X-User-Id` | One JSON chat turn |
| POST | `/ai/chat/stream` | `X-Internal-Secret` + `X-User-Id` | One SSE chat turn |
| GET | `/ai/conversations/{id}` | secret + user + ownership | Full conversation |
| DELETE | `/ai/conversations/{id}` | secret + user + ownership | Delete conversation + checkpoints |
| GET | `/ai/health[?probe=gemini\|all]` | secret only | Non-secret health/diagnostics; optional live Gemini probe |

### SSE stream (`POST /ai/chat/stream`)

Frames: `event: status` `{stage,status,label}`, `event: restaurant` `{index,recommendation}`,
`event: token` `{token,index}`, `event: done` `{...ChatResponse}`, `event: error` `{success:false,code,message}`,
plus `: keep-alive` comment heartbeats for long steps.

- `status` events are emitted live as each LangGraph node completes.
- Restaurant cards and `token` chunks are emitted after the turn is finalized and persisted; `token` chunks are a
  lossless chunking of the finalized grounded reply (incremental delivery of a completed reply, **not**
  provider-token-level streaming). `done` carries the same envelope as `POST /ai/chat`.
- Auth, validation, ownership and rate-limit failures are raised before the stream opens and use the normal JSON
  error contract; workflow failures after the stream opens arrive as a final `event: error`.

### Rate limiting

`AI_SERVICE_RATE_LIMIT_PER_MINUTE` (default 60) is enforced in-process per verified user (`ai:user:<user_id>`,
60-second sliding window) on `/ai/chat` and `/ai/chat/stream`. Over-limit requests return HTTP 429
`code: "rate_limited"` with a `Retry-After` header. This is a service-side backstop; the Node backend also keeps
its own Redis-backed per-route limiter.

## Local run

Requirements: Python 3.11+ (tested with 3.13), a `.env` based on `.env.example` (`MONGO_URI`, `GEMINI_API_KEY`,
`AI_INTERNAL_SECRET` matching the Node backend, plus optional AI settings). Never commit real secrets.

```powershell
# from bookmytable-recommendation/
.\venv\Scripts\python.exe -m pip install -r requirements.txt   # if the venv is not set up yet
.\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The vector sync worker (new canonical entry point, same implementation):

```powershell
.\venv\Scripts\python.exe -m workers.vector_sync.worker --help
.\venv\Scripts\python.exe -m workers.vector_sync.worker            # legacy: python -m vector.cli worker
```

### Running BookMyTable (Node + React) alongside this service

The stack in `../Book-My-Table` can be started with Docker Compose:

```powershell
cd ..\Book-My-Table
docker compose up
# backend http://localhost:5000 · web http://localhost:8080 · admin http://localhost:8081
```

Compose starts the Node backend and frontends but **not** this FastAPI service. Start FastAPI on the host as
above, and make sure the backend container can reach it: in `Bookmytable-Backend/.env` set
`AI_SERVICE_URL=http://host.docker.internal:8000` (on Docker Desktop) and keep `AI_INTERNAL_SECRET` identical on
both sides. With the default `http://127.0.0.1:8000`, a containerised backend cannot reach a host-run FastAPI and
browser chat requests fail with Node's `503 AI_UNAVAILABLE`. When Node runs directly on the host (`npm run dev`),
`http://127.0.0.1:8000` works as-is.

## Tests

All Python tests use fakes/mocks and do not require live Gemini/MongoDB connectivity.

```powershell
# Full suite — 327 passed (last verified run 82.44s)
.\venv\Scripts\python.exe -m pytest -q

# Architecture / shim / hash / worker verification — 10 checks
.\venv\Scripts\python.exe scripts\verify_phase1.py

# Offline LangGraph evaluation (scripted LLM + fixtures)
.\venv\Scripts\python.exe tests\integration\eval_ai_offline.py
```

Suite breakdown (collected 327):

| Directory | Tests | Files |
|---|---|---|
| `tests/conversational_ai` | 93 | `test_ai_core.py` (54), `test_ai_graph.py` (27), `test_ai_evaluation.py` (12) |
| `tests/api` | 88 | `test_ai_api.py` (10), `test_ai_streaming.py` (9), `test_vector_search_api.py` (69) |
| `tests/retrieval` | 84 | `test_vector_change_stream.py` (16), `test_vector_chunking.py` (24), `test_vector_embedding.py` (14), `test_vector_embedding_real.py` (2), `test_vector_indexing.py` (28) |
| `tests/recommendation` | 62 | `test_ncf.py` (29), `test_ranking_metrics.py` (18), `test_e1.py` (15) |

`tests/helpers/` and `tests/integration/` are import paths bridged by `tests/conftest.py`.

## Current live status (2026-12-25)

- Real Gemini diagnostics: credentials and LangChain present, TCP reachability to
  `generativelanguage.googleapis.com:443` OK, but an actual `gemini-3.5-flash` invoke failed with
  `network_timeout` (`GoogleAPIError`). Live answer quality / live chat success is therefore **not** claimed
  until the Phase 2 diagnostic prints an actual Gemini response.
- The NCF checkpoint vocabulary is synthetic (`U001..U100`, `R001..R050`); live users receive the honest
  structured/history-informed fallback (`ml_used=false`). The model was not retrained or overwritten.
- Protected ML assets (26 files listed in `outputs/phase_6_1/e1/baseline_hashes_before.json`) match their
  baseline SHA-256.
