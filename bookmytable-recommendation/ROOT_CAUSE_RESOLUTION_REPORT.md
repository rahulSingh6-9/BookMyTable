# Root Cause Resolution Report

Date: 2026-12-27
Final status: **PARTIALLY FIXED**

## 1. Actual root cause(s)

- **Primary root cause of the Gemini failures:** provider-side Gemini capacity unavailability. Google returned `503 UNAVAILABLE` with "This model is currently experiencing high demand. Spikes in demand are usually temporary. Please try again later.", plus one direct request read timeout. The failure is external to the application and occurs across independent request paths.
- **Not the root cause:** credential/project mismatch, SDK or LangChain adapter defect, structured-output incompatibility, or model/endpoint error. No evidence supported changing the model, key, LangChain/LangGraph, structured output, or retry architecture.
- **Application-side defects confirmed during the investigation (fixed in this phase, not the cause of the Gemini 503):**
  - Dev-mode HTTP error responses exposed a `stack` field.
  - Correlation IDs were not consistently echoed on AI API error responses.
  - The Express rate limiter failed open when Redis was unreachable/unconfigured.
  - Failed brand-new streams left LangGraph checkpoints/writes persisted until TTL.

## 2. Evidence

- Provider differential run executed sequentially at `2026-12-27T05:12:37Z–05:13:24Z` using the same container credential context and model `gemini-3.5-flash` (raw evidence: `C:\Users\rahul\AppData\Local\Temp\opencode\phase4_3\diff_results.json`, log `diff_run.log`).
- Effective configuration verified without exposing secrets: key source `GEMINI_API_KEY`, timeout 30 s, retries 1, max output 1400, thinking budget unset; Vertex/Google routing variables and `AI_GEMINI_*` overrides unset.
- Host `.env` and container `GEMINI_API_KEY` were confirmed to be the same value using SHA-256 fingerprint comparison only (no key material recorded).
- The app's failure is classified and sanitized as `GeminiUnavailableError` (`code=ai_unavailable`, HTTP 503, `reason=service_unavailable`); internal diagnostic: `stage=extract reason=service_unavailable type=GoogleAPIError`. The user-facing message is generic and safe.
- Phase 4 baseline findings were reproduced by targeted tests: stack field present in development 503 response before the fix; Redis-disabled rate limiter previously failed open; a failed mid-workflow stream left checkpoint storage/writes behind.

## 3. Direct REST vs application differences

| Path | Request shape | Outcome | Duration |
|---|---|---|---|
| 1. Direct REST | `v1beta/models/gemini-3.5-flash:generateContent`, simple text, `httpx` no retries | `httpx.ReadTimeout` (no HTTP response) | 30,961.9 ms |
| 2. google-genai SDK | `v1/models/gemini-3.5-flash:generateContent`, simple text, retry attempts 1 | HTTP `503 UNAVAILABLE`, high-demand message | 3,065.8 ms |
| 3. LangChain simple | `ChatGoogleGenerativeAI(max_retries=0)` + central retries 0, `v1beta`, simple text | HTTP `503 UNAVAILABLE`, high-demand message (`GoogleAPIError` -> `ServerError`) | 4,599.1 ms |
| 4. Actual application path | `GeminiClient.aextract` structured extraction (`response_mime_type=application/json`, `LLMExtraction` response schema, max output 1400, retries 0 for the diagnostic) | `GeminiUnavailableError`, HTTP status 503, `reason=service_unavailable`, `stage=extract ... type=GoogleAPIError` | 1,512.4 ms |

Differences explained by the evidence:

- The application path uses `v1beta`, structured JSON schema output, a larger output budget, and the app's timeout/retry wrapper. None of those differences caused the failure: plain unstructured text over `v1beta` (LangChain) and `v1` (SDK) failed with the same provider `503 UNAVAILABLE`, and the direct REST call timed out at the 30 s client timeout.
- One request timing out while the others returned fast 503s is consistent with transient provider capacity/latency pressure, not a deterministic auth/schema/adapter rejection.
- The application correctly maps the provider failure to a sanitized HTTP 503 `ai_unavailable` response.

