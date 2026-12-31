# Phase 4 — Live Integration Verification Report

**Project:** BookMyTable — AI Restaurant Discovery Assistant (`C:\Users\rahul\OneDrive\Desktop\PROJECTS\Book-My-Table`)
**Target document path:** `Book-My-Table/bookmytable-recommendation/PHASE_4_LIVE_INTEGRATION_REPORT.md`
**Verification window:** 2026-12-26, 06:00Z – 06:26Z (11:30 – 11:56 IST)
**Report written:** 2026-12-26T06:26Z
**Scope:** Phase 4.1–4.10 live integration verification across Docker, the Node/Express AI proxy, the FastAPI recommendation service, Gemini, the 8 chatbot tools, MongoDB Atlas (application + vector), the Express availability bridge, SSE streaming, the React chat widget, and automated test suites.

**Code changes:** None to application code, configuration files, tests, embeddings, or protected ML artifacts. The only repository change made in Phase 4 is this report file. The running backend container was recreated once (authorized) so its runtime `AI_SERVICE_URL` pointed at `http://recommendation:8000`; the other three containers were not recreated. The existing `tests/` directory was copied into the running recommendation container at `/app/tests` solely to execute pytest there.

**Production readiness:** **Not claimed.** See §16.

**Secret hygiene:** No API key, MongoDB/Redis credential, internal secret, JWT, email, password, or user ID appears in this report. Two dedicated test accounts (referred to only as **User A** and **User B**) were created through the real signup API; their credentials and tokens exist only in a temporary file outside the repository and were never printed to logs or transcripts. Restaurant names/slugs/IDs are public catalog data; conversation and thread identifiers are omitted or summarized.

### Status legend

| Status | Meaning |
|---|---|
| **PASS** | Executed against the intended real target and the observed result matched the assertion. |
| **PASS (degraded)** | Transport, contract, tooling, and UI behaved correctly, but a Gemini stage was quota-limited and the system returned its documented deterministic fallback. This is **not** a pass for LLM-generated content. |
| **PASS (partial)** | Part of the check passed live; a sub-part remains blocked or unverified (stated in the row). |
| **FAIL** | Executed and the observed result did not match the expectation. |
| **BLOCKED** | Could not reach a meaningful assertion because of an external or environmental blocker (primarily Gemini free-tier quota exhaustion). |
| **NOT VERIFIED** | Deliberately not exercised live in this phase (e.g., avoided extra Gemini calls, destructive paths, or out-of-scope behavior); basis is stated. |

---

## 1. Executive Summary

Phase 4 exercised the BookMyTable AI stack end to end with real processes, real MongoDB Atlas data, the real local ML checkpoint, the real embedding model, and the real Gemini endpoint. No mock responses were substituted for live results in any Phase 4 live test.

**What passed live**

- **Express AI proxy contract:** JWT enforcement, request validation (including rejection of spoofed `user_id` and unknown fields), conversation-ID validation, ownership isolation between two real users, and correlation-ID echoing on success/404 paths.
- **Gemini connectivity diagnostic:** DNS/TCP/TLS reachable and key configured for `gemini-3.5-flash`; generation blocked by free-tier HTTP 429 `RESOURCE_EXHAUSTED` (20 requests/day).
- **Real degraded-path behavior:** A controlled live `/api/ai/chat` call returned HTTP 200 with a deterministic fallback (`degraded: true`, `reply_generation_failed`) after a **real structured-extraction Gemini call succeeded (200 OK)** and the reply call failed with 429 twice. A controlled live `/api/ai/chat/stream` call returned HTTP 200 SSE headers, delivered status frames, then a clean terminal `event: error` frame (`ai_unavailable`).
- **All 8 AI tools** against real MongoDB, real MLAdapter/NCF checkpoint, real Atlas vector search with `intfloat/multilingual-e5-small`, and the real Express availability bridge. Tool-level error handling (Pydantic validation, unsupported `source_type`, bridge 401, unreachable backend) behaved as designed.
- **MongoDB persistence and lifecycle:** conversation document shape, TTL (~30 days), indexes, LangGraph checkpoints, cross-user isolation through the proxy, recovery after a recommendation-container-only restart, owner deletion removing conversation + checkpoint + write documents, non-owner deletion returning 404.
- **Vector collection audit:** `BMT_Vector.knowledge_chunks` = 103 documents, 384-dimensional unit-norm embeddings, `intfloat/multilingual-e5-small` everywhere, READY Atlas Vector Search index with intended filters, no duplicate IDs/text.
- **SSE transport:** headers, status progression, terminal error and done frames, and client-disconnect upstream abort (automated test). Live error-frame path through Express verified.
- **React browser E2E (one real message):** login via the real UI, widget open/close, 6 suggested prompts, live send of one prompt, progressive status labels, stop button present while in flight, 7 status frames + 5 application-chunked token frames + 1 `done` frame, real RAG source, history list, conversation reload, UI deletion, and verified Atlas cleanup. Browser traffic went only to `http://localhost:5000/api/ai/*`; no direct FastAPI calls or internal headers were observed. The turn was **degraded** because the Gemini reply stage hit 429 twice after a successful extraction call.
- **Automated suites:** Python host pytest **340 passed**; recommendation container pytest **278 passed** with 3 modules uncollectable due to absent `pandas`; Node AI proxy tests **34/34 passed**; frontend Vitest **49/49 passed**; Node backend suite **35/36 passed** with one pre-existing, non-AI Razorpay webhook environment failure.

**What is blocked or not verified**

- **Gemini happy path is BLOCKED:** LLM-written answers, recommendation cards/menus/availability delivered through chat, full multi-turn LLM memory, live grounded reply wording, a live happy-path SSE `done` with model text, and a live mid-stream stop/cancel test were not achieved because of daily quota exhaustion. Do not treat the degraded browser turn as a happy-path pass.
- **True Gemini token streaming does not exist in the current design:** `token` frames are emitted by application-level chunking of the completed final response after the LangGraph nodes finish. Status frames are real graph progress; token frames are not provider token streaming.
- **Container full test run, mobile viewport ≤390 px, logged-out auth-gate browser check, and RAG answer groundedness** are not verified (details in §13–§16).

**Key findings (not fixed; no source edits in this phase):** dev-mode 404 bodies leak a `stack` field; correlation IDs are not echoed on 400/401 responses; Redis is unreachable so the Express rate limiter fails open; unknown branch slugs return empty availability with HTTP 200; failed streams orphan checkpoints until TTL; NCF uses a synthetic vocabulary so live users fall back; vector coverage is small (103 chunks / 15 restaurants); container image lacks `pandas`; one Node payment webhook test fails due to unset Razorpay secrets in the test environment. Full list and next actions in §15–§16.

---

## 2. Scope, Safety Constraints, and Change Ledger

### 2.1 In scope

Docker Compose stack (`bookmytable-backend`, `bookmytable-recommendation`, `web-frontend`, `admin-frontend`), Express AI module (`/api/ai/*`), FastAPI AI API (`/ai/*`), Gemini provider integration, the 8 LangChain tools, LangGraph conversation memory, MongoDB Atlas application and vector databases, the internal availability bridge, SSE streaming end to end into the React widget, and the Python/Node/frontend automated test suites.

### 2.2 Constraints observed

- Work was confined to `Book-My-Table/`; no unrelated project was touched.
- No restructuring, no model retraining, no embedding regeneration, no change of embedding model or dimensions, no modification of protected ML artifacts or algorithms, and no change to booking, payment, Razorpay, auth, or Socket.IO business logic.
- No API keys were generated; no mock responses were used to claim live success; no Docker resources were deleted; no MongoDB data was deleted directly; no destructive cleanup was run.
- Test users were created with the real signup flow. The dedicated API test conversation and the browser-created conversation were removed only through the real owner-authenticated `DELETE /api/ai/conversations/{id}` path (direct API and UI respectively).
- The failed-stream orphan thread was deliberately left to TTL (no direct Mongo deletion of test threads).
- At most one real browser chat message was sent, and the controlled non-generation tests were used for the rest to limit Gemini quota use.
- No secrets or personal data are written into this report, logs under the repo, or evidence JSON.

### 2.3 Change ledger

| Item | Type | Detail | Reversible / note |
|---|---|---|---|
| Backend container recreation | Runtime | Recreated once (authorized) so `AI_SERVICE_URL=http://recommendation:8000`; started 2026-12-26T06:00:45Z; `/health` 200. | Other 3 containers untouched. No repo file changed. |
| Recommendation tests copied into container | Runtime/ephemeral | `docker cp .\tests bookmytable-recommendation:/app/tests` to run pytest in the deployed image. | Host files unchanged; container `/app/tests` is outside the repo. |
| Dedicated test users A and B | Atlas data | Created via real signup API for ownership/auth tests. | Credentials/tokens only in a temp file outside repo; not printed. |
| Dedicated test conversations | Atlas data | One created by live `/api/ai/chat`, one by the live browser SSE turn. Both deleted via owner API/UI. | Cleanup verified: 0 conversation, 0 checkpoint, 0 checkpoint-write docs. |
| Orphan failed-stream thread | Atlas data | Created by the live stream that failed at extraction; no conversation document exists. | 4 checkpoints / 42 writes remain, TTL ~30 days; not reachable via API. Left intentionally. |
| Credential bridge (temp script) | Runtime helper | Localhost-only `127.0.0.1:59997` server used once so the browser login page could fill credentials without exposing them in tool output. | Stopped immediately after login; port closed verified. Not in repo. |
| This report | Repository | New file `PHASE_4_LIVE_INTEGRATION_REPORT.md` in `bookmytable-recommendation/`. | Only repo change. |

---

## 3. Environment and Runtime Topology

### 3.1 Containers (as observed at end of verification, 2026-12-26T06:25Z)

| Container | Service | State | Started (UTC) | Notes |
|---|---|---|---|---|
| `bookmytable-backend` | backend (Node/Express) | running; healthcheck n/a | 2026-12-26T06:00:45Z | Recreated once with `AI_SERVICE_URL=http://recommendation:8000`; `/health` 200. |
| `bookmytable-recommendation` | recommendation (FastAPI) | running, **healthy** | 2026-12-26T06:11:44Z | Restarted once for the persistence/recovery test (same container ID); idle memory 97.61 MiB before tests, ~445 MiB after container pytest runs. |
| `web-frontend` | web-frontend (React/Vite) | running; healthcheck n/a | 2026-12-26T04:41:30Z | Served at `http://localhost:8080`. |
| `admin-frontend` | admin-frontend | running; healthcheck n/a | 2026-12-26T04:41:31Z | Served at `http://localhost:8081`; not part of AI E2E. |

### 3.2 Network and service endpoints

