# Gemini Final Root Cause Investigation & Resolution Report

**Project:** BookMyTable — AI Restaurant Discovery Assistant (`C:\Users\rahul\OneDrive\Desktop\PROJECTS\Book-My-Table`)  
**Target document:** `bookmytable-recommendation/GEMINI_FINAL_ROOT_CAUSE_REPORT.md`  
**Date:** 2026-12-27  
**Final status:** **FIXED AND VERIFIED**

---

## 1. Executive Summary

The persistent Gemini `503 UNAVAILABLE` failure in BookMyTable was **not** caused by invalid API credentials, a Docker environment mismatch, LangChain/LangGraph incompatibility, or structured-output schema defects.

Controlled differential testing proved that:
1. The configured default model **`gemini-3.5-flash`** (`version: 3.5-flash-05-2026`) is **deprecated** by Google and automatically routed to `gemini-3.6-flash`, which repeatedly returned **HTTP `503 UNAVAILABLE`** (*"This model is currently experiencing high demand"*).
2. Google's API itself explicitly recommended migrating to **`gemini-3.5-flash-lite`** (`version: 3.5-flash-lite-07-2026`) when probing `gemini-2.5-flash`.
3. A secondary code defect existed in `GeminiClient.ping()`, which hardcoded `thinking_budget=0` for all `gemini-3*` models. `gemini-3.5-flash-lite` rejects `thinkingBudget: 0` with **HTTP `400 INVALID_ARGUMENT`**.

After updating `DEFAULT_GEMINI_MODEL` to `"gemini-3.5-flash-lite"`, guarding `thinking_budget=0` in `ping()` so `flash-lite` models are excluded, passing all **135 Python regression tests**, and rebuilding **only** `bookmytable-recommendation`, the full live stack (**Express → FastAPI → LangGraph → RAG → Gemini**) succeeded end-to-end with **`degraded: false`**, zero retries, real grounded responses, working SSE streaming, multi-turn conversation memory, verified user ownership isolation, and clean deletion.

---

## 2. Actual Root Cause

1. **Primary Root Cause — Deprecated / Overloaded Model (`gemini-3.5-flash`):**  
   `DEFAULT_GEMINI_MODEL` in `app/core/config.py` was hardcoded to `"gemini-3.5-flash"`. Official Gemini deprecation documentation confirms `gemini-3.5-flash` is deprecated and auto-routed to `gemini-3.6-flash`. That route experienced sustained HTTP `503 UNAVAILABLE` capacity failures. Meanwhile, `gemini-3.8-flash` timed out (>25 s) on direct REST, and `gemini-2.5-flash` returned HTTP `404 NOT_FOUND` with Google's directive to use `models/gemini-3.5-flash-lite`.
2. **Secondary Defect — `thinking_budget=0` in `GeminiClient.ping()`:**  
   `ping()` unconditionally set `kwargs["thinking_budget"] = 0` for any model starting with `gemini-3`. On `gemini-3.5-flash-lite`, passing `thinkingConfig: {"thinkingBudget": 0}` produces **HTTP `400 INVALID_ARGUMENT`**. (The main `extract`/`generate_reply` path already left `thinking_budget=None` by default, so main chat requests were unaffected.)

---

## 3. Evidence Supporting the Root Cause

### 3.1 Differential Test Matrix (Sequential, Same Container Credential)

| Test Path | Model | Payload / Config | HTTP / Outcome | Duration | Key Finding |
|---|---|---|---|---:|---|
| `GET /v1beta/models` | — | Metadata only | **200 OK** (75 models) | — | API key is valid and active |
| `GET /v1beta/models/gemini-3.5-flash` | `gemini-3.5-flash` | Metadata only | **200 OK** (`version: 3.5-flash-05-2026`, `thinking: true`) | — | Still listed, deprecated per Google docs |
| Direct REST (`generateContent`) | `gemini-3.5-flash` | Minimal text, no thinkingConfig | **503 `UNAVAILABLE`** | 1,716.1 ms | High-demand capacity failure |
| Direct REST (`generateContent`) | `gemini-3.8-flash` | Minimal text, no thinkingConfig | **`httpx.ReadTimeout`** | >25,000 ms | Timeout on alternate 3.x model |
| Direct REST (`generateContent`) | `gemini-2.5-flash` | Minimal text, no thinkingConfig | **404 `NOT_FOUND`** | 915.5 ms | Google error explicitly says: *"Please update your code to use `models/gemini-3.5-flash-lite`"* |
| Direct REST (`generateContent`) | `gemini-3.5-flash-lite` | `thinkingConfig: {thinkingBudget: 0}` | **400 `INVALID_ARGUMENT`** | 1,033.9 ms | Proves `thinkingBudget: 0` breaks `gemini-3.5-flash-lite` |
| Direct REST (`generateContent`) | `gemini-3.5-flash-lite` | Minimal text, no `thinkingConfig` | **200 OK** (`GEMINI_OK`, usage 9/4/13) | 2,891.1 ms | Model available and fast |
| `google-genai` SDK | `gemini-3.5-flash-lite` | `max_output_tokens=64`, retries=1 | **200 OK** (`GEMINI_OK`, usage 9/4/13) | 3,527.8 ms | SDK compatible |
| LangChain `ChatGoogleGenerativeAI` | `gemini-3.5-flash-lite` | `with_structured_output(LLMExtraction, include_raw=True)`, `max_retries=0` | **200 OK**, `parsing_error=None` | 5,478.0 ms | Valid `LLMExtraction` schema output (`input=1005, output=181, total=1186`) |