## 4. Exact files changed

Recommendation service (`bookmytable-recommendation/`):

- `app/conversational_ai/llm/gemini_client.py` — bounded jittered retry delay helper; sync/async retry sleeps use it; helper exported.
- `app/conversational_ai/memory/conversation_store.py` — added metadata-guarded `discard_unpersisted_thread(conversation_id)`.
- `app/conversational_ai/runtime.py` — cleanup of brand-new failed/unpersisted threads in `chat`, `achat`, `_stream_turn`, `_astream_turn`; existing conversations are never cleaned up.
- `tests/conversational_ai/test_gemini_retry_policy.py` — new focused retry/jitter and single-retry-layer tests.
- `tests/conversational_ai/test_ai_async.py` — failed new-thread cleanup and follow-up preservation tests.
- `tests/api/test_ai_streaming.py` — assert failed mid-workflow stream leaves empty checkpoint storage/writes.
- `ROOT_CAUSE_RESOLUTION_REPORT.md` — this report (new).

Backend (`Bookmytable-Backend/`):

- `src/utils/correlation.js` — new shared correlation ID creation/sanitization and AI API path detection.
- `src/middleware/correlation.middleware.js` — new per-request correlation middleware and AI-only error-body injection.
- `src/middleware/error.middleware.js` — removed response `stack` fields; added AI correlation fallback/body field and response header.
- `src/middleware/rateLimit.middleware.js` — Redis-ready check, Redis TTL-aware limiting, bounded in-process fixed-window fallback, `Retry-After` header, and testable `createRateLimiter` factory.
- `src/app.js` — mounted correlation middleware after URL normalization; added `X-Correlation-Id` to CORS allowed headers.
- `src/modules/ai/chat.service.js` — reuses shared correlation helpers.
- `src/modules/ai/controllers/chat.controller.js` — prefers `req.correlationId`; includes `correlationId` in Express-generated SSE error frames.
- `tests/ai.chatbot.proxy.test.mjs` — mounts correlation middleware; tests supplied/generated correlation IDs on 400/401/404/503 responses, no stack traces, and SSE error-frame correlation IDs.
- `tests/rateLimit.middleware.test.mjs` — new local-fallback, Redis, Redis-error, `Retry-After`, and bucket-eviction tests.
- `tests/interaction.tracking.test.mjs` — corrected stale comment about Redis fail-open behavior.
- `package.json` — test script now also runs `tests/ai.chatbot.proxy.test.mjs` and `tests/rateLimit.middleware.test.mjs` (preserving the pre-existing `interaction.tracking.test.mjs` entry).

No changes were made to provider configuration, API keys, model selection, LangChain/LangGraph, structured output, booking/Razorpay/auth/Socket.IO business logic, ML models, vectors, the frontend, or the database contents.

## 5. Fixes implemented

1. **Central Gemini retry backoff hardening**
   - Added `_retry_delay_seconds(attempt)` using bounded exponential backoff with equal jitter: ceiling `min(1.5, 0.4 * 2^attempt)` seconds, delay uniformly within `[ceiling/2, ceiling]`.
   - Sync and async retry paths sleep through this helper.
   - `ChatGoogleGenerativeAI` remains configured with `max_retries=0`, so retries are handled in one central layer and cannot multiply.
   - This reduces synchronized retry bursts during provider capacity events; it does not bypass the provider `503`.

2. **Express error boundary and correlation IDs**
   - Removed `stack` from all JSON error bodies. Stack traces are logged server-side only in development.
   - One correlation ID is resolved per request (validated against `^[A-Za-z0-9_-]{8,64}$` or generated), returned in the `X-Correlation-Id` header for all responses, and included in JSON error bodies and Express-generated SSE error frames only for `/api/ai` paths.
   - Non-AI error bodies keep their existing exact shape (no `correlationId`), preserving existing REST contracts.
   - Added `X-Correlation-Id` to CORS allowed headers.