| Hop | Endpoint | Evidence |
|---|---|---|
| Browser → Express | `http://localhost:5000/api/ai/*` | 390 browser requests captured; no request to `:8000`; no non-proxy AI call. |
| Express → FastAPI | `http://recommendation:8000` (Docker DNS `recommendation` → `172.18.0.5`) | Backend container env and successful proxy calls. |
| FastAPI → Express internal availability bridge | Express `/api/ai/internal/availability` with `X-Internal-Secret` | Live bridge calls 200/401/400 as expected; secret never exposed in response or browser. |
| FastAPI → Gemini | `https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash:generateContent` | Outbound logs show real 200 OK and 429 responses. |
| FastAPI → Atlas | Application DB + `BMT_Vector` (`knowledge_chunks` vector index) | Live reads/counts and vector search results. |
| FastAPI → Redis (Express side) | Configured Redis endpoint | Unreachable (`ENOTFOUND`); Express rate limiter fails open (pre-existing; see §15). |

### 3.3 Configuration facts (no secret values)

- Gemini configured via `GEMINI_API_KEY`; model `gemini-3.5-flash`; provider timeout 30 s; max retries 1 (per `/api/ai/health` checks).
- Gemini error at provider: HTTP 429 `RESOURCE_EXHAUSTED`, free-tier quota of 20 requests/day exhausted.
- Embedding model pinned to `intfloat/multilingual-e5-small`; 384 dimensions; prefixes `passage: ` and `query: `.
- Atlas Vector Search index: `knowledge_chunks_vector_index`, type `vectorSearch`, status `READY`, cosine similarity on `embedding` (384), filter fields `restaurant_id`, `source_type`, `metadata.city`, `metadata.cuisine`, `metadata.is_active`, `metadata.embedding_model`.
- ML checkpoint: `ncf_neumf`; checkpoint available and loaded in the host real-runtime tool test; health reports `checkpoint_available: true, loaded: false` until first lazy use / after restart; checkpoint vocabulary is synthetic (`U001..U100` / `R001..R050`).
- Express proxy timeouts: chat 140 s, stream 145 s, health 30 s (host backend `.env` keys).
- Browser session: viewport 654×670 (desktop browser window, not a mobile emulator).

---

## 4. Test Methodology, Field Definitions, and Data-Source Taxonomy

### 4.1 Per-test fields used in every result table

Every verification table below uses these columns:

- **Test** — what was exercised.
- **Execution method** — the concrete client/script and call (e.g., live HTTP `POST /api/ai/chat` via Node fetch; host pytest; browser DOM check).
- **Environment** — where it ran (Express container, FastAPI container, host Python venv with real runtime, Atlas direct read, headless browser, source inspection).
- **HTTP** — HTTP status observed (or `n/a` for tests that do not issue HTTP).
- **Actual result** — observed values, counts, statuses, error codes (secrets/personal data excluded).
- **Latency** — client wall-clock milliseconds unless marked "server"; `—` when no meaningful timing was captured.
- **Data source** — real target used (Express → FastAPI, MongoDB Atlas, Gemini live, real files, code, automated suite).
- **Status** — PASS / PASS (degraded) / PASS (partial) / FAIL / BLOCKED / NOT VERIFIED.

### 4.2 Real vs mocked vs blocked labeling

| Label | Meaning in this report |
|---|---|
| **Real (live)** | Live process/network call against Docker services, Atlas, Gemini, or the real local ML checkpoint. No stub at the boundary under test. |
| **Automated suite** | Unit/integration tests executed as shipped. Some suites intentionally use stubs/mocks for external providers (e.g., mocked AI HTTP upstream in Node AI proxy tests, jsdom widget tests); results are labeled as suite results, not live provider evidence. |
| **Blocked** | External quota/environment condition prevented execution or prevented a meaningful assertion. |
| **Not verified** | Not exercised in this phase; reason stated. |

### 4.3 Evidence locations

All raw evidence files are outside the repository under `C:\Users\rahul\AppData\Local\Temp\opencode\` (listed in §17). The credential file `bmt-phase4-test-users.json` is deliberately excluded from the report; nothing from it is quoted.

### 4.4 Standard commands (for reproducibility; run only when quota/cleanup policy allows)

- Python host tests: `.\venv\Scripts\python.exe -m pytest -q` from `Book-My-Table\Bookmytable-recommendation` → see §14.
- Node AI proxy tests: `node --test --test-concurrency=1 tests/ai.chatbot.proxy.test.mjs` from `Book-My-Table\Bookmytable-Backend`.
- Node backend full suite: `npm test` from `Book-My-Table\Bookmytable-Backend`.
- Frontend tests: `npm test` from `Book-My-Table\Bookmytable-Frontend\web` (Vitest).
- Gemini diagnostic: `test_gemini_connectivity.py --layers A1 --retries 0 --timeout 20` inside the recommendation container (read-only diagnostic; see §6).

---

## 5. Express Proxy: Auth, Validation, Correlation, and Error Handling (Phase 4.1)

All calls below were live HTTP requests against `http://localhost:5000` in the recreated backend container, which proxied to FastAPI via `http://recommendation:8000`. Validation/auth failures were rejected at Express before any generation call; latency values are client wall-clock from the timed re-run (`bmt-phase4-error-tests-retime.cjs`) unless noted.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Health with User A token + correlation header | `GET /api/ai/health` with `X-Correlation-Id: phase4-health-corr-001` | Express → FastAPI container | 200 | `{success, data, meta}`; `checks.mongo=true`; `gemini.configured=true` (`key_source=GEMINI_API_KEY`, model `gemini-3.5-flash`, timeout 30 s, retries 1); `rag_enabled=true`; `ml.checkpoint_available=true`, `loaded=false`, vocabulary note synthetic; `availability_bridge_configured=true`; supplied correlation ID echoed. | 1,478 ms (initial run); repeat 200 | Live Express/FastAPI health | PASS |
| Health without token | `GET /api/ai/health` no Authorization | Express container | 401 | `{success:false, message:"No token provided"}`; no `stack`; no correlation echo. | 15 ms | Live Express | PASS |
| Health with malformed token | `GET /api/ai/health` `Bearer invalid.token.value` | Express container | 401 | `{success:false, message:"Invalid or expired token"}`; no `stack`; no correlation echo. | 14 ms | Live Express | PASS |
| Customer health with Gemini probe query | `GET /api/ai/health?probe=gemini` as customer | Express → FastAPI | 200 | Probe ignored; no provider call triggered; normal health returned. | — | Live Express/FastAPI | PASS |
| Spoofed `user_id` in chat body | `POST /api/ai/chat` `{message:"hello", user_id:<User B id>}` + correlation header | Express container | 400 | `VALIDATION_ERROR`; `"user_id" is not allowed`; correlation header **not echoed**; body did not include `stack`. | 20 ms | Live Express | PASS |
| Chat missing `message` | `POST /api/ai/chat` `{conversationId:null}` | Express container | 400 | `VALIDATION_ERROR`; `"message" is required`; field `message`. | 12 ms | Live Express | PASS |
| Invalid `user_id` type | `POST /api/ai/chat` `{message:"hello", user_id:123}` | Express container | 400 | `VALIDATION_ERROR`; field `user_id` is not allowed. | 6 ms | Live Express | PASS |
| Unknown/extra body field | `POST /api/ai/chat` `{message:"hello", injected:true}` | Express container | 400 | `VALIDATION_ERROR`; `"injected" is not allowed`. | 10 ms | Live Express | PASS |
| Chat without token | `POST /api/ai/chat` no Authorization | Express container | 401 | `No token provided`. | 7 ms | Live Express | PASS |
| Stream without token | `POST /api/ai/chat/stream` no Authorization | Express container | 401 | `No token provided` (JSON, not SSE). | 8 ms | Live Express | PASS |
| Stream missing message | `POST /api/ai/chat/stream` `{}` | Express container | 400 | `VALIDATION_ERROR`; `"message" is required` (JSON, pre-stream). | 21 ms | Live Express | PASS |
| Conversation ID too short | `GET /api/ai/conversations/bad` + correlation header | Express container | 400 | `VALIDATION_ERROR` `Invalid conversation id`; no `stack`; request correlation not echoed. | 14 ms | Live Express | PASS |
| Conversation not found (valid-format ID) | `GET /api/ai/conversations/phase4-probe-0001` + `X-Correlation-Id: phase4-conv-corr-001` | Express → FastAPI | 404 | `CONVERSATION_NOT_FOUND` "Conversation not found."; correlation ID echoed; response includes `stack` (dev mode). | 93 ms | Live Express/FastAPI + Atlas | PASS (with security finding F2) |
| Conversation not found (9-char hyphenated ID that passes regex) | `GET /api/ai/conversations/not-valid` | Express → FastAPI | 404 | `CONVERSATION_NOT_FOUND`; generated correlation ID echoed; `stack` present. | 68 ms | Live Express/FastAPI | PASS (with F2) |
| Conversation without token | `GET /api/ai/conversations/phase4-probe-0001` no Authorization | Express container | 401 | `No token provided`; no `stack`. | 26 ms | Live Express | PASS |
| Unknown `conversationId` supplied to chat/stream | `POST /api/ai/chat` (and stream) with non-existent valid conversation ID | Express → FastAPI | 404 | `CONVERSATION_NOT_FOUND` returned before generation; conversation creation occurs only when ID is omitted. | — | Live Express/FastAPI | PASS |
| Correlation-ID consistency across status classes | Compare supplied `X-Correlation-Id` on 200, 400, 401, 404 | Express container | 200/400/401/404 | Echoed on health 200 and conversation 404; absent on 400 validation and 401 auth responses (including when header was supplied). | — | Live Express (timed re-run) | **Finding F3** (behavior observed; not fixed) |
| Error-body stack exposure | Inspect JSON bodies for `stack` across 400/401/404 | Express container | 400/401/404 | 400 and 401 bodies contain no `stack`; 404 conversation responses contain a `stack` string (dev mode). | — | Live Express | **Finding F2** (security) |

**Notes.** `POST /api/ai/chat` with a missing/invalid body never reached Gemini. The absence of `user_id` in the validated chat schema plus server-side identity derivation from the JWT is the mechanism that blocks client-side identity spoofing. A first validation pass produced similar results (all 400/401/404/200 as above; e.g., spoofed `user_id` 182 ms, extra field 15 ms, missing message 6 ms); the table reports the timed re-run because it recorded correlation headers and body fields uniformly.

---

