# Phase 2 — Real Gemini Connectivity Diagnostic Report

Date: 2026-12-26 (UTC) · Script: `scripts/test_gemini_connectivity.py` · Status: **PASSED** (actual
`GEMINI_OK` responses printed by independent direct layers and by all LangChain layers in the same run).

No API key value is reproduced anywhere in this report or in the diagnostic output.

## 1. Configuration inspected (metadata only)

- `.env` path: `bookmytable-recommendation/.env` (427 bytes, LF, no UTF-8 BOM, no quotes/whitespace issues).
- Keys present: `MONGO_URI`, `GEMINI_API_KEY`, `GEMINI_API_PROJECT_NAME`, `GEMINI_PROJECT_NUMBER`,
  `AI_INTERNAL_SECRET`. `GEMINI_MODEL` is **not** set in `.env`; the project default
  `gemini-3.5-flash` is used (`AISettings.gemini_model`).
- `GEMINI_API_KEY` metadata: present, length 53, no outer/internal whitespace, not quoted,
  no control chars, does **not** start with `AIza` (first-2-character class reported only as
  `starts_with_AQ=True`). It still authenticates successfully against `generateContent`.
- Process environment: no `GEMINI_API_KEY` / `GOOGLE_API_KEY` overrides. `NO_PROXY` set;
  no HTTP(S) proxy configured.
- Effective project settings: `gemini_model='gemini-3.5-flash'`, `gemini_key_source='GEMINI_API_KEY'`,
  `timeout_seconds=30.0`, `max_retries=1`, `max_output_tokens=1400`, `thinking_budget=None`.
- Installed versions: `google-genai 3.12.0`, `langchain-google-genai 4.6.1`, `langchain-core 1.9.6`,
  `langgraph 1.3.6`, `httpx 0.29.0`. No dependencies were upgraded or changed.

## 2. Network pre-check (not treated as API success)

Command: `.\venv\Scripts\python.exe scripts\test_gemini_connectivity.py --timeout 45 --retries 2`

- DNS `generativelanguage.googleapis.com`: OK (113.3 ms, public Google IPs returned)
- TCP `:443`: OK in 53.8 ms
- TLS handshake: OK in 64.9 ms, `TLSv1.3`

## 3. Layered live results (final full run, 2026-12-26T04:21:51Z)

Prompt: `Reply with exactly: GEMINI_OK` · model: `gemini-3.5-flash`

| Layer | Path | Result | HTTP | Response | Duration |
|---|---|---|---|---|---|
| A1 | Direct REST `POST /v1beta/models/gemini-3.5-flash:generateContent` via `httpx` | **SUCCESS** | 200 | `GEMINI_OK` | 39,483.8 ms |
| A2 | Direct `google-genai` SDK (`genai.Client(api_key=...).models.generate_content`) | **SUCCESS** | 200 | `GEMINI_OK` | 8,774.4 ms |
| B | `langchain_google_genai.ChatGoogleGenerativeAI.invoke` | **SUCCESS** | 200 | `GEMINI_OK` | 15,502.4 ms |
| C | Existing project LLM factory (`GeminiClient._default_model_factory`) | **SUCCESS** (attempt 2) | 200 | `GEMINI_OK` | 14,005.7 ms (attempt 1: 504 `DEADLINE_EXCEEDED` at 29,905.4 ms) |
| C2 | Existing `GeminiClient.ping()` | transient failure | 503 | `service_unavailable` (`GoogleAPIError`) | 2,712.6 ms |
| D | Minimal LangGraph `StateGraph` node calling the same model | **SUCCESS** | 200 | `GEMINI_OK` | 37,385.6 ms |

Final line: `RESULT: SUCCESS -- actual Gemini response via A1-rest: 'GEMINI_OK' in 39483.8 ms
(model=gemini-3.5-flash)`.

Token usage observed: A1/A2 9 prompt + 4 completion = 13 total; B 9 + 4 = 13; C attempt 2
9 + 103 completion = 112 total (including 99 reasoning tokens) because production settings leave
thinking at the provider default (`AI_GEMINI_THINKING_BUDGET` unset).

