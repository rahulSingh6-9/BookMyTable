# BookMyTable — AI Chatbot 503 Diagnosis, Repair & Capability Report

> **Phase 1 restructure note (2026-12-26):** module paths in this historical report (e.g. `ai/router.py`,
> `ai/graph.py`, `vector/search.py`) now live under `app/` (`app/api/v1/ai_chat.py`,
> `app/conversational_ai/...`, `app/retrieval/...`). Legacy `ai/*` and `vector/*` paths remain as
> import-compatible shims. See [`PHASE_1_ARCHITECTURE_REPORT.md`](./PHASE_1_ARCHITECTURE_REPORT.md) for the
> post-restructure layout, and [`artifacts/README.md`](./artifacts/README.md) for the ML component registry.
> Live Gemini connectivity remains unverified pending the Phase 2 diagnostic.

**Date:** 2026-12-25
**Scope:** `bookmytable-recommendation/` (FastAPI / LangGraph / Gemini AI service) and `Book-My-Table/`
(Node/Express proxy + React web client). No other projects were modified. No secrets are reproduced here.
**Overall status:** **Code complete and verified with automated tests; live Gemini connectivity is currently
FAILING (`network_timeout`), so the live 503 is NOT declared resolved and no live answer quality is claimed.**

---

## 1. Executive Summary & 503 Root-Cause Analysis

### 1.1 What the 503 is (verified from code + tests)

The browser only ever sees Node's stable error envelope. A `503 AI_UNAVAILABLE` from `POST /api/ai/chat`
or `/api/ai/chat/stream` is produced in exactly these cases:

| Source | Trigger | Upstream → Node result |
|---|---|---|
| FastAPI `GeminiUnavailableError` | Gemini extraction/reply call fails (timeout, quota, 5xx, invalid key, model missing) | FastAPI 503 `ai_unavailable` → Node 503 `AI_UNAVAILABLE` |
| FastAPI `AIConfigurationError` | `AI_INTERNAL_SECRET` missing in Python | FastAPI 503 `ai_not_configured` → Node 503 (sanitised code) |
| FastAPI `RepositoryUnavailableError` / `RetrievalUnavailableError` / `MLUnavailableError` / `AvailabilityUnavailableError` | Mongo / Atlas / model / bridge failure during the turn | FastAPI 503 → Node 503 `ai_unavailable` |
| Node config fail-closed | `AI_SERVICE_URL` or `AI_INTERNAL_SECRET` missing in Node | Node 503 `AI_NOT_CONFIGURED` / `AI_UNAVAILABLE` (FastAPI never called) |
| Node ↔ FastAPI mismatch | Shared secret differs (FastAPI 401), FastAPI not reachable / connection refused, or Node 401/403 from upstream | Node 503 `AI_UNAVAILABLE` (deliberately not 401, so a browser session is never logged out) |
| Generic upstream 5xx / non-JSON / network error | Any other upstream failure | Node 503 `AI_UNAVAILABLE` (raw upstream text is never forwarded) |

These mappings are covered by tests (`Bookmytable-Backend/tests/ai.chatbot.proxy.test.mjs`,
`bookmytable-recommendation/tests/test_ai_api.py`, `test_ai_streaming.py`). The 503 envelope itself is therefore
by design — the investigation focused on **which upstream condition triggers it**.

### 1.2 Live diagnosis performed (real `.env`, 2026-12-25, safe output only)

| Check | Result |
|---|---|
| AI config load (`load_ai_settings`) | model `gemini-3.5-flash`; key present (`credentials_present: true`); `langchain-google-genai 4.6.1` installed |
| TCP reachability probe (`generativelanguage.googleapis.com:443`) | **OK** — 135.95 ms, no error type |
| Real Gemini `ping()` (`ChatGoogleGenerativeAI.invoke`, max 64 output tokens, `thinking_budget=0` for `gemini-3*`) | **FAILED** — `ok:false`, `reason:"network_timeout"`, `error_type:"GoogleAPIError"`, `stage:"invoke"`, latency **22,787 ms**, usage `null` (log line: `gemini_ping_failed reason=network_timeout error_type=GoogleAPIError`) |
| Earlier probe in this work session | same `network_timeout` / `GoogleAPIError` after ~32.6 s |
| Earlier evidence (2026-12-24, previous report) | live calls succeeded intermittently (27–88 s latency); health probes later returned upstream **503 Service Unavailable** and **429 quota_exceeded** |
| Local Node `.env` keys | `AI_SERVICE_URL`, `AI_INTERNAL_SECRET`, `AI_CHAT_TIMEOUT_MS`, `AI_HEALTH_TIMEOUT_MS` present (values not printed); Python `.env` has `AI_INTERNAL_SECRET`; equality had been verified earlier without printing |

**Conclusion (honest):** on this machine the current 503 is an **upstream Gemini availability/timeout problem**:
TCP/TLS setup is fine, but the actual model invocation hangs until it times out, so FastAPI correctly raises
`GeminiUnavailableError` (503 `ai_unavailable`) and Node correctly surfaces 503 `AI_UNAVAILABLE`. It is not a
missing-key, missing-env, routing or proxy crash in the local configuration. No fake success was introduced.
**The live 503 cannot be honestly declared fixed while the provider call fails.** If a 503 is observed in a
deployed/containerised environment instead, the first checks are: FastAPI actually deployed and reachable at
`AI_SERVICE_URL` (a container cannot reach a host service via `127.0.0.1`; use `host.docker.internal:8000` on
Docker Desktop), identical `AI_INTERNAL_SECRET` on both sides, and the Gemini key/quota/network on the host.
Those deployment-level items were not exercised live from here.