## 6. Gemini Connectivity and Quota Condition (Phase 4.2)

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Layered provider diagnostic (A1) | `test_gemini_connectivity.py --layers A1 --retries 0 --timeout 20` | Recommendation container → public Gemini endpoint | 429 | DNS/TCP/TLS reachable; key present and configured; configured/requested model `gemini-3.5-flash`; provider returned `RESOURCE_EXHAUSTED` with free-tier quota message (20 requests/day). No key value printed. | — (diagnostic not timed) | Real Gemini endpoint | PASS (diagnostic) |
| Live provider/SDK/LangChain/LangGraph happy-path generation | Diagnostic layers beyond A1 / controlled live chat calls | Container/host → Gemini | 429 | Repeated 429 at reply stage; a single extraction call was intermittently admitted (see rows in §7 and §13: 200 OK at 06:05:10 and 06:21:01). Happy-path provider generation could not be sustained. | — | Real Gemini endpoint | **BLOCKED** (quota) |
| Controlled non-generation probes during this phase | Health, validation, ownership, tools, bridge, browser UI checks | Multiple | 200/400/401/404 | No further Gemini generation calls beyond the two controlled Express calls and the single browser prompt; quota not spammed. | — | Real services | PASS |

**Quota observations.** The quota condition was real and provider-side. Extraction (structured intent/preference JSON) occasionally succeeded while the immediately following reply call was rejected with 429, producing the documented deterministic fallback (`degraded: true`, `errors:[{code:"reply_generation_failed",stage:"reply"}]`). A stream call whose extraction phase received 429 twice terminated with an SSE `error` frame (`ai_unavailable`). The browser turn at 06:21Z again received 200 OK for extraction and 429 for both reply attempts. These are honest real outcomes, not passes for LLM-generated content.

---

## 7. Live Chat and Streaming Through Express (Phase 4.2)

Both calls used the dedicated User A JWT, a **new conversation** (no `conversationId` supplied), correlation headers, and the real Express → FastAPI → Gemini/Mongo/vector/tool stack.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Live non-streaming chat, controlled single call | Node fetch `POST /api/ai/chat` `{message:"Find a good biryani restaurant in Jaipur"}` corr `phase4-chat-live-002` | Express → FastAPI → Gemini/tools/Atlas | 200 | Response `{success, data, message, meta}`; `intent=menu_search`; preferences Jaipur + biryani; `recommendations=[]`; `sources=[restaurant_description chunk score 0.9231, "Royal Spice Hub Jaipur"]`; `rag_used=true`, `ml_used=false`, `degraded=true`, `errors=[{code:"reply_generation_failed",stage:"reply"}]`; `token_usage` 1082/599/1681; tool trace: `search_restaurants` ok 68.7 ms, `retrieve_restaurant_knowledge` ok 1,149.51 ms; server `latency_ms`: receive 1, load 2.92, classify_intent 16,514.27, discover 1,157.38, generate_response 1,274.42, total 18,985.11. Container logs: extract attempt 1 = 429, attempt 2 = **200 OK at 06:05:10**; reply attempts 1 & 2 = 429. | 19,639 ms wall (server AI total 18,985.11 ms) | Live Express, FastAPI, Gemini, Atlas, tools | **PASS (degraded)** for API/fallback contract; LLM answer **BLOCKED** |
| Live SSE stream, controlled single call | Node fetch `POST /api/ai/chat/stream` corr `phase4-stream-live-002` | Express → FastAPI → Gemini/tools/Atlas | 200 | Headers at 115 ms: `content-type: text/event-stream; charset=utf-8`, `cache-control: no-cache, no-transform`, `connection: keep-alive`, `x-accel-buffering: no`, `transfer-encoding: chunked`. Frames: `status accepted` @116 ms, `status receive_message completed` @317 ms, `status load_context completed` @322 ms, `error` @1,416 ms `{success:false, code:"ai_unavailable", message:"The AI assistant is receiving a lot of requests right now. Please try again in a moment."}`. Container logs: extract 429 ×2 → `ai_turn_failed reason=quota_exceeded` → `ai_chat_stream_error error_code=ai_unavailable`, latency 1,309.31 ms. | Headers 115 ms; first byte 116 ms; total 1,418 ms | Live Express, FastAPI, Gemini | **PASS (degraded)** for SSE headers/error frame; happy path **BLOCKED** |
| Failed-stream persistence side effect | Read-only Atlas audit after the stream error | Atlas direct read | n/a | The stream thread has **no conversation document**; `ai_checkpoints` = 4 docs, `ai_checkpoint_writes` = 42 docs, keyed by the failed thread, TTL-expiring (~30 days), inaccessible through the conversations API. | — | Real Atlas | PASS (observed; see F6) |
| Live happy-path chat answer, recommendation cards, menus, availability via chat | Would require successful Gemini extraction + reply | — | — | Not achieved; reply stage returned 429 in every live attempt. | — | — | **BLOCKED** (quota) |
| Live mid-stream stop/cancel and true provider token streaming | Browser click stop while tokens flow | — | — | Not exercised live to avoid further Gemini calls; proxy abort verified by automated test (§12); token frames are application-chunked, not provider streaming (§12). | — | — | **NOT VERIFIED** live / **BLOCKED** happy path |

---

## 8. Eight AI Tools Verification (Phase 4.4)

Tools were executed on the host venv using the real tool registry, real `StructuredTool` wrappers, real Pydantic schemas, real MongoDB/Atlas connections, the real `MLAdapter`/NCF checkpoint, the real embedding model, and the real Express internal availability bridge. Host real-runtime initialization took **3,727 ms**. Script: `bmt_phase4_tools_test.py`; raw output: `bmt-phase4-tools-result.json`.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Tool registration and schemas | Import registry; compare `TOOL_NAMES` and schemas | Host Python real runtime | n/a | 8 `TOOL_NAMES`, 8 structured tools, registry matches; all schemas strict with `extra="forbid"`; fields as designed: `search_restaurants` (city, area, cuisines, budget_max, budget_min, keyword, limit), `get_personalized_recommendations` (candidate_restaurant_ids required, has_history, fallback_scores), `retrieve_restaurant_knowledge` (query required, limit, restaurant_id, city, source_type, min_score), `get_restaurant_details` (reference), `get_menu_details` (restaurant_reference etc.), `check_restaurant_availability`, `get_user_preferences`, `get_recommendation_explanation`. | 19.82 ms | Source registry + Pydantic | PASS |
| 1. `search_restaurants` | Real MongoDB queries: Jaipur; Mumbai; Kota + biryani; Mumbai budget ≤1000 + keyword biryani | Host → MongoDB Atlas (discovery data) | n/a | Jaipur → 1 (`Royal Spice Hub Jaipur`, cuisines North Indian/Mughlai/Tandoor); Mumbai → 7 (`The Table`, `The Johri`, `Avora`, `Bukhara`, `Olive & Ember`, `Retro Bites`, `Urban Platter`); Kota + biryani → 1 (`Elara`); Mumbai budget ≤1000 + keyword biryani → 0. Cards include slug, city, area, cuisines, cost, has_menu/has_tables flags. | 249.53 ms total (43.45 / 51.55 / 80.47 / 74.05 ms) | Real MongoDB | PASS |
| 2. `get_personalized_recommendations` | Real `MLAdapter` with NCF checkpoint, no-history and has-history variants | Host Python → local checkpoint | n/a | `MLAdapter` checkpoint available and loaded; requested users are not in the checkpoint's synthetic vocabulary, so `ml_used=false`, `fallback_reason="user_not_in_model_vocabulary"`, `scores_count=0`; modes `structured_fallback` (no history) and `history_informed_fallback` (has history); returned keys include `fallback_reason`, `ml_used`, `mode`, `model_user`, `scores`. | 7,722.88 ms for both calls (includes cold model load) | Real ML checkpoint + real tool logic | PASS (contract + honest fallback; see F7) |
| 3. `retrieve_restaurant_knowledge` | Real vector searches: "biryani"; warm "cozy italian"; filtered by restaurant ID | Host → Atlas `BMT_Vector.knowledge_chunks` + real E5 model | n/a | Biryani → 5 results (Bukhara Mumbai `menu_item` chunks; scores 0.9260, 0.9251, 0.9247 and lower); warm cozy Italian → 3 results (Urban Platter; top item Tandoori Roti 0.9141 — observed relevance limit, see F8); filtered by restaurant ID → 1 result (`restaurant_description` for Royal Spice Hub Jaipur, score 0.9295). Metadata includes city/category/item fields; no errors. | 39,581.24 ms total (includes cold embedding-model load/HF check) | Real Atlas vector search + E5 | PASS |
| 4. `get_restaurant_details` | Resolve references: `the-table`, `royal-spice-hub-jaipur`, unknown slug | Host → MongoDB Atlas | n/a | The Table → full details keys (`restaurant`, `description`, `tags`, `opening_hours` 7 day keys, `booking_policy`, `menu` 3 categories / 9 items, `reviews` 1). Royal Spice Hub Jaipur → details present with 0 menu items and 0 reviews, cost for two 1200, tags. Unknown → `None`. | 859.51 ms total | Real MongoDB | PASS |
| 5. `get_menu_details` | `the-table` all items; `the-table` query pizza + veg_only; Jaipur; unknown | Host → MongoDB Atlas | n/a | The Table → `found:true`, 3 categories (`Desserts`, `Starters`, `Main Course`), 9 total items, 5 returned by default (Chocolate Brownie 130 veg, Chole Bhature 220 veg, Crispy Chilli Chicken 290 non-veg, ...); query pizza + veg → 0 matches; Royal Spice Hub Jaipur → 0 items (found restaurant, no menu); unknown → `found:false`. | 18.64 ms total | Real MongoDB | PASS |
| 6. `check_restaurant_availability` | Real tool calls through tool → Express internal bridge → availability service → MongoDB: Domino's Kota `dominos-pizza-mahaveer-nagar` on 2026-12-27 and 2026-12-28 guests 2; The Table; Jaipur; unknown slug; guests 50 | Host tool → Express bridge → MongoDB | 200 (bridge) | Domino's 2026-12-27 → 14 slots (09:00–…), 2 tables both capacity 2 `indoor_dining`, 2 available; 2026-12-28 → 3 slots (09:00, 09:30, 10:00), 2 tables available; The Table → 0 slots / 0 tables; Royal Spice Hub Jaipur → 0/0; unknown slug → 0/0; guests 50 → 0/0. No bookings or payments created. | 3,552.43 ms total (916.19 / 641.73 / 517.50 / 429.56 ms for first four cases) | Real bridge + MongoDB availability | PASS (with unknown-branch semantics finding F5) |
| 7. `get_user_preferences` | Bound separately to User A and User B via runtime context | Host → MongoDB Atlas user/favorites/bookings/interactions | n/a | Both runs report `bound_user_matches_expected=true` (binding isolates users); new test accounts: `has_history=false`, 0 interactions/favorites/bookings/recent, `language="en"`, empty top cuisines/cities; expected keys returned; no errors. | 475.9 ms total | Real MongoDB | PASS |
| 8. `get_recommendation_explanation` | Known restaurant `the-table`; unknown restaurant | Host → MongoDB details + Atlas vector evidence | n/a | The Table → `found=true`, `details_present=true`, 3 knowledge chunks (scores 0.9064 / 0.9033 / 0.9027; real menu category/item chunks from The Table), `previous_reason="Matches your cuisine preference"`, `matched_preferences=["Italian","cozy dinner"]`, `ranking_mode="structured"`, `recommendation_score=0.8`, `evidence_gaps=[]`; unknown → `found=false`, gaps `["restaurant_not_found"]`. | 594.09 ms total | Real MongoDB + Atlas vector | PASS |
| Tool validation and error handling | Pydantic invalid inputs; runtime unsupported `source_type`; live bridge 401 (wrong secret); live unreachable backend | Host Python + live Express bridge | 401 for wrong-secret bridge; 200 in real calls | Pydantic rejects: extra `user_id`, extra unknown field, invalid calendar date 2026-02-30, guests 0, guests 51, empty candidates, bad `source_type` pattern, arguments to `get_user_preferences` (all `ValidationError`). Valid-but-unsupported `source_type="bogus_source"` → runtime `ValueError("source_type is not supported")` in 11.5 ms with tool trace `status:"error"`, `error_code:"ValueError"`. Wrong bridge secret → HTTP 401 mapped to `AvailabilityUnavailableError` (`availability_unavailable`) in 294.33 ms. Unreachable backend → same error class, ConnectTimeout, 2,312.0 ms. Both write error trace entries. | 2,617.83 ms (suite total); sub-timings above | Real Pydantic/runtime/HTTP | PASS |

