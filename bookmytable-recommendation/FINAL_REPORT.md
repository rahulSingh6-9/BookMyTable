# BookMyTable — Final Restructure, Gemini Connectivity, Chatbot Repair & Verification Report

Date: 2026-12-26
Scope: `bookmytable-recommendation/` (canonical AI service + vector/ML pipeline) and verified chatbot-integration files in `Book-My-Table/`.
Status: Phase 1 complete, Phase 2 complete (actual `GEMINI_OK` responses via real provider), Phase 3 code + automated tests complete, Phase 4 live smoke tests **not executed** (work paused on request; external live calls also quota-blocked). No API key, Mongo URI, or internal secret value is printed in this report.

---

## 1. Architecture

### 1.1 Final canonical layout

```
bookmytable-recommendation/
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
  workers/vector_sync/worker.py     (delegates to app.retrieval.cli)
  scripts/{verify_phase1.py,test_gemini_connectivity.py}
  artifacts/                        (documentation + manifest only; no binaries moved)
  ai/*, vector/*                    (thin compatibility shims; no business logic)
```

- All canonical code lives under `app/` and `workers/`; no file under `app/` or `workers/` imports `ai.*` or `vector.*` (AST scan in `verify_phase1.py`).
- Legacy `ai/*` and `vector/*` modules remain as forwarding shims so existing imports and `app.dependency_overrides` usage keep working (34 shims + 7 object-identity checks verified).
- Protected ML assets, vector contract constants, API routes/contracts and historical metrics are unchanged.

### 1.2 Request flow (current, async-capable)

```
React AiChatWidget / useAiChat
  |-- JSON: POST /api/ai/chat          (axios apiClient, JWT cookie, timeout 150 s)
  |-- SSE : POST /api/ai/chat/stream   (fetch + ReadableStream, Bearer token, timeout 155 s, AbortController)
        |  identity never taken from body; Node derives userId from the verified JWT
        v
Node /api/ai/*  protect -> rateLimiter -> Joi validation -> controller
        |  X-Internal-Secret, X-User-Id, X-Correlation-Id
        v
FastAPI /ai/*   X-Internal-Secret auth -> runtime resolution -> X-User-Id validation
        |       -> strict Pydantic body (extra="forbid") -> in-process per-user limiter
        v
AIRuntime (async routes: achat / astream_chat; sync fallback for stub/test runtimes)
        v
LangGraph StateGraph(ChatState)  (13 nodes, 8 conditional route handlers, checkpointer)
        |-- 8 read-only controlled tools -> single RecommendationPipeline (catalogue, NCF, ranking, RAG)
        |-- Gemini via ChatGoogleGenerativeAI (sync graph.invoke/stream; async graph.ainvoke/astream)
        |-- ConversationStore (ownership, TTL history, delete) + MongoDB checkpointer
        v
Response envelope / SSE frames (status, restaurant, token, done, error; : keep-alive comments)
```

### 1.3 Security and API contract

- Every AI route is server-to-server and requires `X-Internal-Secret`; missing/wrong secret returns `401 unauthorized`, unconfigured secret returns `503 ai_not_configured` (fail closed).
- **Auth-before-runtime (Phase 3 fix):** `require_internal_secret` no longer depends on `Depends(get_ai_runtime)`. Routes declare `_auth` before `runtime`, and the expected secret is resolved without initialising the runtime:
  1. an explicit `app.dependency_overrides[get_ai_runtime]` provider (tests),
  2. an already-created/injected shared runtime via `peek_shared_runtime()` (peek only, no lazy init),
  3. process environment / project `.env` `AI_INTERNAL_SECRET`.
  Rejected requests therefore never connect to MongoDB or load the embedding model.