### 1.3 What was repaired / added in this round

While diagnosing, the missing AI capabilities and structural gaps were implemented (all additive and
backward-compatible; existing auth, booking, payment/Razorpay, Socket.IO, admin, APIs, collections, env values
and ML models were preserved):

| Area | Delivered |
|---|---|
| Streaming | SSE turn endpoint `POST /ai/chat/stream` (FastAPI) → `POST /api/ai/chat/stream` (Node proxy) → React `fetch` + `ReadableStream` client, live status per LangGraph node, restaurant cards, incremental reply chunks, `done`/`error`, heartbeats, stop button, no-fallback for HTTP errors, JSON fallback only when the stream transport fails before any event |
| Tools | 8th controlled tool `get_menu_details` (strict schema, authoritative menu from the app DB, cached details reuse, keyword/veg filters, bounded item count), wired into the `details` route |
| Rate limiting | Service-side per-user in-process sliding-window limiter on `/ai/chat` and `/ai/chat/stream` (HTTP 429 `rate_limited` + `Retry-After`), Node limiter preserved (20/60 s on both chat routes) |
| Gemini diagnostics | `GeminiClient.diagnostics()` (configuration, credentials presence/source, TCP reachability, LangChain version — no secrets) and hardened `ping()`; exposed through `/ai/health` (probe stays opt-in) |
| Architecture | Canonical `app/core/*`, `app/api/v1/*`, `app/conversational_ai/*`, `workers/vector_sync/worker.py`; legacy import paths kept as thin re-export shims; no empty placeholder packages |
| Docs & tests | `README.md`, `pyproject.toml`, updated `.env.example`, new tests across all three layers, this report |

### 1.4 Verified results (exact final runs)

| Verification | Result |
|---|---|
| Python safe suite (AI + existing mocked vector/API suites) | **263 passed**, 0 failed (13.94 s / 9.09 s on rerun) |
| Node AI proxy + interaction tracking suites | **54 passed**, 0 failed (10.4 s) |
| React/Vitest web suite | **49 passed**, 0 failed, 5 files (5.42 s) |
| `npm run build` (Vite production build) | **Passed** in 26.37 s (pre-existing chunk-size warning only: index 2,893.51 kB / gzip 807.09 kB) |
| Real Gemini live diagnostic | **FAILED** — `network_timeout` / `GoogleAPIError`; live success not claimed |
| Full browser → Node → FastAPI → Gemini live chain | **Not exercised** (blocked by Gemini failure; all tests are in-process/mocked) |

---

## 2. Architecture Audit & Restructure (Before → After)

### 2.1 Before

- `app/main.py` defined the FastAPI app and several routes inline; `app/config.py` held vector/API settings;
  `app/db.py` held Mongo helpers; `app/schemas.py` held vector schemas.
- `ai/router.py` contained the AI routes plus secret/user-id/correlation-id checks inline, and SSE + rate-limit
  logic did not exist yet (no `/ai/chat/stream`, no service-side limiter).
- SSE helpers and rate limiter were new capabilities without an obvious home in the target layout.
- The vector sync worker could only be started as `python -m vector.cli worker`.
- Target direction (`app/... + workers/... + artifacts/...`) was the stated architecture goal, not a rigid
  whitelist; the existing `ai/` engine, `vector/`, `ml/`, `models/`, `datasets/`, `outputs/` had to keep working.

### 2.2 After

```
app/
  main.py                       App factory only: mounts app.api.router, AIError handler, lifespan reset
  api/
    router.py                   Aggregates v1 routers (health, recommendations, ai_chat)
    v1/health.py                GET /health (canonical)
    v1/recommendations.py       POST /search/semantic, GET /vector/status (canonical)
    v1/ai_chat.py               Canonical mount point for the AI router (delegates to ai.router)
  core/
    config.py                   Canonical vector/API settings (was app/config.py)
    database.py                 Canonical Mongo helpers (was app/db.py)
    security.py                 Canonical internal-secret / user-id / correlation-id helpers (extracted from ai/router.py)
  conversational_ai/
    streaming.py                Canonical SSE helpers: frames, status labels, lossless chunking, parser
    rate_limit.py               Canonical in-process sliding-window rate limiter
  config.py, db.py              Re-export shims -> app.core.config / app.core.database

ai/                             Engine retained in place (import-compatible, real logic not moved)
  router.py                     AI routes; security + streaming + rate-limit helpers now imported from app.*
  runtime.py                    stream_chat/_stream_turn, limiter wiring, health diagnostics
  tools.py, graph.py, gemini_client.py, ...   (8 tools, LangGraph workflow, Gemini client)
  streaming.py, rate_limit.py   Re-export shims -> app.conversational_ai.streaming / rate_limit

workers/
  vector_sync/worker.py         Canonical worker entry -> delegates to vector.cli worker (single source of truth)

Retained unchanged: vector/, ml/, models/, datasets/, outputs/, notebooks/, tests/ (plus existing pipeline code).
```