**Interpretation notes.** Every tool behaved according to its contract. Two capability limitations are inherent to current data/models rather than tool defects: (1) personalized recommendations always fall back because the deployed NCF checkpoint was trained on synthetic user/restaurant identifiers; (2) availability for restaurants without configured tables/slots (and for unknown slugs) is returned as empty sets, which is existing availability-service semantics. Nothing was altered in models, embeddings, or availability logic.

---

## 9. MongoDB Persistence, Memory, Restart, Ownership, and Deletion (Phase 4.5)

Audits used read-only direct Atlas reads (temporary host scripts, no direct writes/deletes) plus real traffic through Express. Raw evidence: `bmt-phase4-mongo-persist.json`, `bmt-phase4-ownership-result.json`, `bmt-phase4-restart-delete-result.json`, `bmt-phase4-delete-verify.json`, `bmt-phase4-browser-cleanup.json`.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Conversation document after live chat | Read-only query by the dedicated conversation ID | Atlas direct read | n/a | Document found; owner is User A; fields `_id, user_id, title, created_at, updated_at, expires_at, preferences, messages`; 2 messages with roles `["user","assistant"]`; `expires_at` present; TTL remaining ~2,591,624.6 s (~30 days). | — | Real Atlas application DB | PASS |
| Indexes | Inspect collection indexes | Atlas direct read | n/a | `_id_`; compound `ai_conversations_user_updated {user_id:1, updated_at:-1}`; TTL `ai_conversations_expires_ttl` on `expires_at` with `expireAfterSeconds: 0`. | — | Real Atlas | PASS |
| LangGraph checkpoints for the conversation | Count documents and inspect latest snapshot | Atlas direct read | n/a | `ai_checkpoints` = 8 docs, `ai_checkpoint_writes` = 73 docs; AI collections present: `ai_conversations`, `ai_checkpoints`, `ai_checkpoint_writes`; latest checkpoint `checkpoint` field is binary msgpack (6,387 bytes) with `checkpoint_id`, `thread_id`, `parent_checkpoint_id`, `metadata` (`source`, `step`, `parents`); TTL index `created_at_1` with `expireAfterSeconds: 2,592,000` (30 days). | — | Real Atlas | PASS |
| Conversation ownership through Express | User A `GET`; User B `GET`/`DELETE`; User A `GET` again (correlation `phase4-ownership`) | Express → FastAPI → Atlas | 200 / 404 / 404 / 200 | User A reads conversation with `conversation_id`, timestamps, 2 messages, preferences. User B gets `CONVERSATION_NOT_FOUND` on read and delete; User A read still returns 200 with 2 messages afterwards. | A GET 278 ms; others — (see post-restart timings below) | Live proxy + Atlas | PASS |
| Recommendation container restart (only that container) | `docker restart bookmytable-recommendation`; poll health | Docker / FastAPI container | 200 after restart | Restart command completed in 4,279 ms; container healthy after 10,620 ms total; same container ID; other three containers unchanged; idle memory 97.61 MiB. | 4,279 ms restart; 10,620 ms to healthy | Docker + FastAPI healthcheck | PASS |
| Health after restart | `GET /api/ai/health` via Express with User A token | Express → restarted FastAPI | 200 | `mongo=true`; Gemini configured; NCF `checkpoint_available=true`, `loaded=false` (lazy load after restart, see F13); RAG and availability bridge configured. | 7,689 ms | Live | PASS |
| Persistence and isolation after restart | User A `GET`; User B `GET`/`DELETE`; User A `GET` again | Express → restarted FastAPI → Atlas | 200 / 404 / 404 / 200 | User A conversation retrieved with 2 messages, original title and intents intact; User B reads 404 and delete 404; User A still sees 2 messages. | A GET 91 ms; B GET 77 ms; B DELETE 64 ms; A GET 61 ms | Live + Atlas | PASS |
| Owner deletion | User A `DELETE /api/ai/conversations/{id}` corr `phase4-delete-own-001`; then GET, second DELETE, and GET of failed-stream ID | Express → FastAPI → Atlas | 200 / 404 / 404 / 404 | Delete 200 `{success:true, data:{conversation_id:<id>, deleted:true}, meta.correlationId:"phase4-delete-own-001"}`; subsequent GET 404 (`CONVERSATION_NOT_FOUND`); repeated DELETE 404; failed-stream thread ID GET 404. | DELETE 331 ms; GET 64 ms; DELETE 67 ms; stream-ID GET 89 ms | Live + Atlas | PASS |
| Atlas cleanup for deleted test conversation | Count conversation, checkpoints, checkpoint writes for deleted ID | Atlas direct read | n/a | conversation docs = 0; checkpoint docs = 0; checkpoint_write docs = 0. | — | Real Atlas | PASS |
| Orphan failed-stream thread | Count docs for the thread from the live stream error | Atlas direct read | n/a | Conversation docs = 0; `ai_checkpoints` = 4; `ai_checkpoint_writes` = 42; no API-visible conversation; TTL applies (~30 days). Left intentionally (no direct Mongo deletion). | — | Real Atlas | PASS (observation; F6) |
| Browser-created conversation cleanup | After UI delete, count docs for the browser conversation and recheck other threads | Atlas direct read | n/a | Browser thread: 0 conversation, 0 checkpoints, 0 checkpoint writes. Earlier deleted API thread still 0/0. Failed-stream orphan still 4 checkpoints / 42 writes. | — | Real Atlas | PASS |

**Memory and restoration quality.** Conversation state survived a process restart because it is stored in Atlas (LangGraph checkpointer + application conversation collection), and ownership checks were re-enforced after restart. The delayed first `/api/ai/health` response after restart (7.7 s) reflects cold startup reconnections; the second call through the browser session was normal.

---

## 10. RAG and Vector Index Audit (Phase 4.6)

Audit was performed with a read-only host script (`bmt_phase4_search_and_vector_audit.py`) reading `BMT_Vector.knowledge_chunks` (all 103 documents) and list-search-index metadata, plus live retrieval evidence from chat and tools and source-code inspection. No embeddings were regenerated or modified.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Vector collection count and index | Atlas count + list search indexes + inspect definition | Atlas direct read (`BMT_Vector`) | n/a | Collection `knowledge_chunks` exact count = **103** (estimated 103; all 103 sampled). Index `knowledge_chunks_vector_index` type `vectorSearch`, status `READY`; vector field `embedding` (384 dimensions, cosine); filter fields `restaurant_id`, `source_type`, `metadata.city`, `metadata.cuisine`, `metadata.is_active`, `metadata.embedding_model`. | — | Real Atlas | PASS |
| Embedding integrity | Validate every document's vector and metadata | Atlas direct read | n/a | 103/103 vectors have 384 components; 103/103 unit norm (0 non-unit); `metadata.embedding_model = "intfloat/multilingual-e5-small"` for 103/103; duplicate chunk IDs = 0 (103 unique); duplicate text chunks = 0. | — | Real Atlas | PASS |
| Coverage and metadata distribution | Aggregate all documents | Atlas direct read | n/a | Types: `restaurant_description` 15, `menu_category` 25, `menu_item` 61, `review` 2. Distinct restaurants = 15 (top: 18, 17, 16, 14, 13, 13 docs; several with 1–4). Cities: Mumbai 80, Kota 21, Jaipur 1, New Delhi 1. `metadata.is_active`: true 96, false 7 (status suspended). Metadata keys include city, cuisine, is_active, status, restaurant_name, embedding_model, category_name, item_name, food_type, rating, etc. | — | Real Atlas | PASS (coverage limits in F8) |
| E5 prefix and filter implementation | Source inspection of embedding helpers and vector filter builder | Source code | n/a | Constants `PASSAGE_PREFIX = "passage: "` and `QUERY_PREFIX = "query: "`; `embeddings.py` applies document/query prefixes respectively; model pinned to `intfloat/multilingual-e5-small`; `build_vector_filter(active_only=True)` filters active documents; 7 inactive/suspended docs excluded by design. | — | Source code | PASS |
| Live RAG in the degraded chat response | Live `POST /api/ai/chat` (see §7) | Express → FastAPI → Atlas vector | 200 | Real vector source returned: `restaurant_description` chunk for "Royal Spice Hub Jaipur", score 0.9231; `rag_used=true`, `rag_attempted=true`, `rag_empty=false`; tools trace shows `retrieve_restaurant_knowledge` ok (1,149.51 ms). | (within chat call) | Real Atlas vector search | PASS (retrieval); LLM grounded wording **BLOCKED** |
| Live RAG inside tools | `retrieve_restaurant_knowledge` and `get_recommendation_explanation` (see §8) | Host real runtime → Atlas vector | n/a | Real chunks returned for "biryani" (Bukhara menu items, 0.926/0.9251/0.9247) and for The Table explanation (0.9064/0.9033/0.9027, menu category/item chunks); filtered query returned 1 correct description chunk (0.9295). | 39,581 ms cold tool test; 594 ms explanation test | Real Atlas vector + E5 | PASS |
| Live LLM context-use and groundedness | Would require a successful reply generation citing retrieved chunks | — | — | Reply stage 429 in all live attempts; cannot assert the model's wording is grounded in the retrieved chunks. | — | — | **BLOCKED** (quota) |
| Observed retrieval quality behaviors | Review live retrieval and degraded outcomes | Live + Atlas read | n/a | Only 103 chunks / 15 restaurants (Mumbai 80; Jaipur 1; New Delhi 1). "Warm cozy Italian" top hit was a Tandoori Roti item (0.9141). The live Jaipur Italian prompt returned a Jaipur description source but zero recommendations after filters. These are data/ranking limitations, not integrity failures. | — | Real Atlas + live responses | Observation (F8; no changes made) |