- User identity for chat/conversation routes comes only from the backend-set `X-User-Id` header; a `user_id` in the request body is rejected (`extra="forbid"`, HTTP 422).
- Conversation IDs are selectors, not authorization: ownership is checked via `ConversationStore.require_owned` before any checkpoint access.
- FastAPI serves 7 OpenAPI paths: `/health`, `/recommendations/search` (existing recommendation API), `/ai/chat`, `/ai/chat/stream`, `/ai/conversations/{conversation_id}` (GET/DELETE), `/ai/health`.
- Per-user service-side sliding-window limiter (default 60/min, in-process backstop behind Node's limiter) returns `429 rate_limited` with `Retry-After`.
- Rate limiting, auth, body validation and ownership failures on `/ai/chat/stream` occur before the SSE response starts and keep the normal JSON error envelope; failures after the stream opens are sent as a final `event: error`.
- No API key, Mongo connection string, raw provider error or internal stack detail is placed in user-facing messages or logs. Only the single primary LangGraph agent exists (`build_primary_agent`); no second recommendation engine, no LLM-authored DB queries, no booking/payment creation by the chatbot.

---

## 2. Cleanup

Performed in Phase 1 (evidence: `PHASE_1_ARCHITECTURE_REPORT.md`, `scripts/verify_phase1.py`):

- **Restored restore point:** pre-change backup ZIP with 174 files and SHA-256 manifest saved outside the repo at `C:\Users\rahul\AppData\Local\Temp\opencode\bookmytable-recommendation-phase1-backup-20261225-225708.zip` (+ `.manifest.json`).
- **Empty unreferenced directories removed only after verification:** `app/cors`, `app/routers`, `app/schemas` (directory), `app/services`, `ml/training`, `notebooks`. No working code was deleted.
- **Module moves/splits:** see `PHASE_1_ARCHITECTURE_REPORT.md` section 3. Highlights:
  - `ai/errors.py` -> `app/core/exceptions.py`; `ai/text_utils.py` -> `app/core/text.py`.
  - `vector/*` -> `app/retrieval/*`; `vector/source_repository.py` -> `app/data/repositories/source_repository.py`.
  - `ai/vector_adapter.py` -> `app/retrieval/rag_adapter.py`; `ai/availability_client.py` -> `app/integrations/bmt_backend.py`.
  - `ai/repository.py` -> `app/data/repositories/restaurant_repository.py`; `ai/conversation_store.py` -> `app/conversational_ai/memory/conversation_store.py`.
  - `ai/gemini_client.py` -> `app/conversational_ai/llm/gemini_client.py`; prompts extracted to `app/conversational_ai/prompts/instructions.py`.
  - `ai/config.py` merged into `app/core/config.py` (`Settings`/`load_settings` + `AISettings`/`load_ai_settings`).
  - `ai/schemas.py` split into `app/recommendation/schemas.py` + `app/conversational_ai/schemas.py` (legacy union re-export preserved).
  - `ai/ranking.py` split into `feature_assembly.py`, `business_rules.py`, `candidate_merger.py`, with facade `ranking.py` exposing the same public helpers.
  - New `candidate_generation.py` + `pipeline.py` (`RecommendationPipeline`): candidates -> retrieval -> NCF adapter -> ranking; all 8 chatbot tools reuse this one pipeline.
  - `ai/graph.py` split into `state.py`, `nodes.py`, `graph.py`; new `agents.py` provides the single primary agent; `runtime.py` uses it.
  - `ai/tools.py` -> `app/conversational_ai/tools/chatbot_tools.py` (all 8 tools preserved, existing constructor/fakes compatible).
  - `ai/router.py` -> `app/api/v1/ai_chat.py`; dependencies in `app/dependencies.py`; `ai.router` shim keeps override identity.
  - `ai/streaming.py` -> `app/conversational_ai/streaming/__init__.py`; `ai/rate_limit.py` -> `app/conversational_ai/rate_limit.py`.
- **Tests relocated** into `tests/{conversational_ai,api,retrieval,recommendation,helpers,integration}` with `tests/conftest.py` path setup; `BASE_DIR` in moved recommendation tests corrected to `parents[2]`. No test was removed.
- **Repo hygiene:** `.gitignore` added (secrets, `venv/`, caches, logs). `.env.example` sanitized: `GEMINI_API_KEY=<your-gemini-api-key>` placeholder only.
- **Artifacts documentation:** `artifacts/README.md`, `artifacts/manifest.json`, and five component READMEs (`preference`, `collaborative`, `two_tower`, `context`, `ranking`) map the five ML components without moving any binary.
- **Verifier:** `scripts/verify_phase1.py` added; latest run 10/10 PASS (see section 10).

---

## 3. ML Preservation

- **Five ML components preserved and mapped without moving binaries:** preference, collaborative, two-tower, context, ranking. Mapping documented in `artifacts/README.md`, `artifacts/manifest.json`, and the five component READMEs.
- **Protected artifact hashes:** 26 protected files recorded in `outputs/phase_6_1/e1/baseline_hashes_before.json`; `scripts/verify_phase1.py` recomputed all 26 SHA-256 hashes and all match. `tests/recommendation/test_e1.py::test_baseline_artifacts_unchanged` also passes in the full suite.
  - `ml/deep_learning/{config,dataset,negative_sampling,ncf_model,train_ncf,evaluate_ncf,inference,e1_experiment}.py`
  - `ml/evaluation/ranking_utils.py`, `ml/evaluation/PHASE_5_EVALUATION_REPORT.md`, `ml/evaluation/PHASE_6_1_AUDIT_AND_IMPROVEMENT_PLAN.md`
  - `models/deep_learning/*` (4 checkpoints/metadata), `outputs/deep_learning/*` (6 CSVs)
  - `datasets/processed/{train_interactions,test_interactions,ranking_model_evaluation,restaurant_ranking_features,users,restaurants}.csv`
- **No retraining, re-embedding or re-indexing** was performed. Preprocessing, encoders, loading/inference code, evaluation logic and historical metrics are unchanged.
- **Historical metric snapshots retained** (examples, not recomputed):
  - CF comparison: User-Based CF NDCG@5 0.0397, Item-Based CF 0.0454, MF 0.0363, Hybrid 0.0380 (76 users).
  - Phase 6.1 E1 selection: `E1b_k4`, validation NDCG@5 0.2753, validation AUC 0.5819.
- **NCF adapter:** `ncf_best.pt` uses a synthetic vocabulary (`U001..U100` / `R001..R050`); live ObjectIds receive the honest `user_not_in_model_vocabulary` / structured fallback with `ml_used=false` (verified by `verify_phase1.py` "NCF adapter fallback" check). The model was not retrained.
- **Single pipeline reuse:** `RecommendationPipeline` wraps candidate generation, knowledge retrieval (`VectorAdapter.retrieve`), NCF scoring (`MLAdapter.rank`) and ranking (`rank_structured` / `rank_with_ml` / fallback helpers); all 8 chatbot tools delegate to it (verified: "8 tools reuse RecommendationPipeline").
- **Offline evaluation harness retained:** `tests/integration/eval_ai_offline.py` ran earlier with offline fixtures: intent 1.0, tool F1 1.0, faithfulness 1.0, robustness 11/11. This is an offline fixture run, not live Gemini quality evaluation.

---

## 4. Gemini Connectivity

Evidence file: `PHASE_2_GEMINI_CONNECTIVITY_REPORT.md`; diagnostic: `scripts/test_gemini_connectivity.py`.

### 4.1 Configuration inspected (metadata only; no key values)

- `.env` present in project root; keys present: `MONGO_URI`, `GEMINI_API_KEY`, `GEMINI_API_PROJECT_NAME`, `GEMINI_PROJECT_NUMBER`, `AI_INTERNAL_SECRET`. `GEMINI_MODEL` is not set; project default `gemini-3.5-flash` is used via `AISettings.gemini_model`.
- Key hygiene checks passed (present, length 53, no whitespace/quotes/control chars, no proxy configured; key not printed).
- Effective production settings: `gemini_model='gemini-3.5-flash'`, `gemini_timeout_seconds=30.0`, `gemini_max_retries=1`, `gemini_max_output_tokens=1400`, `gemini_thinking_budget=None` (provider default thinking).
- Installed versions: `google-genai 3.12.0`, `langchain-google-genai 4.6.1`, `langchain-core 1.9.6`, `langgraph 1.3.6`, `httpx 0.29.0`, `tenacity 9.1.4`, `pydantic 2.14.2`. No dependency upgrades were made.
- Network pre-check (not treated as API success): DNS OK 113.3 ms, TCP :443 OK 53.8 ms, TLSv1.3 OK 64.9 ms.

### 4.2 Live layered result — final full run 2026-12-26T04:21:51Z

Prompt: `Reply with exactly: GEMINI_OK`. Model requested: `gemini-3.5-flash`.

| Layer | Path | Result | HTTP | Response text | Duration |
|---|---|---|---|---|---|
| A1 | Direct REST `POST /v1beta/models/gemini-3.5-flash:generateContent` via `httpx` | **SUCCESS** | 200 | `GEMINI_OK` | 39,483.8 ms |
| A2 | Direct `google-genai` SDK (`genai.Client(...).models.generate_content`) | **SUCCESS** | 200 | `GEMINI_OK` | 8,774.4 ms |
| B | `langchain_google_genai.ChatGoogleGenerativeAI.invoke` | **SUCCESS** | 200 | `GEMINI_OK` | 15,502.4 ms |
| C | Existing project LLM factory (`GeminiClient._default_model_factory`) | **SUCCESS** (attempt 2) | 200 | `GEMINI_OK` | 14,005.7 ms (attempt 1: 504 `DEADLINE_EXCEEDED` at 29,905.4 ms) |
| C2 | Existing `GeminiClient.ping()` | transient failure | 503 | `service_unavailable` (`GoogleAPIError`) | 2,712.6 ms |
| D | Minimal LangGraph `StateGraph` node calling the same model | **SUCCESS** | 200 | `GEMINI_OK` | 37,385.6 ms |

Final diagnostic line: `RESULT: SUCCESS ... actual Gemini response via A1-rest: 'GEMINI_OK' in 39483.8 ms (model=gemini-3.5-flash)`.

- Earlier diagnostic runs exposed provider-side transient 503 `UNAVAILABLE` / 504 `DEADLINE_EXCEEDED` and slow Gemini 3 thinking consuming a small output cap. The diagnostic was corrected to allow visible output (`maxOutputTokens=512`) and set `thinkingBudget=0` for `gemini-3*` models in layers A1/A2/B/D (mirroring existing `ping()` logic). The model/provider were not changed.
- **Failure classification verified live without production changes:**
  - Invalid model id -> HTTP 404 `NOT_FOUND`, category `invalid_model` (model list returned; includes `gemini-3.5-flash`).
  - Bogus key via process env override -> A1 HTTP 400 `INVALID_ARGUMENT` / A2 `ClientError`, category `invalid_api_key`.
  - Transient paths observed live: HTTP 503/504 (`http_5xx_server_error`), read timeout, HTTP 429 `RESOURCE_EXHAUSTED`.
- **Proof TCP success is not treated as API success:** the diagnostic only reports success after a real response text is returned by the API layer; earlier TCP-success runs correctly reported failure while API calls timed out.

### 4.3 Free-tier quota exhaustion after the successful run

The next live call returned HTTP **429** `RESOURCE_EXHAUSTED`:

> `Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 20, model: gemini-3.6-flash, description: Generate content requests per day limit exceeded on Free Tier.`

- The API reports the requested `gemini-3.5-flash` as served by `gemini-3.6-flash`; the free-tier limit is 20 requests/day and was consumed by diagnostic calls (failed 503/504 attempts also count against quota).
- Consequence: Phase 2 requirement is met (actual `GEMINI_OK` printed by independent diagnostic and by all LangChain layers), but further live Gemini calls were quota-blocked and any later live smoke test must be reported **NOT VERIFIED**, not mocked.
- No key value appears in the diagnostic output or reports.

---

## 5. LangChain

- **Library path:** `langchain_google_genai.ChatGoogleGenerativeAI` (4.6.1) on `langchain-core` 1.9.6, created lazily by `GeminiClient._default_model_factory(model_name, api_key, timeout, max_output_tokens, thinking_budget)` inside `app/conversational_ai/llm/gemini_client.py`.
- **Structured outputs:** `with_structured_output(LLMExtraction, include_raw=True)` for intent/preference extraction and `with_structured_output(LLMReply, include_raw=True)` for the grounded reply. Chains are cached per structured-output kind and built lazily.
- **Prompts:** `EXTRACTION_SYSTEM_PROMPT` and `REPLY_SYSTEM_PROMPT` live in `app/conversational_ai/prompts/instructions.py`; extraction receives today's ISO date, message, known cities, previous preferences/recommendations, recent messages, client context and last intent; reply receives the grounded workflow context (preferences, ranked cards, RAG excerpts, limitations, tool errors).
- **Validation and usage:** parsed output is validated as `LLMExtraction` or `LLMReply` Pydantic models; token usage is read from `raw.usage_metadata` (`prompt_tokens`, `completion_tokens`, `total_tokens`) and merged into `metadata.token_usage`; per-call latency is measured and recorded.
- **Timeouts, retries, errors (sync and async):**
  - Sync: `_invoke_structured` calls `chain.invoke(messages)` with bounded attempts (`gemini_max_retries + 1`), sleeps `min(0.4 * 2**attempt, 1.5)` between retryable failures.
  - Async: `aextract`/`agenerate_reply` -> `_ainvoke_structured` awaits `chain.ainvoke(messages)` inside `asyncio.wait_for(..., timeout=gemini_timeout_seconds)` with non-blocking `await asyncio.sleep(...)` backoff. If a chain has no `ainvoke`, it falls back to `asyncio.to_thread(chain.invoke, messages)`. The event loop is never blocked by provider calls.
  - Errors are classified into `GeminiUnavailableError` (HTTP 503 `ai_unavailable`) with safe reasons: `network_timeout`, `invalid_api_key`, `quota_exceeded`, `invalid_model_output`, `service_unavailable`, etc. Non-retryable errors (e.g. invalid key) are attempted once; retryable errors (transient timeout/5xx/429/invalid output) are bounded by `gemini_max_retries`. Shared helpers `_parse_structured_result`, `_structured_messages`, `_extract_request` keep sync and async paths identical.
  - No raw exception text, URL or key is included in user-facing errors; tests assert the key is never present in exception text or public envelopes.
- **`ping()` / diagnostics:** `ping()` calls the model with a small output cap, `min(gemini_timeout_seconds, 20.0)` timeout, `thinking_budget=0` for `gemini-3*` models, no retry; returns `ok`, `reason`, `model`, `latency_ms`, `usage`, `error_type` (never response text or keys). `diagnostics()` reports configuration, credential presence/source, TCP reachability and LangChain version.
- **Async parity tests:** fake-model tests assert `ainvoke` is used (sync `invoke` never called) on the async path, retries/quota/timeout/invalid-output behavior, usage/model-factory arguments, and no secret leakage; a full API test runs `/ai/chat` and `/ai/chat/stream` through the real `GeminiClient` with an injected fake `model_factory`.

---

## 6. LangGraph

- **Single primary agent/graph:** `build_primary_agent` in `app/conversational_ai/agents.py` wraps the one graph built by `build_graph(deps, checkpointer)` in `app/conversational_ai/graph.py`. The runtime holds no second workflow or engine.
- **State and dependencies:** typed `ChatState` (`app/conversational_ai/state.py`) and `GraphDependencies(settings, repo, llm, vector_adapter, ml_adapter, availability_client, today_fn, now_fn)`.
- **13 nodes:** `receive_message`, `load_context`, `classify_intent`, `clarify`, `discover`, `personalized`, `details`, `availability`, `explain`, `booking`, `general`, `generate_response`, `finalize`.
- **Routing:** `classify_intent` performs Gemini structured extraction, deterministically merges preferences (`merge_preferences`), and `choose_route` selects one of 8 conditional route handlers (`clarify`, `discover`, `personalized`, `details`, `availability`, `explain`, `booking`, `general`) across 12 intents. Missing required location triggers the clarification gate. The `booking` route only returns existing booking guidance/URLs; it never creates bookings or payments.
- **Deterministic safety net:** if reply generation fails, `generate_response` records `reply_generation_failed` in `metadata.errors`, sets `metadata.degraded=true`, and returns a deterministic grounded fallback draft built from verified cards/preferences.
- **Dual-mode LLM nodes (Phase 3):** `classify_intent` and `generate_response` are registered as `RunnableLambda(sync_fn, afunc=async_fn, name=...)`:
  - `graph.invoke` / `graph.stream` use the sync node -> `deps.llm.extract` / `deps.llm.generate_reply`.
  - `graph.ainvoke` / `graph.astream` await the async node -> `deps.llm.aextract` / `deps.llm.agenerate_reply` when available, else `asyncio.to_thread` to the sync method (so sync-only `ScriptedLLM` test fakes still work).
  - Other nodes remain sync functions wrapped by `_timed`; LangGraph runs them in its executor on async paths. `_timed_async` and `_stamp_latency` (`app/conversational_ai/nodes.py`) stamp per-node latency identically for sync and async.
  - Sync/async parity test confirms identical intent, message, preferences, cards, token usage, errors and latency keys for the same scripted turn.
- **Checkpointing and memory:** compiled graph uses a checkpointer (MongoDB in production; `InMemorySaver` in tests) with `thread_id = conversation_id` and `recursion_limit = 40`. `load_context` reads prior conversation state/messages; `ConversationStore` verifies ownership before checkpoint access, persists public turns to `ai_conversations` with TTL, and delete removes history + checkpoint records.
- **Cancellation:** async streaming runs `graph.astream(..., stream_mode="updates")` in a producer task; on client disconnect the producer task is cancelled (cancelling any in-flight Gemini call) and the conversation lock is released in `finally`.
- **Runtime surface:** `AIRuntime` exposes sync `chat` / `stream_chat` and async `achat` / `astream_chat` (`astream_chat` is awaitable and returns an async iterator). Shared helpers (`_resolve_conversation_id`, `_turn_payload`, `_turn_config`, `_persist_response`, `_log_turn_completed`, `_complete_turn`) keep sync and async behavior consistent.

---

## 7. AI Tools

`TOOL_NAMES` in `app/conversational_ai/tools/chatbot_tools.py` — 8 controlled, read-only tools. Every input uses a strict Pydantic model (`extra="forbid"`); no tool accepts a user id (identity is bound from the server-verified `X-User-Id` header); calls are deduplicated per turn; tools delegate to the single `RecommendationPipeline`. No tool creates, updates or cancels bookings/payments and none exposes raw DB queries to the LLM.

| # | Tool | Purpose | Key inputs |
|---|---|---|---|
| 1 | `search_restaurants` | Verified catalogue search with hard filters via `RestaurantRepository.search_restaurants` | city, area, cuisines (<=8), budget min/max, keyword, limit 1..50 |
| 2 | `get_personalized_recommendations` | Existing NCF scores or honest fallback metadata (`ml_used=false`) | candidate ids 1..50, has_history, fallback_scores |
| 3 | `retrieve_restaurant_knowledge` | Conditional Atlas RAG evidence via `VectorAdapter.retrieve` | query <=500, limit 1..10, restaurant_id, city, source_type, min_score |
| 4 | `get_restaurant_details` | Verified DB details / menu / slot configuration | restaurant reference 1..160 |
| 5 | `get_menu_details` | Authoritative menu for a verified restaurant; reuses cached details; filters by `query`/`veg_only`; returns safe fields and counts | restaurant_reference 1..160, query <=80, veg_only, max_items 1..50 (default 20) |
| 6 | `check_restaurant_availability` | Read-only live slots via Node bridge -> existing availability logic | branch_slug, valid ISO date, guests 1..50, table_type |
| 7 | `get_user_preferences` | Authenticated user's own history/context | none |
| 8 | `get_recommendation_explanation` | Explain a previously recommended restaurant using prior reason/matched preferences/ranking mode | restaurant reference, prior reason/matched preferences/ranking mode |

- Tool schemas, cache reuse, menu filtering and "found:false" empty-result behavior are covered by existing comprehensive tests in `tests/conversational_ai/` (all passing).
- `verify_phase1.py` check "single pipeline + 8 tools" confirms all 8 tools reuse `RecommendationPipeline`.
- The LLM only produces validated structured extraction and grounded reply text; the deterministic router selects which bounded tool(s) run. No arbitrary DB queries are generated by the LLM.

---

## 8. RAG

- **Vector architecture preserved:** source application DB is separate from vector DB `BMT_Vector`; vector collection `knowledge_chunks`; embedding model `intfloat/multilingual-e5-small`; 384 dimensions; existing Atlas index `knowledge_chunks_vector_index` (check output: `dims=384, BMT_Vector.knowledge_chunks, index=knowledge_chunks_vector_index`). No re-embedding or re-indexing was performed.
- **Prefixes preserved:** E5 embeddings in `app/retrieval/embeddings.py` use `query: ` for queries and `passage: ` for documents (constant contract checked by tests and verifier).
- **Independent worker preserved:** `python -m workers.vector_sync.worker` delegates to `app.retrieval.cli`; `--help` exit 0; change-stream checkpointing and graceful shutdown behavior/tests remain intact (`tests/retrieval/test_vector_change_stream.py`, `test_vector_indexing.py`, `test_vector_chunking.py`, `test_vector_embedding.py`).
- **Conditional use in chat:** RAG runs only when `AI_RAG_ENABLED=true` and soft preferences exist, or for recommendation explanations. Retrieved excerpts are bounded in the reply context and never create restaurant cards or override verified listing fields; untrusted excerpts are labelled as knowledge excerpts with limitations when RAG is unavailable/empty.
- **Grounding and honest degradation:** reply context includes verified ranked cards, RAG excerpts, error codes as limitations, and `metadata` records `rag_used`, `rag_attempted`, `rag_empty`, `degraded`, `errors`. RAG failure adds `rag_unavailable` limitation and marks degradation without inventing facts.
- **RAG adapter contract unchanged:** `app/retrieval/rag_adapter.py` (formerly `ai/vector_adapter.py`) keeps its retrieval interface, score threshold and filtering behavior; `tests/retrieval/*` and AI graph/core tests cover the contract (all 340 Python tests pass).

---

## 9. Streaming

### 9.1 SSE frames (FastAPI -> Node -> browser)

Canonical helpers: `app/conversational_ai/streaming/__init__.py` (`sse_event`, `iter_text_chunks`, `encode_sse_events`, `encode_sse_events_async`, `parse_sse_frame`, `STATUS_LABELS`, `status_label`).

| Frame | Data | When |
|---|---|---|
| `event: status` | `{stage, status, label}` | `accepted` / `started` at stream start; then one real `completed` status per LangGraph node update from `graph.astream(..., stream_mode="updates")` (or `graph.stream` on sync path) for stages present in `STATUS_LABELS`; invoke-only test graphs fall back to `accepted` + `finalize` |
| `event: restaurant` | `{index, recommendation}` | after finalization/persistence, one per ranked card |
| `event: token` | `{token, index}` | after finalization/persistence, lossless chunks from `iter_text_chunks` (max 4 words / 48 chars; `"".join(tokens) == done.message`) |
| `event: done` | full `ChatResponse` envelope | final frame on success, emitted exactly once |
| `event: error` | `{success:false, code, message}` | workflow failure after the stream opened |
| `: keep-alive` | SSE comment line | emitted when no real node update arrives within `STREAM_HEARTBEAT_SECONDS` (10 s), via `asyncio.wait_for(queue.get(), timeout=...)` on the async path and thread queue timeout on sync path |

### 9.2 Honest semantics and safety

- Status frames are real LangGraph node updates, never fabricated progress.
- `token` frames are lossless incremental delivery of the **already-finalized, validated and persisted** grounded reply. They are **not** provider-token-level streaming from Gemini. This guarantees streamed text, persisted conversation assistant message, and `done` envelope never diverge.
- No chain-of-thought or hidden reasoning is emitted; status labels are fixed user-friendly stage descriptions; provider errors are reduced to safe codes/messages.
- No duplicate `done` or duplicate final frames; on async disconnect the producer task is cancelled and the lock released; the frontend treats an abort as user-stop (keeps partial reply, no error).

### 9.3 Timeout budget alignment (Phase 3 verified integration fix)

Worst-case FastAPI turn: 2 LLM calls x 2 attempts (`gemini_max_retries=1`) x 30 s (`gemini_timeout_seconds`) + 0.4 s backoff + ~19 s overhead <= ~140 s. Gemini health probe <= ~25 s (20 s ping cap + 3 s TCP probe + overhead).

| Tier | Setting | Value |
|---|---|---|
| Python AI service | `gemini_timeout_seconds` / `gemini_max_retries` | 30.0 s / 1 |
| Node backend (`env.js`, `chat.service.js` fallbacks, `.env.example`, local `.env`) | `AI_CHAT_TIMEOUT_MS` | 140000 ms |
| Node backend | `AI_STREAM_TIMEOUT_MS` | 145000 ms |
| Node backend | `AI_HEALTH_TIMEOUT_MS` | 30000 ms |
| React frontend (`aiChat.service.js`) | `AI_CHAT_TIMEOUT_MS` / `AI_STREAM_TIMEOUT_MS` | 150000 ms / 155000 ms (intentionally above Node so the proxy's normalized timeout error reaches the browser) |

Node proxy (`Bookmytable-Backend/src/modules/ai/chat.service.js`, `controllers/chat.controller.js`):
- Forwards raw upstream SSE bytes without buffering, sets `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`, flushes headers on upstream open, applies `res.write`/`drain` backpressure, aborts the upstream request when the browser disconnects.
- Pre-open failures map to the same JSON error contract as `/chat`; upstream drop/timeout mid-stream appends a final `event: error` frame; HTTP 401/403 from upstream surface as 503 so users are not logged out; downstream numeric `AbortError` (`code === 20`) is mapped to timeout/closed correctly.

React (`Bookmytable-Frontend/web/src/services/aiChat.service.js`, `hooks/useAiChat.js`, `components/ai/AiChatWidget.jsx`):
- `fetch` + `ReadableStream` + `TextDecoder` + `AbortController` because the route is POST with a JSON body. Handles CRLF, partial frames, multi-line `data:`, heartbeats/comments, error normalization. Stop button replaces send while streaming; live `status.label` drives the typing indicator; JSON fallback only when transport fails before any stream event with no HTTP status (`NETWORK_ERROR`, `AI_STREAM_UNSUPPORTED`, 405/501, 404 non-conversation); HTTP 429/503/504 and `CONVERSATION_NOT_FOUND` are reported directly and never retried through JSON; no fake streaming.

---

## 10. Tests

All automated tests are isolated/in-process with fakes; none contacts live MongoDB, Atlas, Redis, Gemini, or a running Node server. The only live provider evidence is the Phase 2 diagnostic in section 4.

### 10.1 Exact final commands and results

| Area | Working directory | Command | Result |
|---|---|---|---|
| Python full suite | `bookmytable-recommendation` | `.\venv\Scripts\python.exe -m pytest -q` | **340 passed in 76.23s (0:01:16)** |
| Phase 1 verifier | `bookmytable-recommendation` | `.\venv\Scripts\python.exe scripts\verify_phase1.py` | **10/10 checks passed** |
| Worker CLI | `bookmytable-recommendation` | `.\venv\Scripts\python.exe -m workers.vector_sync.worker --help` | exit 0, usage printed (verified after Phase 3 changes) |
| Offline eval harness (earlier run, offline fixtures) | `bookmytable-recommendation` | `.\venv\Scripts\python.exe tests\integration\eval_ai_offline.py` | ran; intent 1.0, tool F1 1.0, faithfulness 1.0, robustness 11/11 |
| Node AI proxy tests | `Book-My-Table\Bookmytable-Backend` | `node --test --test-concurrency=1 tests/ai.chatbot.proxy.test.mjs` | **tests 34, pass 34, fail 0**, exit 0 (duration ~7.48 s) |
| React AI service + widget tests | `Book-My-Table\Bookmytable-Frontend\web` | `npx vitest run src/services/aiChat.service.test.js src/components/ai/AiChatWidget.test.jsx` | **Test Files 2 passed (2), Tests 33 passed (33)** (21 service + 12 widget), duration 22.77 s |

Python suite collection breakdown (340 total): `tests/conversational_ai` 105, `tests/api` 89, `tests/retrieval` 84, `tests/recommendation` 62.
- Baseline before Phase 1: 327 passed (325 pre-move + 2 tests from `tests/retrieval/test_vector_embedding_real.py` now collected in the full suite).
- Phase 3 added 13 tests: 12 in `tests/conversational_ai/test_ai_async.py` + 1 auth-ordering regression test in `tests/api/test_ai_api.py` (pre-existing 327 + 13 = 340).
- No test was removed.

`scripts/verify_phase1.py` final output summary:
- canonical imports: 50 modules import
- legacy shim identity: 34 shims + 7 identity checks
- no legacy imports in `app/`/`workers/`
- FastAPI: `/health=200`, 7 OpenAPI paths
- vector contract constants: `intfloat/multilingual-e5-small`, dims=384, `BMT_Vector.knowledge_chunks`, index `knowledge_chunks_vector_index`
- single pipeline + 8 tools reuse `RecommendationPipeline`
- NCF adapter fallback: `ml_used=False`, `fallback=user_not_in_model_vocabulary`
- protected artifact hashes: 26 protected files match baseline SHA-256
- worker CLI `--help`: exit=0
- artifacts docs: 8 files present

### 10.2 New Phase 3 tests (`tests/conversational_ai/test_ai_async.py`, 12 tests)

1. `test_gemini_aclient_uses_ainvoke_retries_transient_and_returns_usage` — async `ainvoke` path, transient retry, usage, latency, model-factory args, sync `invoke` never called.
2. `test_gemini_aclient_hard_timeout_is_structured_and_never_leaks_key` — `asyncio.wait_for` hard timeout -> structured `network_timeout` 503, safe public envelope, no key leak.
3. `test_gemini_aclient_non_retryable_error_fails_once_without_leaking_secret` — invalid key attempted once even with `max_retries=3`, safe message.
4. `test_gemini_aclient_invalid_output_and_quota_are_bounded_retries` — bounded retries for invalid structured output and 429 quota.
5. `test_graph_dual_mode_sync_and_async_produce_same_response` — sync `graph.invoke` vs async `graph.ainvoke` parity.
6. `test_graph_astream_emits_real_node_updates_in_execution_order` — `graph.astream(stream_mode="updates")` node order (`receive_message`, `load_context`, `classify_intent`, ..., `discover`, ..., `generate_response`, `finalize`).
7. `test_runtime_achat_persists_continues_and_enforces_ownership` — `achat` persistence, continuation, ownership rejection without LLM call.
8. `test_runtime_achat_surfaces_structured_llm_errors` — structured `GeminiUnavailableError` propagation, sanitized public error, no conversation persisted.
9. `test_astream_chat_emits_real_status_heartbeats_tokens_and_done_once` — real status stages, heartbeats, token join == message, `done` once, persistence.
10. `test_astream_chat_cancels_producer_and_releases_lock_on_disconnect` — disconnect cancels producer/graph task and releases lock.
11. `test_sse_route_emits_keepalive_comments_and_real_events` — HTTP SSE body includes `: keep-alive` comments and real events via `encode_sse_events_async`.
12. `test_api_async_chat_and_stream_await_real_gemini_aclient` — full API `/ai/chat` and `/ai/chat/stream` through real `GeminiClient.aextract`/`agenerate_reply` with fake `model_factory`; asserts async `ainvoke` used, sync never used, token usage, statuses, lossless tokens, no errors.

### 10.3 Auth-before-runtime regression test (`tests/api/test_ai_api.py`)

- `test_rejected_auth_does_not_initialise_runtime` — with no dependency override, `AI_INTERNAL_SECRET` from env, and `dependencies.get_shared_runtime` replaced by a probe that records/raises: missing/wrong secret on `/ai/chat`, `/ai/chat/stream`, `/ai/conversations/{id}` GET/DELETE and `/ai/health` returns `401 unauthorized` and probe call list stays empty; with the correct secret the request reaches runtime resolution (probe called once -> `503 ai_not_configured` from the probe's configuration error). Proves rejected auth never constructs the runtime.

### 10.4 Node and frontend test notes

- Node proxy suite (`tests/ai.chatbot.proxy.test.mjs`) covers SSE raw forwarding, pre-open JSON error mapping, post-open upstream socket drop, mid-stream upstream error passthrough, `AI_TIMEOUT` frame on stall after open, upstream abort on browser disconnect, health probe restricted to admin, secret/user header forwarding, timeout env parsing, and existing chat flows. This test file is not included in the Backend `package.json` `"test"` script and must be run directly as shown above. The test file sets its own env timeouts (1000/1200/700 ms) for a fake upstream; it asserts those env values are parsed.
- Vitest: `aiChat.service.test.js` (21 tests) covers JSON/stream clients, SSE parser edge cases (heartbeats, split CRLF, multi-line data), `done` once, error normalization, conversation delete, health, timeout error helpers; `AiChatWidget.test.jsx` (12 tests) covers launcher/panel, streaming status label, stop button, partial reply retention, error/retry, streaming toggle fallback rules. In the earlier implementation round the full frontend suite was 5 files / 49 tests passing and `npm run build` succeeded (26.37 s, chunk-size warning only); the final Phase 3 verification ran the two AI suites (33 tests).

---

## 11. Live Smoke Tests

**Work was paused before Phase 4 live smoke tests were executed.** No live smoke test result is claimed as passed except the Phase 2 Gemini diagnostic in section 4.

| Smoke check | Status | Notes |
|---|---|---|
| Independent Gemini diagnostic (layers A1/A2/B/C/D) | **PASSED** (2026-12-26T04:21:51Z) | Actual `GEMINI_OK` responses; see section 4 |
| Real-process FastAPI `GET /health` (uvicorn using project `.env`) | **NOT VERIFIED** | Not run in this round (in-process verifier `/health=200` is automated, not live smoke) |
| Real-process `GET /ai/health` (no probe) | **NOT VERIFIED** | Not run |
| Real-process auth checks (missing/wrong secret, bad `X-User-Id`) | **NOT VERIFIED** | Covered in-process by automated API tests; not exercised against a running server |
| Live `GET /ai/health?probe=gemini` | **NOT VERIFIED** | Expected quota-blocked (429) after daily free-tier exhaustion; not attempted |
| Live `POST /ai/chat` with real Gemini (test user) | **NOT VERIFIED** | Free-tier quota exhausted (20 req/day, 429 `RESOURCE_EXHAUSTED`); not attempted |
| Live `POST /ai/chat/stream` SSE with real Gemini | **NOT VERIFIED** | Quota-blocked; not attempted |
| Node backend live proxy `/api/ai/*` -> FastAPI | **NOT VERIFIED** | Services not started |
| MongoDB Atlas live connectivity / checkpoint / conversation persistence | **NOT VERIFIED** | Not exercised live |
| Node availability bridge (`check_restaurant_availability`) live call | **NOT VERIFIED** | Services not started |
| React browser E2E (chat, streaming, stop, conversation history/delete) | **NOT VERIFIED** | Not run |

Reason summary: (1) user requested pause before live smoke execution, (2) Gemini free-tier daily quota was exhausted by Phase 2 diagnostic calls (HTTP 429; see section 4.3). These must remain NOT VERIFIED until quota resets/billing is raised and the stack is started for a real smoke run.

---

## 12. Remaining Issues

1. **Live end-to-end chatbot with real Gemini is NOT VERIFIED.** Only the Phase 2 diagnostic has real provider evidence. Free-tier quota (20 requests/day, `gemini-3.6-flash` served model) was exhausted; rerun the live smoke checks after quota reset or quota/billing adjustment.
2. **Phase 4 live smoke tests were not executed** (paused): real-process FastAPI, Node proxy, MongoDB Atlas, availability bridge, and browser E2E remain unverified live.
3. **Provider latency/transient errors remain real:** observed ~9-39 s latency and transient 503/504 from `gemini-3.5-flash`; production timeout/retry (`30 s`, `1` retry) plus aligned Node/frontend budgets (140/145/150/155 s) are intentional bounded behavior, not guaranteed success.
4. **`token` SSE frames are not provider-token streaming.** They are lossless chunks of the finalized, validated, persisted reply emitted after finalization. Live workflow `status` frames are real LangGraph node updates. If true token streaming is later required, it needs a different validated generation/streaming design and updated persistence semantics.
5. **In-process Python rate limiter is per worker/process** and resets on restart; it is a backstop behind Node's limiter, not a distributed quota store. Multi-worker deployments need a shared store (Redis/Atlas) or gateway enforcement.
6. **NCF vocabulary limitation:** `ncf_best.pt` uses synthetic ids (`U001..U100`, `R001..R050`); live users/restaurants get the honest fallback (`ml_used=false`, `user_not_in_model_vocabulary`). Retraining/remapping on real ids is a separate ML task and was intentionally not done (preserves trained artifacts/metrics).
7. **Legacy shims retained:** `ai/*` and `vector/*` remain as compatibility shims (no logic); removing them would be a breaking change and was intentionally avoided.
8. **Pre-existing directional import:** `app/recommendation/preferences.py` imports `LLMExtraction` from `app.conversational_ai.schemas` (harmless union schema, noted in Phase 1 report).
9. **Node AI proxy test is run directly** (`tests/ai.chatbot.proxy.test.mjs`) and is not part of `package.json` `"test"`; CI should add it explicitly.
10. **Local `.env` edits in `Book-My-Table/Bookmytable-Backend/.env`:** only AI timeout values were added/updated (`AI_CHAT_TIMEOUT_MS=140000`, `AI_STREAM_TIMEOUT_MS=145000`, `AI_HEALTH_TIMEOUT_MS=30000`); secrets were not modified or printed. This is a local, untracked config file (excluded by ignore rules).
11. **Live quality evaluation with real Gemini** (intent/extraction accuracy, RAG relevance, faithfulness on a consented query set) has not been run; the offline harness metrics are fixture-based only.

---

## 13. Changed Files

No git repository exists in the workspace; all changes are working-tree files. Only `bookmytable-recommendation/` and the verified chatbot integration files in `Book-My-Table/` were modified.

### 13.1 Phase 3 changes (this round)

| Project | Path | Change |
|---|---|---|
| bookmytable-recommendation | `app/conversational_ai/llm/gemini_client.py` | Added async `aextract` / `agenerate_reply`, `_ainvoke_structured` (`chain.ainvoke` + `asyncio.wait_for` timeout, bounded non-blocking retries, sync fallback via `asyncio.to_thread`), shared `_parse_structured_result` / `_structured_messages` / `_extract_request`; `LLMClient` protocol extended with async methods; module docstring updated |
| bookmytable-recommendation | `app/conversational_ai/nodes.py` | Added `_stamp_latency` and `_timed_async`; exported `_timed_async`; sync `_timed` now delegates latency stamping |
| bookmytable-recommendation | `app/conversational_ai/graph.py` | Refactored LLM nodes into shared sync/async helpers (`_extract_inputs`, `_apply_extraction`, `_prepare_generation`, `_apply_reply_result`, `_reply_failure`, error classification); added `classify_intent_async` / `generate_response_async`; registered `classify_intent` and `generate_response` as dual-mode `RunnableLambda(sync, afunc=async)` so `invoke/stream` use sync LLM and `ainvoke/astream` await async LLM |
| bookmytable-recommendation | `app/conversational_ai/runtime.py` | Added `achat`, `astream_chat` + `_astream_turn` (async ownership check, `graph.astream(stream_mode="updates")` producer task + `asyncio.Queue`, heartbeat via `asyncio.wait_for`, status events, cancellation + lock release on disconnect); shared turn helpers `_resolve_conversation_id`, `_turn_payload`, `_turn_config`, `_log_chat_error`, `_log_chat_unexpected_error`, `_persist_response`, `_log_turn_completed`, `_complete_turn`; added `peek_shared_runtime()` (no lazy init) and exported it |
| bookmytable-recommendation | `app/conversational_ai/streaming/__init__.py` | Added `_encode_event_item` and `encode_sse_events_async`; exported it |
| bookmytable-recommendation | `app/api/v1/ai_chat.py` | `POST /ai/chat` and `POST /ai/chat/stream` made `async def`; await `achat` / `astream_chat` when available, sync fallback via `asyncio.to_thread` + `_aiter_sync` for stub test runtimes; SSE uses `encode_sse_events_async`; `_auth` dependency reordered before `runtime` in all five routes |
| bookmytable-recommendation | `app/dependencies.py` | `require_internal_secret` no longer depends on `Depends(get_ai_runtime)`; resolves expected secret from dependency override / peeked shared runtime / env+`.env` `AI_INTERNAL_SECRET` without runtime init; auth-before-runtime |
| bookmytable-recommendation | `tests/conversational_ai/test_ai_async.py` | **New** — 12 async LLM, dual-mode graph, async runtime, SSE/cancellation/API tests (fake `model_factory`) |
| bookmytable-recommendation | `tests/api/test_ai_api.py` | Added `test_rejected_auth_does_not_initialise_runtime` regression test |
| Book-My-Table | `Bookmytable-Backend/src/config/env.js` | AI timeout defaults updated: `AI_CHAT_TIMEOUT_MS=140000`, `AI_STREAM_TIMEOUT_MS=145000`, `AI_HEALTH_TIMEOUT_MS=30000` with budget rationale comment |
| Book-My-Table | `Bookmytable-Backend/src/modules/ai/chat.service.js` | Timeout fallbacks aligned to 140000 / 145000 / 30000 ms with rationale comment |
| Book-My-Table | `Bookmytable-Backend/.env.example` | Documented timeouts updated to `AI_CHAT_TIMEOUT_MS=140000`, `AI_STREAM_TIMEOUT_MS=145000`, `AI_HEALTH_TIMEOUT_MS=30000` |
| Book-My-Table | `Bookmytable-Backend/.env` | Local config: `AI_CHAT_TIMEOUT_MS=140000`, added `AI_STREAM_TIMEOUT_MS=145000`, `AI_HEALTH_TIMEOUT_MS=30000` (secrets untouched/not printed) |
| Book-My-Table | `Bookmytable-Frontend/web/src/services/aiChat.service.js` | Client timeout constants: `AI_CHAT_TIMEOUT_MS=150000`, `AI_STREAM_TIMEOUT_MS=155000` with comment (client > Node budgets) |

### 13.2 Phase 1 changes (architecture restructure) — summary

| Project | Paths | Change |
|---|---|---|
| bookmytable-recommendation | `app/**` (new canonical packages listed in section 1.1), `app/main.py`, `app/dependencies.py`, `app/config.py`, `app/db.py`, `app/schemas.py` | Canonical modules created/moved/split; app assembly slimmed; shims kept |
| bookmytable-recommendation | `ai/**`, `vector/**` | Converted to thin forwarding shims (34 shims); dedicated shims for `ai/rate_limit.py`, `ai/streaming.py` |
| bookmytable-recommendation | `workers/vector_sync/worker.py` (+ package inits) | Canonical worker entry delegating to `app.retrieval.cli` |
| bookmytable-recommendation | `tests/**` (relocated into `conversational_ai/`, `api/`, `retrieval/`, `recommendation/`, `helpers/`, `integration/`), `tests/conftest.py` | Tests relocated, path setup added, `BASE_DIR` fixed for moved recommendation tests; no tests removed |
| bookmytable-recommendation | `scripts/verify_phase1.py`, `artifacts/README.md`, `artifacts/manifest.json`, `artifacts/{preference,collaborative,two_tower,context,ranking}/README.md` | Phase 1 verifier + ML component/artifact documentation |
| bookmytable-recommendation | `.gitignore`, `.env.example`, `README.md`, `pyproject.toml` | Repo hygiene, sanitized key placeholder, architecture/test docs, pytest config |
| bookmytable-recommendation | `PHASE_1_ARCHITECTURE_REPORT.md` | Phase 1 report |
| bookmytable-recommendation | `app/recommendation/candidate_generation.py`, `app/recommendation/pipeline.py`, `app/conversational_ai/agents.py` | New single pipeline/candidate generator and single primary agent |

### 13.3 Phase 2 changes

| Project | Path | Change |
|---|---|---|
| bookmytable-recommendation | `scripts/test_gemini_connectivity.py` | **New** — independent `google-genai` SDK/REST + LangChain layers A/B/C/D diagnostic, safe classification, key redaction, bounded retries (`--timeout`, `--retries`, `--layers`, `--model`), no TCP-success-as-API-success |
| bookmytable-recommendation | `PHASE_2_GEMINI_CONNECTIVITY_REPORT.md` | Phase 2 connectivity evidence and quota finding |

### 13.4 Earlier chatbot repair + streaming implementation (pre-Phase 1 baseline, still in tree)

| Project | Paths | Change |
|---|---|---|
| bookmytable-recommendation | `app/conversational_ai/streaming/__init__.py`, `app/conversational_ai/rate_limit.py`, `app/conversational_ai/runtime.py`, `app/api/v1/ai_chat.py`, `app/conversational_ai/tools/chatbot_tools.py`, `app/conversational_ai/graph.py`, `app/conversational_ai/schemas.py`, `app/conversational_ai/llm/gemini_client.py`, `app/core/exceptions.py` | SSE streaming + live node status + heartbeats, `get_menu_details` tool, Gemini diagnostics/ping hardening, service-side rate limiting, security helpers |
| bookmytable-recommendation | `tests/conversational_ai/test_ai_streaming.py` etc. (now under `tests/api/test_ai_streaming.py` + others) | Streaming/limiter/security/menu/diagnostics test coverage |
| Book-My-Table | `Bookmytable-Backend/src/modules/ai/{chat.service.js,controllers/chat.controller.js,routes/ai.routes.js}`, `src/config/env.js`, `.env.example`, `tests/ai.chatbot.proxy.test.mjs` | SSE proxy with abort/timeout/backpressure, streaming controller/route, timeout env, 34 proxy tests |
| Book-My-Table | `Bookmytable-Frontend/web/src/services/aiChat.service.js` (+ `.test.js`), `src/hooks/useAiChat.js`, `src/components/ai/AiChatWidget.jsx` (+ `.test.jsx`), `src/components/ai/TypingIndicator.jsx` | Streaming client/parser, hook streaming send + stop + fallback rules, widget stop button and live status indicator |
| bookmytable-recommendation | `AI_CHATBOT_IMPLEMENTATION_REPORT.md` | Implementation/diagnosis report (sections 1-7) |

### 13.5 This report

| Project | Path | Change |
|---|---|---|
| bookmytable-recommendation | `FINAL_REPORT.md` | **New** — this consolidated 13-section final report |

---

### Appendix — Safe fact summary

- Phase 1 verifier: 10/10 PASS; 50 canonical modules; 34 shims + 7 identity checks; 26 protected hashes matched; 8 artifact docs; 7 OpenAPI paths.
- Phase 2 live Gemini diagnostic: `RESULT: SUCCESS`, actual `GEMINI_OK` from all layers A1/A2/B/C and D; model `gemini-3.5-flash`; free-tier 20 req/day quota exhausted afterwards (429).
- Final automated verification after Phase 3 code + auth fix: Python **340 passed**; Node proxy **34/34 passed**; Vitest **2 files / 33 tests passed**.
- No API key, MONGO URI or internal secret value is reproduced in any report, log line or test output.