3. **Rate limiter no longer fails open**
   - Uses Redis fixed-window counters only when `isRedisReady()` is true; on Redis command failure it falls back to the same in-process limiting path.
   - The in-process fallback enforces the configured limit with a bounded bucket map (default cap 5000; prunes expired entries and evicts the oldest bucket at the cap).
   - 429 responses include both a `Retry-After` header and a `retryAfter` JSON field equal to the remaining window seconds (from Redis TTL when available).

4. **Failed-stream checkpoint hygiene**
   - `ConversationStore.discard_unpersisted_thread` deletes a LangGraph thread only when no conversation metadata document exists for that ID, so persisted conversations cannot be removed by cleanup racing with persistence.
   - Runtime invokes cleanup only for brand-new threads (`conversation_id is None`) after failed graph execution, empty responses, or `_complete_turn` failures. Existing follow-up conversations preserve all history and checkpoints.
   - Async streaming cancels/awaits the producer before cleanup; sync streaming skips cleanup while the worker is still live after a client disconnect.

## 6. Tests and outcomes

All tests below are provider-independent/fake-backed; no Gemini calls were made after the differential run.

- **Focused Python suite** (retry policy, async runtime/cleanup, API streaming):
  - `bookmytable-recommendation\venv\Scripts\python.exe -m pytest -q tests\conversational_ai\test_gemini_retry_policy.py tests\conversational_ai\test_ai_async.py tests\api\test_ai_streaming.py`
  - Result: **31 passed** (6.48 s).
- **Broader provider-independent Python regression suite** (`tests/conversational_ai`, `tests/api/test_ai_api.py`, `tests/api/test_ai_streaming.py`):
  - Result: **135 passed** (12.06 s).
- **Focused Node suites** (rate limiter and AI proxy/correlation):
  - `node --test --test-concurrency=1 tests/rateLimit.middleware.test.mjs tests/ai.chatbot.proxy.test.mjs`
  - Result: **39 passed, 0 failed** (all 35 proxy tests and 4 rate-limiter tests; ~5.3 s).
- **Full backend `npm test`** (db, REST integration, Socket.IO, cross-instance socket, interaction tracking, AI proxy, rate limiter):
  - Result: **75 tests, 74 passed, 1 failed**.
  - The single failure is pre-existing and unrelated: `tests/rest.integration.test.mjs:156` Razorpay webhook test expected `400` but received `500` because Razorpay webhook secret configuration is absent in the test environment (`Webhook secret not configured`). Phase 4 already recorded this failure; payment code was not changed.
- Non-AI exact-body contracts in `tests/rest.integration.test.mjs` passed (404 route body, 400 webhook missing-signature bodies), confirming correlation injection is scoped to `/api/ai`.
- 503 responses no longer contain `stack` in any environment; AI 400/401/404/503 bodies and SSE error frames carry matching `X-Correlation-Id` values.

## 7. External blockers

- **Gemini provider capacity remains unavailable:** calls continue to receive `503 UNAVAILABLE` high-demand responses (and one direct read timeout). No further provider calls were attempted after the differential because the provider is externally unavailable.
- Consequently, provider-dependent verification is **BLOCKED**: a successful real `POST /api/ai/chat` through Express to FastAPI, real LLM extraction/reply schema validation, conversation creation/continuation, and live SSE streaming/multi-turn behavior have **not** been verified end-to-end.
- The Razorpay webhook integration test requires Razorpay webhook secret configuration in the test environment; this is a pre-existing environment blocker unrelated to the changes above.

## 8. Final status

**PARTIALLY FIXED**

- Root cause identified: provider-side Gemini `503 UNAVAILABLE` capacity failure (with a transient read timeout).
- Evidence-supported application fixes for retry backoff/jitter, error sanitization/correlation IDs, bounded rate limiting without Redis, and failed-thread checkpoint cleanup are implemented and verified with 135 Python and 74/75 Node tests.
- The chatbot's real provider-dependent happy path remains externally blocked by Gemini availability and must not be considered fixed until one live application-path chat succeeds.