---

## 11. Live Availability Bridge and Booking-Safety Boundary (Phase 4.7)

The bridge is Express `GET /api/ai/internal/availability` protected by the shared internal secret, calling the existing availability logic (`generateAvailability`) against MongoDB. The secret was read from the nested recommendation `.env` by a temporary host probe and never printed. Timings are from `bmt_phase4_avail_probe_timed.py` → `bmt-phase4-avail-retime.json`; tool-level results are in §8.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Bridge with valid internal secret (Jaipur branch) | `GET /api/ai/internal/availability?branchSlug=royal-spice-hub-jaipur&date=2026-12-28&guests=2` + `X-Internal-Secret` | Host → Express localhost:5000 → availability service → MongoDB | 200 | `{success:true, data:{tables:[], slots:[]}}` — branch exists but has no configured tables/slots/availability for that date; response is real data, not invented. | 219.1 ms | Live Express + MongoDB | PASS |
| Bridge without secret | Same query, no header | Express | 401 | `{success:false, message:"Unauthorized"}`. | 29.1 ms | Live Express | PASS |
| Bridge with wrong secret | Same query, wrong header value | Express | 401 | `{success:false, message:"Unauthorized"}`. | 8.0 ms | Live Express | PASS |
| Bridge with invalid calendar date | `date=2026-02-30` + valid secret | Express | 400 | `VALIDATION_ERROR` "Invalid query parameters"; field `date` invalid value. | 37.8 ms | Live Express | PASS |
| Bridge guests = 0 | `guests=0` + valid secret | Express | 400 | `VALIDATION_ERROR`; `guests` must be ≥ 1. | 20.0 ms | Live Express | PASS |
| Bridge guests = 51 | `guests=51` + valid secret | Express | 400 | `VALIDATION_ERROR`; `guests` must be ≤ 50. | 30.7 ms | Live Express | PASS |
| Bridge unknown branch slug | `branchSlug=no-such-branch-phase4` + valid secret | Express → availability service | 200 | `{success:true, data:{tables:[], slots:[]}}`; unknown slug is treated as no availability rather than 404 (existing semantics; finding F5). | 84.5 ms | Live Express + MongoDB | PASS (with F5) |
| Bridge rejects extra `user_id` query param | Valid query + `user_id=abc` + valid secret | Express | 400 | `VALIDATION_ERROR` "Invalid query parameters" (strict query schema; no caller identity accepted). | 17.1 ms | Live Express | PASS |
| Real availability data — Domino's Kota | `branchSlug=dominos-pizza-mahaveer-nagar&date=2026-12-27&guests=2` + valid secret | Express → availability service → MongoDB | 200 | 14 slots (`09:00`, `09:30`, `10:00`, `10:30`, `11:00`, …) and 2 tables (both capacity 2, `indoor_dining`, both available). | 424.2 ms | Live Express + MongoDB | PASS |
| Tool-level availability through real bridge | `check_restaurant_availability` tool calls (see §8) | Host tool → Express bridge → MongoDB | 200 | Same Domino's data returned inside tool: 14 slots / 2 available tables; 2026-12-28 → 3 slots / 2 tables; branches with no configured availability → 0/0. Auth forwarding from tool to bridge works with the real shared secret (configured length 64). | 3,552.43 ms suite total; 429–916 ms per positive call | Live bridge + MongoDB | PASS |
| Bridge authentication failure mapped in tool | Tool called with wrong bridge secret (live HTTP 401) | Host tool → Express | 401 | `AvailabilityUnavailableError` code `availability_unavailable`; tool trace status error; no fabricated availability returned. | 294.33 ms | Live Express + tool | PASS |
| Bridge unreachable mapped in tool | Tool configured to an unreachable backend base URL | Host tool runtime | n/a (ConnectTimeout) | Same `AvailabilityUnavailableError` code `availability_unavailable`; trace error. | 2,312.0 ms | Tool runtime | PASS |
| Booking/payment side effects | Review test actions and Atlas writes | System-wide | n/a | No booking or payment was created by bridge probes or tool calls; only read/availability-computation endpoints were exercised. | — | Live + review | PASS |

---

## 12. SSE Streaming Architecture and Verification (Phase 4.8)

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| FastAPI SSE frame design | Read `app/api/v1/ai_chat.py` stream generator | Source inspection | n/a | `astream_chat` consumes LangGraph `stream_mode="updates"` node updates and emits `status` frames for stages (`accepted`, `receive_message`, `load_context`, `classify_intent`, `discover`, `generate_response`, `finalize`, with friendly labels); after the graph finishes, the final assistant text is split via `iter_text_chunks` into `token` frames; then `done` or `error`. The streaming helper emits SSE comment heartbeats (`: keep-alive`) while a stage is slow (3 observed live during the long classify/discover stages). Headers include no-cache/no-transform, keep-alive, `X-Accel-Buffering: no`. **This is application-level chunking, not Gemini token-by-token streaming** (F9). | — | Source code | PASS (design understood; token streaming limitation F9) |
| Express proxy SSE forwarder | Read `chat.service.js` / `chat.controller.js` | Source inspection | n/a | Uses `fetch` + stream reader; `flushHeaders`; writes SSE chunks with backpressure drain handling; sets `X-Accel-Buffering: no`; client disconnect (`res close` / `req aborted`) aborts upstream via `AbortController`; pre-stream failures go to JSON error handler; post-open failures end with a final `event: error` JSON frame; timeouts align at 140 s chat / 145 s stream / 30 s health. No internal FastAPI URL or secret exposed to browser. | — | Source code | PASS |
| React SSE client | Read `aiChat.service.js`, `useAiChat.js` | Source inspection | n/a | `sendAiChatMessageStream` uses `fetch` + `ReadableStream` SSE parser for `status`, `restaurant`, `token`, `done`, `error`; `AbortController` stop; JSON fallback only on transport failure before events; `parseAiSseFrame` exported for tests. | — | Source code | PASS |
| Live SSE error path through Express | Controlled stream call (see §7) | Express → FastAPI → Gemini | 200 | Headers at 115 ms; first byte 116 ms; `status` frames accepted @116, receive_message @317, load_context @322; `error` frame @1,416 with `code:"ai_unavailable"` friendly message; stream ended at 1,418 ms; no dangling connection. | 115 ms headers; 1,418 ms total | Live | PASS (degraded) |
| Live SSE complete path through browser | Single browser prompt (see §13) | Browser → Express → FastAPI → Gemini/Atlas | 200 | 13 SSE event frames plus 3 `: keep-alive` comment blocks during long stages: 7 `status` frames (accepted, receive_message, load_context, classify_intent, discover, generate_response, finalize), 5 `token` frames (25/31/30/23/8 chars), 1 `done`; response ended normally with degraded fallback; UI updated progressively during the request. | 49,700.94 ms network duration | Live browser + network capture | PASS (degraded); LLM happy path **BLOCKED** |
| Proxy streaming behavior tests | `node --test --test-concurrency=1 tests/ai.chatbot.proxy.test.mjs` (34 tests) | Host Node (stubbed upstream HTTP) | various | 34 passed, 0 failed; includes: mid-stream FastAPI error event forwarded verbatim without duplicate; upstream socket drop after chunks → final SSE error frame in 61.4 ms; upstream stall after stream open → `AI_TIMEOUT` error frame in ~1,221.9 ms; browser disconnect aborts upstream request in 42.88 ms. | Suite 8,815 ms; individual timings above | Automated suite (Node) | PASS |
| True provider token streaming | Compare actual frames with Gemini streaming semantics | Live evidence + code | n/a | Not present: token frames carry slices of the already-completed fallback/final message, produced after graph completion; live happy-path provider token stream not observed. | — | Code + live capture | **NOT VERIFIED / design limitation F9** |
| Live stop/cancel mid-stream in browser | Would click stop during a live answer | Browser | — | Not exercised live (avoid additional Gemini calls); proxy abort verified by automated test; stop button presence during live in-flight request verified. | — | — | **NOT VERIFIED** live |

---

## 13. React Browser End-to-End Verification (Phase 4.9)