| Category | Paths | Notes |
|---|---|---|
| Created canonical modules | `app/core/{config,database,security}.py`, `app/api/router.py`, `app/api/v1/{health,recommendations,ai_chat}.py`, `app/conversational_ai/{streaming,rate_limit}.py`, `workers/vector_sync/worker.py` | Real, tested implementations — no placeholder/empty modules |
| Backward-compatible shims | `app/config.py`, `app/db.py`, `ai/streaming.py`, `ai/rate_limit.py` | Re-export the canonical symbols so existing imports/tests keep working |
| Moved logic (original kept importable) | route/setting/DB/security code now canonical under `app/`; `ai/router.py` and `app/main.py` import from it | `python -m pytest` and `python -c "import app.config, app.db, ai.streaming, ai.rate_limit, app.api.router, workers.vector_sync.worker"` verified (`shims-ok`) |
| Deliberately not created | `app/retrieval/`, `app/integrations/` | No real code belongs there yet; creating them would only add empty placeholder packages |
| Retained assets | `ai/` engine, `vector/`, `ml/`, `models/`, `datasets/`, `outputs/`, `notebooks/` | ML models were never retrained/overwritten; no legitimate files moved or deleted |

`python -m workers.vector_sync.worker --help` works and prints `usage: python -m vector.cli worker [-h]`
(the legacy command remains supported).

### 2.3 Runtime request flow (unchanged for JSON, extended with SSE)

```
React AiChatWidget/useAiChat
  ├─ JSON: POST /api/ai/chat            (axios apiClient, existing JWT cookie, timeout 70 s)
  └─ SSE : POST /api/ai/chat/stream     (fetch + ReadableStream, Bearer token from localStorage, timeout 130 s, AbortController)
        │  identity is NEVER trusted from body; Node derives userId from verified JWT
        ▼
Node /api/ai/*  protect → rateLimiter → Joi validation → controller
        │  X-Internal-Secret, X-User-Id, X-Correlation-Id, X-Correlation-Id response header
        ▼
FastAPI /ai/*   secret check → X-User-Id validation → Pydantic body (extra="forbid") → per-user limiter
        ▼
AIRuntime → LangGraph (13 nodes, 8 conditional routes, MongoDB checkpointer)
        ├─ 8 controlled tools (catalogue, personalisation, conditional Atlas RAG, details, menu, availability, preferences, explanation)
        ├─ Gemini (structured extraction + grounded reply; deterministic grounded draft fallback)
        └─ ConversationStore (ownership, TTL retention, delete + checkpoint cleanup)
```

---

## 3. AI Capabilities Delivered

### 3.1 Capability matrix

| Capability | Status | Where | Evidence |
|---|---|---|---|
| Controlled tool layer with 8 tools incl. `get_menu_details` | Implemented, tested | `ai/tools.py`, `ai/graph.py` | `test_ai_core.py`, `test_ai_graph.py` (menu cache/filter/details tests) |
| SSE streaming FastAPI → Node → React | Implemented, tested at each layer | `ai/runtime.py`, `app/conversational_ai/streaming.py`, `ai/router.py`; Node `chat.service.js` + `chat.controller.js` + route; React `aiChat.service.js`, `useAiChat.js`, `AiChatWidget.jsx` | Python `test_ai_streaming.py` (9), Node proxy suite (+10 streaming tests → 34), Vitest service (8 new) + widget (5 new) |
| Service-side rate limiting | Implemented, tested | `app/conversational_ai/rate_limit.py`, `ai/router.py`, `ai/runtime.py` | `test_ai_streaming.py` (limiter window/Retry-After/user isolation) |
| Gemini diagnostics (`/ai/health`) | Implemented, tested | `ai/gemini_client.py::diagnostics/ping`, `ai/runtime.py::health` | `test_ai_core.py` (classification, diagnostics, no secret leakage) |
| Conditional RAG (Atlas `BMT_Vector.knowledge_chunks`) | Retained, tested | `ai/vector_adapter.py`, `ai/graph.py` | Existing evaluation/graph tests |
| LangGraph orchestration + checkpointer | Retained, extended with live node status | `ai/graph.py`, `ai/runtime.py` | `test_ai_graph.py` |
| Conversation memory, ownership, TTL, delete | Retained | `ai/conversation_store.py`, `ai/runtime.py` | `test_ai_api.py`, `test_ai_core.py` |
| Offline evaluation harness | Retained | `ai/evaluation.py`, `tests/eval_ai_offline.py` | `test_ai_evaluation.py` |
| Architecture restructure + shims + worker entry | Implemented, verified | see Section 2 | 263 tests, sim port check, worker `--help` |

### 3.2 The 8 controlled tools (`ai/tools.py::TOOL_NAMES`)

All inputs use strict Pydantic models (`extra="forbid"`), user identity is server-bound (never a tool argument),
all tools are read-only (no booking/payment/DB writes), and calls are deduped per turn.