---

## 4. Why Previous Attempts Failed

Previous investigations tested **only** `gemini-3.5-flash` across REST, SDK, LangChain, and FastAPI. Because all four paths targeted the same deprecated/overloaded model endpoint, they all received the same provider-side `503 UNAVAILABLE` and appeared to indicate an unavoidable Google-wide outage. Probing Google's recommended replacement model (`gemini-3.5-flash-lite`) immediately isolated the failure to the `gemini-3.5-flash` model route.

---

## 5. API Key & Google Project Verification Results

Inspected safely inside both host `.env` and the running `bookmytable-recommendation` container (no secret values printed or recorded):

| Check | Host `.env` | Running Container | Result |
|---|---|---|---|
| Key variable / source | `GEMINI_API_KEY` | `GEMINI_API_KEY` | Match |
| Length / formatting | 53 chars | 53 chars, no whitespace, no quotes, no control chars | Clean |
| Prefix | `AQ` (non-`AIza` format) | `AQ` | Valid — `GET /v1beta/models` returned 200 OK |
| SHA-256 fingerprint (first 12 hex) | `2ea2b3b3e6c4` | `2ea2b3b3e6c4` | Identical credential |
| Conflicting overrides (`GOOGLE_API_KEY`, `VERTEX_*`, `AI_GEMINI_*`) | None (`GEMINI_MODEL=None`) | None | Clean |
| Project vars present | `GEMINI_API_PROJECT_NAME`, `GEMINI_PROJECT_NUMBER` | Present (`len=20`, `len=11`) | Configured |

**Conclusion:** Credentials and Google project access are valid and correctly passed into Docker.

---

## 6. Model Compatibility Findings

- **`gemini-3.5-flash`** (`3.5-flash-05-2026`): Deprecated per Google documentation; auto-routed to `gemini-3.6-flash`; returned HTTP 503 `UNAVAILABLE`.
- **`gemini-2.5-flash`**: Returns HTTP 404 `NOT_FOUND` for this project; Google explicitly directs migration to `models/gemini-3.5-flash-lite`.
- **`gemini-3.8-flash`**: Listed with `generateContent`, timed out (>25 s) during probe.
- **`gemini-3.5-flash-lite`** (`3.5-flash-lite-07-2026`): Listed in `GET /v1beta/models` with `generateContent`, `countTokens`, `createCachedContent`, `batchGenerateContent`. Verified live for plain text, SDK calls, LangChain structured JSON output (`LLMExtraction`), and full app reply generation (`LLMReply`).
- **Parameter caveat:** Do **not** pass `thinking_budget=0` to `gemini-3.5-flash-lite` (causes HTTP 400 `INVALID_ARGUMENT`).

---

## 7. SDK & LangChain Findings

Installed versions inside `bookmytable-recommendation`:
- `google-genai`: `3.12.0`
- `langchain-google-genai`: `4.6.1`
- `langchain-core`: `1.9.6`
- `langgraph`: `1.3.6`
- `httpx`: `0.29.0`
- `pydantic`: `2.14.4`

**Conclusion:** No SDK or LangChain version upgrade or incompatibility fix was required. The existing stack works cleanly with `gemini-3.5-flash-lite` and `max_retries=0` (single centralized retry layer preserved).

---

## 8. Files Modified

Only 3 files inside `bookmytable-recommendation/` were changed (plus this report). No changes were made to `Bookmytable-Backend/`, `Bookmytable-Frontend/`, authentication, booking, payments, Razorpay, Socket.IO, ML models, embeddings, or MongoDB schemas.

1. `bookmytable-recommendation/app/core/config.py`
2. `bookmytable-recommendation/app/conversational_ai/llm/gemini_client.py`
3. `bookmytable-recommendation/tests/conversational_ai/test_ai_core.py`
4. `bookmytable-recommendation/GEMINI_FINAL_ROOT_CAUSE_REPORT.md` (this report)

---

## 9. Exact Fixes Implemented

1. **`bookmytable-recommendation/app/core/config.py` (line 167):**  
   Updated `DEFAULT_GEMINI_MODEL` from `"gemini-3.5-flash"` to `"gemini-3.5-flash-lite"`.
2. **`bookmytable-recommendation/app/conversational_ai/llm/gemini_client.py` (`GeminiClient.ping()`):**  
   Honors explicit `self.settings.gemini_thinking_budget` when set, and avoids forcing `thinking_budget=0` on `flash-lite` models (which reject it with HTTP 400 `INVALID_ARGUMENT`).