Browser E2E used the running web app at `http://localhost:8080` in the built-in desktop browser session (viewport 654×670, desktop user agent) with dedicated **User A** signed in through the real login form. Credentials were supplied to the page by a temporary localhost-only helper (`127.0.0.1:59997`) so they never appeared in tool output; the helper was stopped and the port confirmed closed immediately after login. Evidence was collected via in-page DOM/Performance APIs and browser network/console inspection. Screenshot of the opened widget (empty state, 92,913 bytes) is in the browser temp directory referenced in §17.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Login as User A through real login page | Open `/login`, fill email + password via native React-compatible input events, submit form | Headless browser → React app → live backend auth | — | Login succeeded; redirected to `/profile/bookings`; `localStorage` contains session token and user object (values not printed/captured); no credential exposed in transcript. | ~840 ms from submit to authenticated redirect | Live React UI + backend | PASS |
| Widget mount location observation | Check for launcher before/after navigating from `/profile/bookings` to `/` | Browser | n/a | No AI launcher on `/profile/bookings` (widget is mounted only in `PublicLayout`); launcher appears on `/` (label "Open Table Assistant — AI restaurant finder", text "Ask AI", rect 104×47 at left 510, top 600 in 654×670 viewport). | — | Live DOM + source (`PublicLayout.jsx`) | PASS (observation: profile route does not mount widget by design) |
| Open widget — initial UI | Click `[data-testid="ai-chat-launcher"]`; inspect dialog DOM and screenshot | Browser | n/a | Dialog `role="dialog"`, `aria-modal="true"`, `aria-label="Table Assistant"`; panel 413×553 at left 198, top 103 (fits 654×670 viewport with margins); header "Table Assistant AI · Real restaurants · personalized picks"; empty state heading "What are you in the mood for?"; 6 suggested prompts; input placeholder "Ask about cuisine, budget, vibe…"; Send present but disabled with empty draft; history toggle, New conversation, Close buttons present; no auth gate; no stop button at rest; no error banner. Screenshot captured. | Click-to-open < 500 ms wait window | Live React UI | PASS |
| Single live message through the widget | Click suggested prompt "Find a romantic Italian dinner in Jaipur"; sample DOM every 40 ms for ~22 s, then continue sampling every 80 ms up to 90 s; capture network entry and SSE body | Browser → Express `localhost:5000` → FastAPI → Gemini/Atlas | OPTIONS 204; POST 200 | POST `http://localhost:5000/api/ai/chat/stream` completed with 200 in 49,700.94 ms (OPTIONS 204 in 46.06 ms). Request body was exactly `{"message":"Find a romantic Italian dinner in Jaipur"}` — no `user_id`. Request carried Authorization/Content-Type/Origin headers; **no** `x-internal-secret` or `x-user-id` header. Response headers: `content-type: text/event-stream; charset=utf-8`, `cache-control: no-cache, no-transform`, `connection: close`, `x-accel-buffering: no`, `x-correlation-id` present, `transfer-encoding: chunked`. | 49,700.94 ms network; UI first status change at ~54 ms | Live browser → proxy → FastAPI | **PASS (degraded)**: UI, proxy, SSE contract work; reply content was fallback due to 429. LLM answer **BLOCKED** |
| In-flight status progression | Poll DOM for stop button, input disabled state, and status labels | Browser | n/a | Stop button present and input disabled from ~54 ms after click until completion. Observed labels in order: "Connecting to the assistant" (~54 ms), "Reading your message" (~801 ms), "Loading conversation context" (~847 ms), then in later sampling "Understanding your request", "Searching verified restaurants" (+5.2 s), "Writing a grounded response" (+6.3 s), "Finalising your answer" (+6.4 s), then final answer rendered (+6.45 s). This proves progressive SSE status delivery through Express into React, not a single buffered response. | See labels; total 49.7 s | Live DOM + SSE body | PASS |
| SSE frames received by browser | Parse captured response body from network entry | Browser network capture | 200 | 16 SSE blocks: **13 event frames** — **7 `status`** (`accepted`/started, `receive_message`/completed, `load_context`/completed, `classify_intent`/completed, `discover`/completed, `generate_response`/completed, `finalize`/completed), **5 `token`** (lengths 25, 31, 30, 23, 8 chars — total 117 chars), **1 `done`** — plus **3 `: keep-alive` comment blocks** emitted during the long classify/discover stages. Body length 2,538 chars. No `event: error`. | — | Live browser network body | PASS (structure); token frames are app-level chunking (F9) |
| Done payload and server timeline | Inspect `done` JSON and recommendation container logs for this turn | Browser network + container logs | 200 | `done`: message = deterministic fallback "I couldn't find verified restaurants matching all those preferences. Try relaxing the cuisine, area or other filters."; `intent="restaurant_discovery"`; preferences city Jaipur, cuisines `[Italian]`, ambience `[romantic]`; `recommendations=[]`; 3 follow-up suggestions ("Remove budget filter", "Try another cuisine", "Change area"); 1 real source (`restaurant_description` chunk, Royal Spice Hub Jaipur, score 0.9283); metadata `rag_used=true`, `rag_attempted=true`, `rag_empty=false`, `ml_used=false`, `ranking_mode="structured"`, `fallback_reason=null`, `model="gemini-3.5-flash"`, **`degraded=true`**, `errors=[{code:"reply_generation_failed",stage:"reply"}]`, token usage 1081/656/1737. Server latency: receive_message 1.84, load_context 3.2, classify_intent 28,303.94, discover 19,305.56, generate_response 1,066.76, total 48,760.44 ms. Logs: Gemini `generateContent` **200 OK at 06:21:01.815** (extraction), reply attempts **429 at 06:21:21.637 and 06:21:22.233** (`quota_exceeded`), stream completed degraded at 06:21:22.416. | 48,760.44 ms server AI total | Live Gemini + Atlas + logs | **PASS (degraded)** for fallback/contract; LLM wording **BLOCKED** (429) |
| Final UI state after completion | Inspect DOM after stop button disappears and input re-enables | Browser | n/a | Stop button gone; input enabled; Send visible with empty draft; assistant fallback message rendered; three follow-up action buttons rendered; history badge shows "1"; no error banner and no retry button (server completed with `done` degraded payload rather than an `error` frame). | — | Live DOM | PASS |
| History view and conversation reload | Click history toggle; inspect list; open saved conversation; time reload | React → Express `/api/ai/conversations` | 200 (history/list, detail); 200 stream earlier | History header "Conversation history / 1 saved conversation / New chat"; one entry with prompt title, timestamp, fallback preview, delete button (`aria-label` starts "Delete conversation:"); opening entry loaded full two-message conversation in 323 ms; both user prompt and assistant fallback rendered; history badge "1"; no stop button. | 323 ms to render saved conversation | Live React + proxy + Atlas | PASS |
| Delete conversation from UI, empty state, close/reopen | Click delete button in history view; wait for empty state; click "Start a conversation"; close and reopen widget | React → Express `DELETE /api/ai/conversations/{id}` | 200 (DELETE) | History changed to "Conversation history / 0 saved conversations / New chat" and "No conversations yet"; zero entries; no inline alert. "Start a conversation" returned to chat view showing the empty-state prompt; close removed panel and restored launcher; reopen showed empty chat state, 6 suggested prompts, no history badge. Exact UI delete round-trip time was not captured (completed inside the 8 s polling window; a post-delete read of the removed badge threw in the probe script after deletion had succeeded). Atlas post-check: 0 conversation docs, 0 checkpoints, 0 checkpoint writes for the browser-created thread. | — (within 8 s window) | Live React + proxy + Atlas | PASS |
| Proxy-only traffic and header hygiene | Scan all 390 captured browser requests; check for `:8000` or non-proxy AI calls; inspect request headers | Browser network list | n/a | Zero requests to port 8000; zero AI calls outside `http://localhost:5000`; the stream request carried the user JWT (Authorization) and no internal secret/`user_id`; response exposed only correlation ID; backend/internal URLs not present in frontend bundle calls. | — | Live browser network | PASS |
| Browser console health | Read console messages for the session | Browser console API | n/a | Errors: only `GeolocationPositionError` from location detection (unrelated to AI). Warnings: "Unrecognized feature: 'web-share'/'local-network-access'", React Router v7 future-flag notices. No uncaught exceptions, no React key/hydration errors, no AI/network errors. | — | Live browser console | PASS |
| Narrow desktop viewport fit | Observe layout at 654×670; attempt `window.resizeTo(390,780)` | Browser | n/a | Panel and empty state laid out correctly at 654×670 (413×553 panel, prompts in 2-column grid at `sm` width). Browser window did not honor `resizeTo` (viewport stayed 654×670), so a true mobile viewport was not achieved. | — | Live DOM + attempted resize | PASS at 654 px; ≤390 px **NOT VERIFIED** |
| Mobile responsive layout (≤390 px) | Real mobile viewport or device emulation | — | — | Not executed. Source inspection only: overlay uses `fixed inset-x-0 bottom-0 top-[68px]` and panel `h-full w-full` below the `sm` breakpoint, switching to 420 px floating panel at `sm`; the prompt grid switches to 2 columns at `sm`. This is code evidence, not browser proof. | — | Source code | **NOT VERIFIED** live |
| Logged-out auth gate in browser | Open widget without a session | — | — | Not exercised live (session stayed logged in for the owned flows). Widget gating is covered by automated frontend tests (`AiChatWidget` / `aiChat.service`); live auth enforcement itself was verified at the API boundary (401 without token). | — | — | **NOT VERIFIED** live |
| Live SSE error banner / retry button in browser | Trigger a terminal `error` frame in the widget | — | — | In the browser turn the backend completed with degraded `done` (no error frame), so the UI error banner/retry path was not triggered live. The equivalent error-frame behavior was verified live at HTTP level (§7, §12) and by automated unit tests for the widget/hook. | — | Automated tests only | **NOT VERIFIED** live |
| Browser conversation cleanup in Atlas | After UI delete, read-only count by conversation/thread ID | Atlas direct read | n/a | conversation docs 0; checkpoint docs 0; checkpoint_write docs 0. Earlier deleted API test thread still 0/0; failed-stream orphan remains 4 checkpoints / 42 writes (TTL). | — | Real Atlas | PASS |

**Browser E2E verdict.** The React widget, Express proxy, SSE transport, conversation history, reload, delete, and progressive status UI work live end to end. The one live turn was a **real degraded turn**: extraction succeeded at Gemini (200), reply generation was quota-limited (429 ×2), and the system returned a truthful fallback with `degraded: true`. Happy-path model-written answers, recommendation cards, menu/availability cards via chat, multi-turn context following, and mid-stream cancellation remain blocked/unverified under current Gemini quota.

---

## 14. Automated Test Suites (Phase 4.10)

All suites were run in the repository's existing environments. No test expectations, source files, or lockfiles were altered. Node AI proxy tests use a stubbed upstream FastAPI HTTP server by design; frontend tests run in jsdom/fetch mocks; Python unit tests may stub external boundaries as shipped. Those are automated-suite results and are labeled accordingly.

| Test | Execution method | Environment | HTTP | Actual result | Latency | Data source | Status |
|---|---|---|---|---|---|---|---|
| Recommendation Python test suite (host) | `.\venv\Scripts\python.exe -m pytest -q` from `Book-My-Table\Bookmytable-recommendation` | Host venv (real project dependencies) | n/a | **340 passed**, 0 failed, exit 0. | 34.72 s | Automated suite (Python) | PASS |
| Recommendation Python test suite (container image, full attempt) | `docker exec bookmytable-recommendation python -m pytest -q` after copying tests to `/app/tests` | Deployed recommendation container (production image, Python 3.13) | n/a | Collection interrupted with **3 errors**: `tests/recommendation/test_e1.py`, `test_ncf.py`, `test_ranking_metrics.py` all `ModuleNotFoundError: No module named 'pandas'` (exit 2). Container stayed healthy. | — | Automated suite in container | **BLOCKED / PARTIAL** (F11) |
| Recommendation Python test suite (container, 3 uncollectable modules ignored) | Same container command with `--ignore` for the 3 pandas-dependent modules | Deployed recommendation container | n/a | **278 passed**, 0 failed, exit 0; container stayed healthy, memory ~445 MiB afterward. | 27.03 s | Automated suite in container | PASS (partial coverage) |
| Node AI proxy tests | `node --test --test-concurrency=1 tests/ai.chatbot.proxy.test.mjs` from `Bookmytable-Backend` | Host Node (stubbed FastAPI upstream) | n/a | **34 passed, 0 failed** (8.8 s); includes auth, validation, conversation ownership/404, SSE mid-stream error forwarding, socket drop → error frame, timeout → error frame, browser-disconnect upstream abort. | 8,815.26 ms | Automated suite (Node) | PASS |
| Node backend full suite | `npm test` from `Bookmytable-Backend` (6 test files: db, rest integration, socket, socket cross-instance, interaction, AI proxy) | Host Node + fake Redis helper + spawned local server | local | **36 tests: 35 pass, 1 fail** (26,006 ms). Failure: `tests/rest.integration.test.mjs:142` "Razorpay webhook preserves raw-body HMAC verification and ignores events without orders" — first missing-signature case passed with expected 400; second case (invalid signature, body `{}`) returned **500** instead of expected **400** at assert line 156. Log: `[Webhook] Webhook secret not configured on server`. Cause: host test environment has no `RAZORPAY_WEBHOOK_SECRET` or `RAZORPAY_KEY_SECRET` (host backend `.env` defines neither; the test itself asserts at line 168 that a webhook secret must be configured). Controller checks secret before signature verification and returns 500 "Webhook secret not configured". Pre-existing environment gap unrelated to AI; **payment logic was not modified**. | 26,006.10 ms | Automated suite (Node) | **FAIL (pre-existing, unrelated — F10)** |
| Frontend Vitest suite | `npm test` (vitest run) from `Bookmytable-Frontend\web` | Host Node + Vitest/jsdom | n/a | **5 test files passed; 49 tests passed, 0 failed**, exit 0. Breakdown: example 1, socket 4, interaction.service 11, aiChat.service 21, AiChatWidget 12. | 11.88 s | Automated suite (frontend) | PASS |