| # | Tool | Purpose | Input highlights |
|---|---|---|---|
| 1 | `search_restaurants` | Verified catalogue search with hard filters | city, area, cuisines ≤8, budget min/max, keyword, limit 1..50 |
| 2 | `get_personalized_recommendations` | Existing NCF scores or honest fallback metadata | candidate IDs 1..50, has_history, fallback_scores |
| 3 | `retrieve_restaurant_knowledge` | Conditional Atlas RAG evidence | query ≤500, limit 1..10, restaurant_id, city, source_type, min_score |
| 4 | `get_restaurant_details` | Verified DB details / menu / slot configuration | reference 1..160 |
| 5 | **`get_menu_details`** (new) | Authoritative menu for a verified restaurant | `restaurant_reference` 1..160, optional `query` ≤80, `veg_only` bool, `max_items` 1..50 (default 20) |
| 6 | `check_restaurant_availability` | Live slots via Node bridge → existing `generateAvailability` | branch_slug, valid ISO date, guests 1..50, table_type |
| 7 | `get_user_preferences` | Authenticated user's own history/context | no arguments |
| 8 | `get_recommendation_explanation` | Explain a previously recommended restaurant | restaurant reference, prior reason/matched preferences/ranking mode |

`get_menu_details` reuses the per-turn cached restaurant details (no extra trace row / DB round-trip when
`get_restaurant_details` already ran), filters items by optional keyword (`name`/`description`) and `veg_only`,
returns safe truncated items (`name`, `description`, `price`, `food_type`, `is_available`, `is_recommended`,
`is_chef_special`) plus counts and applied filters, and returns `found:false` with empty lists when the
restaurant or menu is absent. It is invoked by the `details` route whenever a target restaurant resolves.

### 3.3 SSE streaming (honest semantics)

Wire format (FastAPI → Node → browser), implemented in `app/conversational_ai/streaming.py`:

| Frame | Data | When |
|---|---|---|
| `event: status` | `{stage, status, label}` | `accepted` at start, then live after each completed LangGraph node (`graph.stream(..., stream_mode="updates")`); invoke-only test graphs fall back to `invoke` and emit `accepted` + `finalize` |
| `event: restaurant` | `{index, recommendation}` | after finalization, one per ranked card |
| `event: token` | `{token, index}` | after finalization, lossless word chunks (`iter_text_chunks`, max 4 words / 48 chars; `"".join(tokens) == message`) |
| `event: done` | full `ChatResponse` envelope | final frame on success |
| `event: error` | `{success:false, code, message}` | workflow failure after the stream opened |
| `: keep-alive` | SSE comment | emitted while a slow step blocks (`STREAM_HEARTBEAT_SECONDS`) |

- **Token semantics caveat:** `token` frames are incremental delivery of the **already-finalized grounded reply**
  (so live workflow status is genuinely real-time, but text is not streamed token-by-token from Gemini). This
  avoids persisting/streaming text that could later diverge from the validated, persisted `ChatResponse`.
- **FastAPI:** `POST /ai/chat/stream` enforces the same secret, `X-User-Id`, strict body (`extra="forbid"`),
  ownership check and rate limit **before** the response starts, so those failures keep the JSON error envelope;
  errors inside the workflow become a final `event: error`. Client disconnect cancels the worker's stream.
- **Node proxy (`streamChatWithAiService` + `streamChatWithAssistant`):** forwards raw SSE bytes without
  buffering, sets `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache, no-transform`,
  `X-Accel-Buffering: no`, flushes headers on upstream open, applies backpressure via `res.write`/`drain`,
  aborts the upstream request on browser disconnect, maps pre-open failures through the same JSON error contract
  as `/chat` (504 `AI_TIMEOUT` on `AI_STREAM_TIMEOUT_MS`, default 120000 ms), and appends a final `event: error`
  frame if the upstream drops/times out mid-stream. A `DOMException` `AbortError` (numeric `code === 20`) is no
  longer mistaken for an application error, so post-open aborts map to timeout/closed correctly. The existing
  JSON `POST /api/ai/chat` is unchanged.
- **React (`sendAiChatMessageStream`):** uses `fetch` + `ReadableStream` + `TextDecoder` + `AbortController`
  (not `EventSource`, because the route is a POST with a JSON body); handles CRLF, partial frames, multi-line
  `data:`, heartbeats, and normalises errors to `{status, code, data:{code}, aborted?}`. Bearer token read from
  `localStorage.getItem("token")`; base URL `import.meta.env.VITE_API_URL || "http://localhost:5000/api"`.
  Streaming is on by default outside Vitest; `VITE_AI_STREAMING=false` disables it; under Vitest
  (`MODE === "test"`) it is off unless `VITE_AI_STREAMING=true`, so existing mocked-`apiClient` tests keep using
  the JSON path.
- **Hook/widget behaviour:** stop button replaces send while streaming; the assistant bubble is only created on
  the first real token/card; live `status.label` drives the typing indicator; Stop keeps the partial reply with
  no error state; a mid-stream failure discards the partial bubble, marks the user message `Not sent` and shows
  the friendly error + retry; JSON fallback happens only when the transport fails before **any** stream event
  with no HTTP status (`NETWORK_ERROR`, `AI_STREAM_UNSUPPORTED`, 405/501, 404 non-conversation). HTTP 429, 503,
  504 and `CONVERSATION_NOT_FOUND` are reported directly and never retried through JSON.