3. **`bookmytable-recommendation/tests/conversational_ai/test_ai_core.py`:**  
   Added regression assertion verifying `GeminiClient(gemini_model="gemini-3.5-flash-lite").ping()` does not pass `thinking_budget`.

---

## 10. Test Results

- **Python provider-independent AI regression suite** (`tests/conversational_ai`, `tests/api/test_ai_api.py`, `tests/api/test_ai_streaming.py`):  
  **`135 passed in 26.74s`** (0 failed).
- **Previous baseline (unchanged code):**  
  Focused Node suites: 39 passed; Full backend suite: 74/75 passed (1 pre-existing unrelated Razorpay webhook env failure).

---

## 11. Docker Verification

- Rebuilt and recreated **only** `bookmytable-recommendation` via `docker compose up -d --build recommendation`.
- `web-frontend`, `admin-frontend`, and `bookmytable-backend` were left untouched and running.
- Container health check status: **`bookmytable-recommendation` — `healthy`** (~13 s after start).
- Live `GET /api/ai/health` through Express (`X-Correlation-Id: final-verify-health-001`):  
  **HTTP 200** — `mongo: true`, `gemini.configured: true`, `gemini.model: "gemini-3.5-flash-lite"`, `rag_enabled: true`, `availability_bridge_configured: true`.
- Recommendation container logs confirm every outbound Gemini request returned **`HTTP/1.1 200 OK`** with **zero** `gemini_call_failed` warnings or retry loops.

---

## 12. Actual Chatbot Response Verification (Live Through Express)

All live tests used the existing dedicated Phase 4 test accounts against `http://localhost:5000` (no fake users created; all created test conversations were deleted via owner-authenticated `DELETE /api/ai/conversations/{id}` returning HTTP 200).

| Test | Endpoint | HTTP | Duration | Key Verified Result |
|---|---|---:|---:|---|
| Health | `GET /api/ai/health` | **200** | 10,706 ms (cold) | `model: "gemini-3.5-flash-lite"`, `mongo: true`, `rag_enabled: true` |
| Non-stream chat (Turn 1, cold E5 load) | `POST /api/ai/chat` | **200** | 37,115 ms | `degraded: false`, `intent: cuisine_search`, 2 recs (`The Table`, `Urban Platter`), 6 RAG sources, `hasStack: false`, correlation echoed |
| Non-stream chat (Turn 1, warm) | `POST /api/ai/chat` | **200** | 5,015 ms | `degraded: false`, `errors: []`, `rag_used: true`, `tokens: 2892/416/3308`, reply: *"Here are two Italian-serving spots in Mumbai for your cozy dinner, featuring relaxed atmospheres and available seating."* |
| Multi-turn follow-up (Turn 2) | `POST /api/ai/chat` | **200** | 6,133 ms | Same `conversation_id`, `intent: recommendation_explanation`, `degraded: false`, `rag_used: true` (3 chunks, `evidence_gaps: []`), `tokens: 3787/352/4139`, reply: *"For The Table, we currently have one verified match offering a relaxed atmosphere, Italian cuisine, and vegetarian options like Veg Spring Rolls, Dal Makhani, and Veg Kadai."* |
| History persistence | `GET /api/ai/conversations/{id}` (User A) | **200** | — | `messages=4`, `roles=["user","assistant","user","assistant"]` |
| Ownership isolation | `GET /api/ai/conversations/{id}` (User B) | **404** | — | Cross-user read blocked |
| Streaming chat | `POST /api/ai/chat/stream` | **200** | 4,855 ms (headers 59 ms) | `eventCounts: {status: 7, token: 6, done: 1}`, `degraded: false`, `tokens: 1803/276/2079`, full LangGraph progression `accepted -> receive_message -> load_context -> classify_intent -> discover -> generate_response -> finalize` |
| Cleanup | `DELETE /api/ai/conversations/{id}` | **200** | — | All test conversations removed via owner API |

**Streaming accuracy note:** As documented in Phase 4, SSE `status` events reflect genuine LangGraph node execution progress, while SSE `token` events are **application-level chunking** of the completed assistant message (not provider-level token streaming).

---

## 13. Remaining Blockers

- **None for the Gemini integration or chatbot happy path.**
- Pre-existing unrelated / architectural notes (not modified in this task):
  - Full backend `npm test` has 1 pre-existing Razorpay webhook test failure due to missing test webhook secret.
  - Redis is unreachable in local dev; the Express rate limiter now uses the bounded in-process fallback (fixed in previous phase).
  - The NCF ML checkpoint uses a synthetic vocabulary (`U001..U100` / `R001..R050`), so live users cleanly use the structured fallback (`ml_used: false`).
  - SSE `token` frames are application-level text chunks rather than true provider token streaming.

---

## 14. Final Production Readiness Verdict

# **FIXED AND VERIFIED**

Both infrastructure checks and real end-to-end LLM generation through **Express → FastAPI → LangGraph → RAG → Gemini (`gemini-3.5-flash-lite`)** are live-verified with `degraded: false`, zero errors, accurate correlation IDs, no stack leakage, working multi-turn persistence, ownership isolation, and clean container logs.