### 14.1 Test totals

| Suite | Executed | Passed | Failed / errors | Note |
|---|---|---|---|---|
| Python host | 340 | 340 | 0 | Full coverage of repo tests. |
| Python container | 278 collected (3 modules blocked at collection) | 278 | 3 collection errors | Missing `pandas` in deployed image; host run covers these. |
| Node AI proxy | 34 | 34 | 0 | Streaming/proxy focus. |
| Node backend | 36 | 35 | 1 | Pre-existing Razorpay webhook env failure. |
| Frontend Vitest | 49 | 49 | 0 | Includes 33 AI chatbot service/widget tests. |

---

## 15. Consolidated Findings and Limitations

No finding below was fixed during Phase 4 (minimal-change rule: diagnose and report only; payment/booking/availability/ML logic is explicitly protected). Severity is an integration-assessment rating, not a formal security audit.

| ID | Severity | Finding | Evidence | Impact | Status |
|---|---|---|---|---|---|
| **F1** | Blocker (external) | Gemini free-tier quota exhausted; reply-stage calls return HTTP 429 `RESOURCE_EXHAUSTED`; extraction is intermittently admitted (200 at 06:05:10 and 06:21:01) but the following reply fails (429 ×2 each time). | §6, §7, §13; container logs. | LLM-written answers, recommendation cards/menus/availability via chat, full multi-turn LLM behavior, grounded reply wording, and live happy-path streaming cannot be verified right now. Degraded fallback works correctly. | Open — external quota; wait for reset or raise quota/billing; do not spam calls. |
| **F2** | Medium (security, dev-only config) | Express 404 conversation responses include a `stack` field in the JSON body (`NODE_ENV=development`). 400/401 bodies did not include `stack`. | §5 rows for unknown conversation IDs. | Stack traces/absolute paths could leak implementation details if this configuration reaches production. | Open — observed, not changed. Hide stack outside explicit dev mode; verify production `NODE_ENV` and error handler. |
| **F3** | Low (observability) | Correlation ID is not echoed on 400 validation errors or 401 auth errors even when the client supplies `X-Correlation-Id`; it is echoed on 200 health and 404 conversation responses (404 without a supplied header gets a generated UUID). | §5. | Harder to join client reports with server logs for the most common error cases. | Open — not changed. Attach correlation middleware before auth/validation. |
| **F4** | Medium (reliability / abuse protection, pre-existing) | Redis is unreachable from the backend environment (`ENOTFOUND`); the Express rate limiter fails open, so AI rate limits are not effectively enforced in this deployment. | Environment/test diagnostics (no 429 from limiter). | Endpoints rely on JWT auth + upstream quota; risk of abuse/load during incidents. | Open — pre-existing; not modified. Decide fail-open vs fail-closed and ensure Redis connectivity in deployment. |
| **F5** | Low–Medium (product semantics) | Internal availability bridge returns HTTP 200 `{tables:[], slots:[]}` for an unknown branch slug, identical in shape to a real branch with no availability. | §11 row "unknown branch slug"; §8 tool results. | An assistant could phrase "no tables available" for a non-existent branch instead of "restaurant not found"; no invented availability was observed though. | Open — existing availability semantics; decide whether bridge should 404 unknown branches. |
| **F6** | Low (data hygiene) | A stream that fails before conversation persistence leaves LangGraph checkpoints with no conversation document (orphan thread: 4 checkpoints, 42 writes, TTL ~30 days, not API-accessible). | §7, §9, §13 cleanup audits. | Small storage residue until TTL; no privacy exposure via API observed. | Open — left intentionally to TTL (no direct Mongo deletion allowed). Consider cleanup on failed stream. |
| **F7** | Medium (functional limitation) | NCF checkpoint vocabulary is synthetic (`U001..U100` / `R001..R050`), so live users are never in vocabulary; `ml_used=false`, `fallback_reason="user_not_in_model_vocabulary"`, scores empty; structured/history-informed fallback used. Cold model load made two calls take 7,722.88 ms. | §8 tool 2; `/api/ai/health` vocabulary note. | Personalized ML ranking is effectively inactive for real users; ranking relies on structured fallback. | Open — ML retrain/remap out of scope; document and plan separately. |
| **F8** | Medium (RAG quality/data) | Vector store has only 103 chunks across 15 restaurants (Mumbai 80, Kota 21, Jaipur 1, New Delhi 1; 7 inactive docs filtered). Observed relevance/filter gaps: "cozy Italian" top hit was a Tandoori Roti item; Jaipur Italian prompt returned 1 Jaipur description source but 0 recommendations; Jaipur branch has no menu/availability data for several tools. | §10 audit; §8 retrieval/menu results; §7/§13 live degraded payloads. | Limited recall and answer richness for cities/menus outside Mumbai; can cause "couldn't find verified restaurants" even with RAG evidence. | Open — no embeddings regenerated; content ingestion/ranking tuning needs separate approval. |
| **F9** | Medium (expectation/design) | SSE `token` frames are application-level chunks of the final message produced **after** the LangGraph run completes (`iter_text_chunks`), not Gemini token streaming. Status frames are genuine graph progress. In the browser turn, the 5 token frames carried slices of the completed fallback message and the answer UI appeared only at the end of the 49.7 s request. | §12 code inspection + §13 captured frames. | UI progress is real, but the answer does not stream token-by-token from the model; cold starts and provider latency concentrate delay before the first answer text. Do not market as provider token streaming. | Open — documentation correction; real streaming would be a design change. |
| **F10** | Low (test environment, pre-existing, unrelated) | `npm test` in backend: 1/36 fails — Razorpay webhook invalid-signature case gets 500 "Webhook secret not configured" because host test env has no Razorpay webhook/key secret. | §14; `rest.integration.test.mjs:142–168`, `payment.controller.js:214–223`. | Local full backend suite is red for a non-AI reason; payment logic itself untouched and not at fault for the 500 ordering given missing secret. | Open — configure test secret (or explicit skip) in test env; do not edit payment code for this phase. |
| **F11** | Low (packaging/CI gap) | Production recommendation image lacks `pandas`, so 3 test modules (`test_e1.py`, `test_ncf.py`, `test_ranking_metrics.py`) cannot be collected in-container; host passes all 340. | §14. | Container test run is incomplete (278/340); risk of ML regression not caught in a container-based pipeline. | Open — add pandas only in a test image/dependency group or separate CI stage; no production image change made. |
| **F12** | Low (verification gap) | Not live-verified: true mobile viewport ≤390 px (window resize was ignored; 654 px tested), logged-out auth gate rendering in browser, live UI error banner/retry on an SSE `error` frame, live mid-stream cancel. | §12, §13. | UI behavior for these paths rests on automated tests and code inspection, not live browser evidence. | Open — add device-emulation Playwright/browser checks; unit coverage already exists. |
| **F13** | Low (cold-start performance) | Cold loads dominate first calls: health 7,689 ms after restart; personalized tool 7,722.88 ms (two calls, model cold); retrieval tool 39,581.24 ms (includes embedding model load/HF check); NCF health `loaded=false` until first use. | §8, §9, §13 logs. | First user turn after idle/restart can be slow even without quota issues (browser turn took 49.7 s largely in classify + discover). | Open — performance note; warm-up strategy or lazy-load metrics to be evaluated. |
| **F14** | Low–Medium (degraded-mode quality observation) | In degraded live turns, prompts were classified as `menu_search` ("Find a good biryani restaurant in Jaipur") and `restaurant_discovery` ("Find a romantic Italian dinner in Jaipur") and returned zero recommendations despite real RAG sources; follow-up suggestions and fallback text were returned. | §7, §13. | Cannot separate extraction/filter strictness from fallback effects until reply generation works; user sees a truthful but unhelpful "couldn't find verified restaurants" response. | Open — re-verify with healthy Gemini before tuning intent/filters; no changes made. |

---

## 16. Production Readiness Assessment and Prioritized Next Actions

### 16.1 Readiness assessment

**Production readiness is NOT claimed.** The architecture, proxy contract, tools, persistence lifecycle, SSE transport, and React widget all demonstrated real, working behavior in this phase, including honest degradation under provider quota failure. However, the primary LLM happy path could not be exercised with real generated replies because of Gemini quota, and several security/quality/test-environment findings remain open. A release decision should wait for the blocked checks to pass with quota restored and the P0/P1 items below addressed.

| Area | Phase 4 result | Key evidence | Residual risk / blocker |
|---|---|---|---|
| Express AI proxy: auth, validation, ownership, timeout alignment | **Verified live (PASS)** | §5, §9; 34/34 proxy tests | Findings F2 (stack leak in dev 404), F3 (correlation echo gaps), F4 (rate limiter fail-open). |
| Gemini connectivity and happy-path generation | Diagnostic PASS; generation **BLOCKED** | §6, §7, §13; logs show 200 extract, 429 reply ×2 | F1 quota. Happy-path answers/cards/menu/availability via LLM unverified. |
| Degraded fallback behavior (chat + stream) | **Verified live (PASS degraded)** | §7, §13 | Fallback wording is deterministic and truthful (`degraded:true`, friendly error frame); not a substitute for happy-path proof. |
| 8 AI tools | **Verified live (8/8 PASS contract)** | §8; real Atlas, ML checkpoint, E5, bridge | F5 unknown-branch semantics; F7 NCF synthetic vocabulary; F8 RAG coverage/relevance. |
| MongoDB persistence, memory, restart, deletion, ownership | **Verified live (PASS)** | §9; owner delete verified across all 3 collections | F6 orphan checkpoints from failed stream (TTL); no direct Mongo test-thread deletion performed. |
| RAG / vector index integrity | **Verified live (PASS)** | §10: 103 docs, 384-d unit norm, READY index, filters | Grounded LLM wording BLOCKED (F1); data coverage/relevance F8. |
| Availability bridge | **Verified live (PASS)** | §11: auth 401s, validation 400s, real Domino's slots/tables | F5 unknown slug returns 200 empty; no bookings/payments created. |
| SSE streaming transport | **Live error path + browser degraded done path PASS; happy path BLOCKED; design limitation F9** | §7, §12, §13; 34/34 proxy tests incl. disconnect abort | True Gemini token streaming not implemented; live stop/cancel unverified (quota). |
| React widget E2E | **PASS for UI/transport/history/delete and degraded turn; happy path BLOCKED** | §13 (one real browser message, 49.7 s, 13 SSE frames) | F12 mobile ≤390 px, logged-out gate, live error banner/retry, live stop/cancel not browser-verified; F1 blocks model answer/cards. |
| Automated tests | Host Python 340 PASS; frontend 49 PASS; Node AI 34 PASS; container 278 + 3 blocked; Node full 35/36 | §14 | F10 pre-existing webhook env failure; F11 missing pandas in container; no test expectations changed. |