### 3.4 Service-side rate limiting

- Canonical limiter: `app/conversational_ai/rate_limit.py::SlidingWindowRateLimiter` (thread-safe, monotonic
  clock, deque per key, rejected requests are not counted so polling cannot extend the penalty).
- Wired in `AIRuntime` with `limit = AI_SERVICE_RATE_LIMIT_PER_MINUTE` (default 60, range 5..600) and a 60 s
  window. `ai/router.py` calls `_enforce_rate_limit(runtime, user_id)` on both `/ai/chat` and `/ai/chat/stream`
  using key `ai:user:{verified_user_id}`, before any workflow/stream work.
- Over-limit response: HTTP 429 `{success:false, code:"rate_limited", message:"You are sending requests a
  little too quickly. Please wait a moment and try again."}` with `Retry-After: <seconds>`; `ai_error_response`
  adds the header from
  `RateLimitExceededError.retry_after_seconds`. Node maps upstream 429 → 429 `AI_RATE_LIMITED`.
- Node limiter unchanged: `rateLimiter(20, 60)` on `/api/ai/chat` and `/api/ai/chat/stream`, 60/60 on
  conversation GET, 20/60 on delete, 30/60 on health, 120/60 on internal availability.
- Caveat: the Python limiter is **in-process** — it is per running worker/process and resets on restart; it is a
  backstop behind Node's limiter, not a distributed quota store.

### 3.5 Gemini diagnostics & health

`GeminiClient.diagnostics()` returns non-secret layers: `configuration` (model, timeout, retries, token cap,
thinking budget), `credentials` (`present`, key `source` name only), `reachability` (TCP probe to
`generativelanguage.googleapis.com:443`: ok/host/port/latency/error type), `langchain` (installed + version).
`/ai/health` (secret-protected, no user header) reports Mongo ping, Gemini configured/model, RAG flag, ML
status/vocabulary note, availability bridge configuration and the diagnostics; `?probe=gemini|all` adds the
opt-in live `ping()` result (`ok`, `reason`, `model`, `latency_ms`, `usage`, `error_type` — never response text
or keys). Tested for secret-free output and failure classification.

### 3.6 LangGraph, RAG, memory & ownership (retained, not regressed)

- 13-node graph (`receive_message`, `load_context`, `classify_intent`, 8 conditional route handlers,
  `generate_response`, `finalize`); 12 intents; clarification gate when location is missing; booking route only
  returns existing booking URLs and never books/pays.
- RAG remains conditional: only when `AI_RAG_ENABLED=true` and soft preferences exist, or for recommendation
  explanations; untrusted excerpts are bounded and never create cards.
- Conversation ownership is verified before checkpoint access; new conversations get 32-hex IDs; public
  history is persisted to `ai_conversations` with TTL, checkpoints to `ai_checkpoints*`; delete removes both.
- Existing NCF checkpoint vocabulary is synthetic (`U001..U100`, `R001..R050`), so live ObjectIds still receive
  `structured_fallback` / `history_informed_fallback` with `ml_used=false`; the model was not retrained.

---

## 4. Testing & Verification (actual commands and counts)

All tests are isolated/in-process with fakes; none contacts live MongoDB, Atlas, Redis, Gemini or a running Node
server. Python uses the project venv (`Python 3.13.0`), Node `v26.12.1`, Vitest `v3.2.4`.

### 4.1 Python (`bookmytable-recommendation/`)

```powershell
.\venv\Scripts\python.exe -m pytest tests\test_ai_api.py tests\test_ai_core.py tests\test_ai_graph.py tests\test_ai_evaluation.py tests\test_ai_streaming.py tests\test_vector_search_api.py tests\test_vector_change_stream.py tests\test_vector_chunking.py tests\test_vector_embedding.py tests\test_vector_indexing.py -q
# 263 passed in 13.94s (rerun: 263 passed in 9.09s)
```

| Suite | Tests | Focus |
|---|---|---|
| `test_ai_api.py` | 10 | FastAPI routes: secret/user-id checks, body identity rejection, ownership 404, delete + checkpoint cleanup, health, typed errors |
| `test_ai_core.py` | 54 | Sanitisers/schemas/preferences, ranking/fallback, ML adapter honesty, vector adapter, availability client, Gemini classification + diagnostics/ping config, conversation store, runtime health |
| `test_ai_graph.py` | 27 | E2E scenarios, clarification, refinement, thread isolation, RAG off/empty/failure, catalog/reply/extraction failures, tool traces |
| `test_ai_evaluation.py` | 12 | Metric correctness + offline evaluation report assertions |
| `test_ai_streaming.py` | 9 | SSE helpers/parser/chunking, live node status events, error frames, invoke-only fallback, limiter window/Retry-After, user isolation, stream auth/rate limit, Node-style security |
| `test_vector_search_api.py` | 69 | Existing semantic search + vector status routes (unchanged contracts) |
| `test_vector_change_stream.py` | 16 | Existing change-stream worker |
| `test_vector_chunking.py` | 24 | Existing chunking |
| `test_vector_embedding.py` | 14 | Existing embedding wrapper |
| `test_vector_indexing.py` | 28 | Existing indexing pipeline |
| **Total** | **263** | AI 112 + existing vector/API 151 |