### Earlier runs that exposed the transient/thinking behaviour

- First diagnostic run (max output 64 tokens, no thinking budget override): A1 returned HTTP 200
  with text `'GEMINI'` (2 visible tokens; 58 thinking tokens consumed the 64-token cap), A2 hit
  HTTP 504 `DEADLINE_EXCEEDED` at 20 s, B/C hit HTTP 503 `UNAVAILABLE` ("This model is currently
  experiencing high demand..."), D hit 504 at 30 s.
  → Diagnostic was corrected to give visible output room (`maxOutputTokens=512`) and set
  `thinkingBudget=0` for Gemini 3 models in layers A1/A2/B/D, mirroring the existing project
  `ping()` logic. Model/provider were **not** changed.
- Retry run of B/C/D (timeout 45 s): B `GEMINI_OK` 17,014 ms; C `GEMINI_OK` 10,730 ms;
  C2 ping ok 9,613 ms; D `GEMINI_OK` 11,189 ms.
- This confirms the earlier `network_timeout`/`GoogleAPIError` failures were provider-side
  transient 503/504 responses and slow Gemini 3 thinking latency, not DNS/TCP/TLS, key format,
  SDK incompatibility or LangGraph issues.

## 4. Failure-classification verification (no production changes)

- Invalid model id: `--layers A1 --model gemini-does-not-exist-xyz` → HTTP **404** `NOT_FOUND`,
  category `invalid_model`, message `models/gemini-does-not-exist-xyz is not found for API version
  v1beta...`; model list returned (75 models; includes `gemini-3.5-flash`).
- Bogus key via process env override `GEMINI_API_KEY=invalid-test-key-for-classifier` →
  A1 HTTP **400** `INVALID_ARGUMENT`, A2 `ClientError`, category `invalid_api_key`,
  message `API key not valid. Please pass a valid API key.`
- Retry/error paths also observed live: `http_5xx_server_error` 503/504, `read_timeout`/504 at
  configured timeout, `http_429_rate_limited` 429 `RESOURCE_EXHAUSTED`.

## 5. Free-tier quota exhaustion observed after the successful run

The next live A2 call (same day, after the successful A1–D run) returned HTTP **429**
`RESOURCE_EXHAUSTED`:

> "You exceeded your current quota... Quota exceeded for metric:
> `generativelanguage.googleapis.com/generate_content_free_tier_requests`, limit: **20**,
> model: `gemini-3.6-flash`, description: Generate content requests per day limit exceeded on
> Free Tier."

The API reports the requested `gemini-3.5-flash` as served by `gemini-3.6-flash`; the free-tier
bucket allows 20 requests/day and was consumed by diagnostic calls (failed 503/504 attempts also
count against quota). Therefore:

- Phase 2 requirement — an actual `GEMINI_OK` printed by the independent diagnostic — **is met**
  (evidence above).
- Further live Gemini calls (Phase 4 live full-stack smoke tests) are **quota-blocked until the
  daily free-tier quota resets or the key's billing/quota is raised**. They must be reported as
  NOT VERIFIED, not mocked as success.

## 6. Notes for Phase 3 (carry-over findings)

- Provider latency for `gemini-3.5-flash` is highly variable (≈9–39 s in these runs) and transient
  503 `UNAVAILABLE` / 504 `DEADLINE_EXCEEDED` occur under load. Production settings
  (`timeout=30 s`, `max_retries=1`) are marginal: one production-factory attempt timed out at 29.9 s
  and succeeded on retry. Phase 3 should review timeout/retry budgets (bounded, transparent errors)
  and verify the Node proxy/SSE timeouts accommodate realistic latency.
- `GeminiClient.ping()` uses `min(settings.gemini_timeout_seconds, 20.0)` and no retry, so it can
  report `service_unavailable` / timeout even when the model is reachable but slow/overloaded.