### 16.2 Prioritized next actions

| Priority | Action | Area / owner | Acceptance criteria |
|---|---|---|---|
| **P0** | Restore Gemini quota (wait for reset or approved billing/quota increase), then run a **minimal controlled happy-path matrix**: one non-stream chat, one stream, one multi-turn follow-up in the same conversation, one browser turn with stop/cancel. Keep call count small and log provider status per attempt. | AI integration | `degraded:false`; no 429; real reply text; recommendations/cards/menu/availability where applicable; SSE shows model-grounded content and `done`; stop aborts upstream; groundedness of reply vs `sources` reviewed and recorded. |
| **P0** | Harden error/observability boundaries for production: suppress `stack` in 404 bodies outside explicit dev mode; guarantee correlation ID on 400/401/5xx as well as 200/404; decide and document rate-limiter behavior when Redis is unavailable. | Backend / security | Tests assert no `stack` in non-dev responses; correlation ID present on all responses; documented limiter policy with a verification test. |
| **P1** | Fix test environment hygiene without touching business logic: add `pandas` to a test dependency group/test image so container collection matches host (340 tests); supply a dummy `RAZORPAY_WEBHOOK_SECRET`/key in the test environment (or explicit skip with reason) so `npm test` is deterministic. | CI / QA | Container suite collects/runs 340 or documented equivalent; Node backend `npm test` 36/36 with no payment logic changes. |
| **P1** | Handle failed streams cleanly: avoid orphaned LangGraph checkpoints when extraction/persistence fails, or add a TTL-safe cleanup policy; confirm no user-facing conversation is exposed. | Recommendation service | Failed stream leaves no unreachable checkpoint residue beyond a short bounded window; deletion path verified. |
| **P1** | Decide unknown-branch availability semantics: return 404/structured "branch not found" from the bridge, or explicitly tag empty results for unknown slugs so the assistant does not phrase them as real no-availability. | Backend / product | Agreed contract documented and covered by bridge + tool tests. |
| **P1** | After quota restoration, re-check degraded-mode intent/filter behavior (Jaipur Italian → 0 recommendations; `menu_search` vs `restaurant_discovery`) before changing prompts/filters; only then make evidence-based tuning. | AI / data | Repro cases documented; tuning accepted only with grounded happy-path evidence. |
| **P2** | Expand RAG coverage for thin cities/restaurants (Jaipur 1 chunk, New Delhi 1 chunk, many branches with 0 menu/availability data) via approved ingestion/re-index process; evaluate retrieval relevance (e.g., cozy Italian vs Tandoori Roti top hit). Do not change model/dimensions without separate approval. | Data / ML | Coverage report per city/restaurant; relevance spot-checks vs live tools; embeddings untouched unless separately approved. |
| **P2** | Address NCF synthetic vocabulary mismatch (retrain/remap on real user/restaurant IDs, or formally document structured fallback as intended for launch); pre-warm model/embedding loads or add readiness metrics if cold-start latency is not acceptable. | ML / platform | Model evaluated on real IDs with offline metrics; documented rollout decision; cold-start measurements recorded. |
| **P2** | Add browser automation for device-emulated mobile (≤390 px), logged-out auth gate, live SSE error banner/retry, and mid-stream cancel; replace manual one-off evidence with repeatable Playwright checks. | Frontend QA | CI job runs these paths against a controlled stub/real backend and passes. |
| **P3** | Update prior status notes (e.g., `FINAL_REPORT.md` §11/§12 currently says Phase 4 not executed) to reference this report's actual results and blockers. | Documentation | Documentation consistent; no claims of production readiness. |

---

## 17. Evidence Artifacts, Cleanup, and Reproduction Notes

### 17.1 Evidence files (outside repository, under `C:\Users\rahul\AppData\Local\Temp\opencode\`)

No evidence file is committed to the repository, and none contains API keys, MongoDB/Redis credentials, internal secrets, emails, passwords, JWTs, or user IDs. The credential file is the sole sensitive temp artifact and is marked restricted.

| Artifact(s) | Contents | Sensitivity |
|---|---|---|
| `bmt-phase4-test-users.json` | Dedicated User A/B emails, passwords, JWTs, MongoDB user IDs used by scripts and the one-time browser credential bridge. | **RESTRICTED — never copy to repo or logs; delete after review or retain only for controlled reruns.** |
| `bmt-phase4-chat-result.json`, `bmt-phase4-stream-result.json`, `bmt-phase4-ownership-result.json`, `bmt-phase4-tools-result.json`, `bmt-phase4-mongo-persist.json`, `bmt-phase4-restart-delete-result.json`, `bmt-phase4-delete-verify.json`, `bmt-phase4-browser-cleanup.json`, `bmt-phase4-error-retime.json`, `bmt-phase4-avail-retime.json` | Structured live outputs behind the tables in §5–§13 (statuses, timings, tool results, Atlas counts). | Normal (no secrets/user info). |
| `bmt-phase4-live-chat.cjs`, `bmt-phase4-live-chat2.cjs`, `bmt-phase4-live-stream.cjs`, `bmt-phase4-ownership.cjs`, `bmt-phase4-restart-delete.cjs`, `bmt-phase4-error-tests-retime.cjs` | Node scripts issuing live calls through Express for chat, stream, ownership, restart/delete, retimed validation. | Normal (read tokens from restricted file at runtime). |
| `bmt_phase4_tools_test.py`, `bmt_phase4_search_and_vector_audit.py`, `bmt_phase4_mongo_persist_audit.py`, `bmt_phase4_delete_verify.py`, `bmt_phase4_avail_probe.py`, `bmt_phase4_avail_probe_timed.py`, `bmt_phase4_browser_cleanup_verify.py`, `bmt_phase4_digest.py`, `bmt_phase4_extract2.py`, `bmt_phase4_extract3.py` | Host Python scripts for the 8-tool suite, vector audit, Mongo audits, timed bridge probe, post-browser cleanup verification, and evidence summarization. | Normal (no embedded secrets). |
| `bmt_phase4_cred_bridge.py` | Localhost-only one-time credential bridge (`127.0.0.1:59997`) serving the restricted JSON to the browser page; access logging disabled. | Normal script; reads restricted file. |
| `bmt-phase4-pytest-host.log`, `bmt-phase4-pytest-container.log`, `bmt-phase4-pytest-container-rest.log`, `bmt-phase4-node-ai-proxy.log`, `bmt-phase4-node-backend-tests.log`, `bmt-phase4-frontend-tests.log` | Raw test-run logs referenced in §14. | Normal (no secrets). |
| Browser screenshot `C:\Users\rahul\AppData\Local\Temp\opencode-browser-rWWzUT\0\screenshot.jpeg` (92,913 bytes) | Capture of the opened Table Assistant panel in empty state on `http://localhost:8080/`. | Normal UI screenshot (no personal data). |

### 17.2 Cleanup and final state

- **Credential bridge:** stopped immediately after login; `127.0.0.1:59997` confirmed not listening.
- **Dedicated API test conversation:** deleted via real owner-authenticated `DELETE /api/ai/conversations/{id}`; Atlas verified 0 conversation docs, 0 checkpoints, 0 checkpoint writes.
- **Browser-created conversation:** deleted from the widget's history UI; Atlas verified 0/0/0.
- **Failed-stream orphan thread:** conversation docs 0, checkpoints 4, checkpoint writes 42; left to TTL (~30 days) deliberately; no direct Mongo deletion performed; not reachable via conversations API.
- **Containers:** `bookmytable-recommendation` restarted once for the recovery test (same container ID, healthy); backend recreated once before verification (authorized); web and admin frontends untouched. At 2026-12-26T06:25Z all four containers were running and recommendation was healthy. No Docker resources were deleted.
- **Container test copy:** `tests/` was copied to `/app/tests` in the running recommendation container only; host source/test tree unchanged. This copy lives in the container's writable layer and disappears on container recreation.
- **Repository:** no source, config, test, embedding, or ML artifact was modified. The single repository change is this report (plus the ephemeral in-container test copy described above, which is outside the repo).
- **Dedicated test users:** remain in Atlas as dedicated accounts (no user-deletion API was exercised). Their credentials are only in the restricted temp file; remove that file after review if no rerun is planned.

### 17.3 Reproduction notes

1. Replace/rotate test data with new dedicated accounts if rerunning; never reuse production conversations. Create users via the public signup flow and keep credentials outside the repo.
2. Re-run non-generation checks first (§5, §9 ownership with a new conversation requires one generation or a seeded test; §11, §12 unit tests, §14 suites).
3. Before any further live Gemini calls, confirm quota state with the diagnostic (`--layers A1 --retries 0 --timeout 20`); schedule the minimal happy-path matrix from §16 only when quota is available.
4. For browser tests, drive the real login form and avoid printing credentials; the one-time localhost credential bridge pattern used here avoided secret exposure in tool output and was terminated immediately.
5. When asserting cleanup, use read-only Atlas counts for conversation, checkpoint, and checkpoint-write collections by test IDs; never delete test threads directly in MongoDB.

### 17.4 Verification sign-off

Phase 4 verification is **complete within the stated blockers** as of 2026-12-26T06:26Z. Real evidence supports: Express proxy auth/validation/ownership; real Gemini connectivity and quota diagnosis; truthful degraded behavior for chat and SSE; all 8 tools; MongoDB persistence, restart recovery, and owner deletion; vector index integrity; availability bridge authentication/validation/real data; SSE transport including error frames and disconnect abort (automated); React widget open/send/status/history/reload/delete and a real degraded end-to-end turn with verified cleanup; and the automated suites listed in §14. **Not verified:** full Gemini happy-path answers, recommendation/menu/availability cards through chat, full multi-turn LLM memory, grounded reply wording, true provider token streaming, live mid-stream stop/cancel, container full Python suite, and mobile-width browser layout. **No production-readiness claim is made.**

---

*End of report.*