```powershell
.\venv\Scripts\python.exe -m workers.vector_sync.worker --help                          # usage: python -m vector.cli worker [-h]
.\venv\Scripts\python.exe -c "import app.config, app.db, ai.streaming, ai.rate_limit, app.api.router, workers.vector_sync.worker; print('shims-ok')"
```

Live-dependency suites (`tests/test_e1.py`, `test_ncf.py`, `test_ranking_metrics.py`,
`test_vector_embedding_real.py`) were intentionally NOT run (they require live Mongo/Atlas/model downloads and
were out of the safe verification scope).

### 4.2 Node backend (`Book-My-Table/Bookmytable-Backend/`)

```powershell
node --test --test-concurrency=1 tests/ai.chatbot.proxy.test.mjs tests/interaction.tracking.test.mjs
# tests 54 · pass 54 · fail 0 · duration_ms 10425.2
```

- `tests/ai.chatbot.proxy.test.mjs`: **34 tests** (24 existing proxy/validation/error/health/availability tests +
  10 new streaming proxy tests). The fake FastAPI upstream now supports raw SSE frames with per-frame delays,
  `hangAfterChunks` (timeout), `destroyAfterChunks` (socket drop) and early-close tracking. New tests cover:
  auth/strict body/identity on `/chat/stream`; raw frame forwarding + headers + upstream contract; incremental
  (non-buffered) delivery; pre-open error mapping (429/404/503/401/422); non-SSE 2xx → 503; slow upstream →
  504 `AI_TIMEOUT` JSON; mid-stream FastAPI `event: error` forwarded verbatim; upstream socket drop → single
  final `event: error`; post-open stall → `AI_TIMEOUT` frame; browser disconnect → upstream aborted.
- `tests/interaction.tracking.test.mjs`: **20 tests**, unchanged and passing.
- Legacy live-dependency Node suites (`db.test.mjs`, `rest.integration.test.mjs`, `socket.integration.test.mjs`,
  `socket.cross-instance.test.mjs`) were not run.

### 4.3 React frontend (`Book-My-Table/Bookmytable-Frontend/web/`)

```powershell
npx vitest run --reporter=dot --silent --pool=threads
# Test Files 5 passed (5) · Tests 49 passed (49) · Duration 5.42s
npm run build
# ✓ built in 26.37s (chunk-size warning only)
```

`--pool=threads` was used for the final run after a transient Windows `spawn UNKNOWN`/IPC worker failure with
the default worker pool; the same full suite had passed earlier in the session with the default command.

| File | Tests | Added this round |
|---|---|---|
| `src/services/aiChat.service.test.js` | 21 | 8 streaming tests: SSE frame parser (heartbeats, multi-line data, JSON fallback), `isAiStreamingEnabled` flags, full status/restaurant/token/done stream over split CRLF chunks with bearer token/body assertions, safe error-frame normalisation, HTTP 429 mapping, network failure + truncated stream without `done`, `AI_STREAM_UNSUPPORTED`, caller abort → `AI_STREAM_ABORTED` |
| `src/components/ai/AiChatWidget.test.jsx` | 12 | 5 streaming widget tests using a controllable SSE body: live status label + stop button + cards + tokens + finalize/history persistence; JSON fallback on fetch network failure before any event; Stop keeps partial reply with no error/fallback; mid-stream error discards partial bubble, shows friendly error/`Not sent`/retry and no fallback; HTTP 429 shown directly with no fallback |
| 3 existing test files | 16 | unchanged, still passing |

### 4.4 What is explicitly NOT verified

- No live Gemini success (see Section 1.2): the health probe/ping result is `network_timeout`.
- No real browser → Node → FastAPI → Gemini run; streaming was verified with an in-process FastAPI test client,
  a local fake FastAPI upstream in Node tests, and a fake `fetch` in React tests.
- No live MongoDB/Atlas/Redis availability bridge, payment, booking or Socket.IO regression run in this round
  (they were preserved by not modifying those contracts and by the passing mocked suites).
- No load/soak/performance measurement of streaming or the limiter, no production deployment.

---

## 5. Configuration & How to Run Locally

### 5.1 New / changed configuration (additive; existing keys and values preserved)

| Layer | Variable | Default | Notes |
|---|---|---|---|
| Node | `AI_STREAM_TIMEOUT_MS` | `120000` | Total timeout for one SSE turn in `streamChatWithAiService`; added to `env.js`, `aiServiceConfig()`, `.env.example` (not required in the local `.env`; default applies) |
| Frontend | `VITE_AI_STREAMING` | on in browser builds | `"false"` forces JSON transport; `"true"` forces streaming even under Vitest; under Vitest default is off so mocked `apiClient` tests stay deterministic |
| Frontend | `AI_STREAM_TIMEOUT_MS` (constant) | `130000` | Client-side stream deadline (`aiChat.service.js`), intentionally larger than Node's stream timeout |
| Python | `AI_SERVICE_RATE_LIMIT_PER_MINUTE` | `60` (5..600) | Now actually enforced per verified user on `/ai/chat` and `/ai/chat/stream`; documented in `.env.example` |
| Python | SSE | no new env | Same `AI_INTERNAL_SECRET`, `GEMINI_*`, `AI_RAG_*` settings; heartbeat interval is a code constant |

Existing `.env` files were not rewritten in this round; no secret values were printed or added to docs.

### 5.2 Commands

```powershell
# 1) FastAPI AI service (from bookmytable-recommendation/)
.\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 2) Node + React stack (from Book-My-Table/)
docker compose up
#    backend http://localhost:5000 · web http://localhost:8080 · admin http://localhost:8081
```

Compose starts only the Node backend and the two frontends, not FastAPI. If Node runs inside the compose
container while FastAPI runs on the host, set `AI_SERVICE_URL=http://host.docker.internal:8000` in
`Bookmytable-Backend/.env` (and keep `AI_INTERNAL_SECRET` identical on both sides) — otherwise Node inside the
container calls its own `127.0.0.1:8000` and every chat request fails with `503 AI_UNAVAILABLE`. When Node runs
directly on the host (`npm run dev`), the default `http://127.0.0.1:8000` works. The compose file was not
modified and the full stack was not run live in this round because the Gemini failure blocks a meaningful live
chat check regardless.

Operational note: the running FastAPI process must be restarted to pick up code changes; the runtime, Gemini
client and checkpointer are lazy singletons reset on app shutdown.

---

## 6. Remaining Issues, Limitations & Honest Caveats

1. **Live 503 / Gemini outage (open, external):** real pings fail with `network_timeout`/`GoogleAPIError` even
   though TCP reachability is OK. Root cause is outside this codebase (provider/network path from this machine
   to Gemini). Re-run the diagnostic and a live `/ai/chat` + `/ai/chat/stream` smoke once Gemini is reachable;
   until then the chatbot will return 503 `AI_UNAVAILABLE` by design, and the UI/API report it honestly.
2. **No live end-to-end chain:** browser → Docker Node → FastAPI → Gemini was not exercised. The compose/AI
   connectivity caveat above (`host.docker.internal`, secret equality, deployed FastAPI) is the first thing to
   verify when running the stack.
3. **`token` frames are not provider-token streaming:** text chunks are emitted only after the turn is
   finalized and persisted (lossless chunking of the final reply). Live progress comes from real LangGraph node
   `status` events + heartbeats. True Gemini token streaming would require re-architecting reply validation and
   persistence and was deliberately not faked.
4. **Rate limiter is per-process:** `SlidingWindowRateLimiter` lives in memory in each Python process; with
   multiple workers the effective limit multiplies and resets on restart. Node's Redis-backed limiter remains
   the primary layer. A shared store would be needed for strict multi-instance quotas.
5. **Streaming is the default frontend transport:** it is verified by unit/widget tests with fake `fetch` and
   by proxy tests with a fake upstream, but has not been exercised against a real browser + live server. If a
   deployment needs an immediate revert, set `VITE_AI_STREAMING=false` (JSON path unchanged) — no rebuild of the
   backend is needed.
6. **NCF model remains unusable for real IDs** (synthetic vocabulary); live users get the honest
   `structured_fallback` / `history_informed_fallback` with `ml_used=false`. Retraining was out of scope.
7. **Live quality evaluation is not done:** offline fixture metrics (intent, tool selection, RAG relevance,
   consistency) use a scripted LLM and fake retrieval; they are regression checks, not Gemini accuracy claims.
   Similarly, the earlier 2026-12-24 live smoke evidence is historical and does not override today's failure.
8. **Legacy live-dependency tests not run:** Node DB/rest/socket integration suites and Python
   `test_e1.py`, `test_ncf.py`, `test_ranking_metrics.py`, `test_vector_embedding_real.py`.
9. **Pre-existing bundle size warning:** Vite build succeeds with a >500 kB JS chunk (index 2,893.51 kB /
   gzip 807.09 kB); not introduced by the chatbot work.
10. **Conversation history list is client-local** (`localStorage` index per user, max 20); there is no
    list-conversations API, so history is not synced across devices.
11. **Node chat timeout vs. observed live latency:** JSON `AI_CHAT_TIMEOUT_MS` remains 60000 ms while historical
    live turns took 27–88 s; slow JSON turns will produce 504 `AI_TIMEOUT`. Streaming uses 120000 ms
    (`AI_STREAM_TIMEOUT_MS`), client 130000 ms — tune these together if Gemini remains slow.
12. **Not committed:** workspace is not a git repo at the top level; `Book-My-Table` has uncommitted changes
    including pre-existing unrelated work-in-progress files (interaction tracking, UI changes) that were left
    untouched. No commits or pushes were made.

---

## 7. Change Inventory & Recommended Next Steps

### 7.1 Files created / modified in this round

**`bookmytable-recommendation/`**

| Path | Change |
|---|---|
| `app/core/config.py`, `app/core/database.py`, `app/core/security.py` | Canonical settings, Mongo helpers, security helpers |
| `app/api/router.py`, `app/api/v1/health.py`, `app/api/v1/recommendations.py`, `app/api/v1/ai_chat.py` | Canonical API assembly and v1 route modules |
| `app/conversational_ai/streaming.py`, `app/conversational_ai/rate_limit.py` | Canonical SSE helpers and sliding-window limiter |
| `app/main.py` | Slimmed to app factory; mounts `app.api.router`, error handler, lifespan reset |
| `app/config.py`, `app/db.py`, `ai/streaming.py`, `ai/rate_limit.py` | Re-export shims |
| `workers/vector_sync/worker.py` (+ `__init__.py`, `workers/__init__.py`) | Canonical worker entry delegating to `vector.cli worker` |
| `ai/runtime.py` | `stream_chat` / `_stream_turn` (live node status via `graph.stream`, heartbeats, cards/tokens/done, persistence, error events), limiter wiring, health diagnostics |
| `ai/router.py` | `/ai/chat/stream`, per-user rate limit on both chat routes, shared security/streaming helpers, `Retry-After` on 429 |
| `ai/tools.py`, `ai/graph.py`, `ai/schemas.py` | `get_menu_details` tool (strict schema, cache reuse, filters) wired into the `details` route; menu result state |
| `ai/gemini_client.py`, `ai/errors.py` | Gemini `diagnostics()` + hardened `ping()`; failure classification |
| `tests/test_ai_streaming.py` (new), `tests/test_ai_core.py`, `tests/test_ai_graph.py`, `tests/test_ai_evaluation.py`, `tests/eval_ai_offline.py` | Streaming/limiter/security tests + menu/diagnostics test coverage |
| `.env.example` | Documented SSE, per-user Python rate limit, `AI_SERVICE_RATE_LIMIT_PER_MINUTE` enforcement |
| `pyproject.toml` (new), `README.md` (new) | Project metadata/pytest config, architecture inventory, local run (incl. Docker Compose) and test commands |
| `AI_CHATBOT_IMPLEMENTATION_REPORT.md` (rewritten) | This report (sections 1–7) |

**`Book-My-Table/Bookmytable-Backend/`**

| Path | Change |
|---|---|
| `src/config/env.js`, `.env.example` | Added `AI_STREAM_TIMEOUT_MS` (default 120000) |
| `src/modules/ai/chat.service.js` | `streamChatWithAiService` (SSE proxy with abort/timeout/backpressure hooks), shared `upstreamHttpError` + `buildChatBody`, `aiServiceConfig().streamTimeoutMs`, numeric-`code` AbortError fix |
| `src/modules/ai/controllers/chat.controller.js` | `streamChatWithAssistant` (SSE headers/flush, pre-open JSON errors, post-open `event: error`, client-disconnect abort) |
| `src/modules/ai/routes/ai.routes.js` | `POST /chat/stream` (`protect`, `rateLimiter(20, 60)`, `validateAiBody(chatBodySchema)`) |
| `tests/ai.chatbot.proxy.test.mjs` | SSE-capable fake upstream + 10 streaming proxy tests (34 total) |

**`Book-My-Table/Bookmytable-Frontend/web/`**

| Path | Change |
|---|---|
| `src/services/aiChat.service.js` (+ `.test.js`) | `sendAiChatMessageStream`, `parseAiSseFrame`, `isAiStreamingEnabled`, `AI_STREAM_TIMEOUT_MS`; 21 service tests |
| `src/hooks/useAiChat.js` | Streaming send path with status/cards/tokens, stop (keeps partial reply), fallback rules, abort on unmount/user change/new conversation, shared finalize/persistence |
| `src/components/ai/AiChatWidget.jsx` (+ `.test.jsx`) | Stop button (`ai-chat-stop`) replacing send while streaming, live status label in typing indicator; 12 widget tests |
| `src/components/ai/TypingIndicator.jsx` | Already accepted a `label` prop; now fed by `streamStatus` |

### 7.2 Recommended next steps (priority order)

1. **Re-test Gemini connectivity** when the network/provider recovers: rerun the safe diagnostic, then
   `GET /ai/health?probe=gemini` and a live `POST /ai/chat` + `POST /ai/chat/stream` turn; only then mark the
   live 503 resolved. Consider `AI_GEMINI_THINKING_BUDGET=0` or an alternate reachable model/region if timeouts
   persist, and confirm the key's quota state.
2. **Run the real stack** (`docker compose up` + host FastAPI with `AI_SERVICE_URL=http://host.docker.internal:8000`
   or host-run Node) and exercise the browser chat, stop button, refresh/history, availability bridge and
   conversation delete end to end; add a Playwright-style browser test if desired.
3. **Tune timeouts** (Node `AI_CHAT_TIMEOUT_MS`, Node `AI_STREAM_TIMEOUT_MS`, frontend
   `AI_STREAM_TIMEOUT_MS` constant) against observed live latency; keep the frontend timeout above Node's.
4. **NCF production mapping** (separate approved ML task): retrain/remap on real user/restaurant IDs so
   personalisation actually uses the model; keep the honest fallback until then.
5. **Multi-instance limiter / observability:** if FastAPI runs with multiple workers, back the limiter with a
   shared store (Redis/Atlas) or enforce strictly at the gateway; add metrics/alerts around 429/503/timeouts.
6. **Live quality evaluation** on a consented query set (intent/extraction accuracy, RAG relevance, faithfulness)
   and re-run the legacy live-dependency integration suites in an isolated environment before release.
