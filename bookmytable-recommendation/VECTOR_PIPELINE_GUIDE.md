# BookMyTable Vector Indexing & Retrieval Pipeline

This document describes the vector pipeline in `bookmytable-recommendation` that reads
public restaurant/menu/review content from the app database, stores embeddings in
MongoDB Atlas (`BMT_Vector.knowledge_chunks`), keeps them in sync with MongoDB Change
Streams, and exposes semantic search through a CLI and a FastAPI service.

All commands below are run from the `bookmytable-recommendation` project directory
unless stated otherwise.

---

## 1. Architecture

```
                 App DB: bookmytable (READ-ONLY for the vector pipeline)
   +----------------------+  +------------------+  +-------------+  +---------+
   | restaurantbranches   |  | menucategories   |  | menuitems   |  | reviews |
   +----------+-----------+  +--------+---------+  +------+------+  +----+----+
              |                       |                   |              |
              +-----------+-----------+---------+---------+--------------+
                                      |
                           SourceRepository (latest docs)
                                      |
                     chunk builders + content hashes (chunks.py)
                                      |
                      intfloat/multilingual-e5-small (384d)
                      passage: -> embed -> L2-normalize -> float32
                                      |
                              VectorStore (diff + upsert/delete)
                                      |
                 +--------------------+---------------------+
                 |                                          |
      BMT_Vector.knowledge_chunks            BMT_Vector.indexer_checkpoints
      (vector docs + Atlas index)            (resume token, run summaries,
                 |                             worker heartbeat)
                 |  $vectorSearch
                 v
      FastAPI (app.main:app)  /  CLI (python -m vector.cli search)
      query: -> embed -> Atlas $vectorSearch with filters -> results

MongoDB Change Stream (watches ONLY the 4 source collections)
                 |
      python -m vector.cli worker  (separate long-running process)
                 |
      re-fetch latest source -> apply_change() -> persist resume token
```

### Pinned names (constants, not env-overridable)

| Item | Value |
|---|---|
| App DB | `bookmytable` (can be overridden for non-prod via `VECTOR_APP_DB_NAME`) |
| Vector DB | `BMT_Vector` (pinned) |
| Vector collection | `knowledge_chunks` |
| Checkpoint collection | `indexer_checkpoints` |
| Atlas Vector Search index | `knowledge_chunks_vector_index` |
| Embedding model | `intfloat/multilingual-e5-small` |
| Dimensions / similarity | `384` / `cosine` |
| E5 prefixes | `passage: ` (documents), `query: ` (queries) |

---

## 2. Source data

Only these four collections from `bookmytable` are read or watched:

| Collection | Source type in vectors | What is indexed |
|---|---|---|
| `restaurantbranches` | `restaurant_description` | Name/branch, city, cuisines, services, description |
| `menucategories` | `menu_category` | Category name, description, restaurant context |
| `menuitems` | `menu_item` | Item name, description, food type, category name, restaurant context |
| `reviews` | `review` | Published, non-empty review text + rating only (no reviewer PII) |

Never read, watched, or vectorized: `bookings`, `users`, `payments`, `favorites`,
`user_interactions`, auth/session collections, or any other collection. The worker's
watch pipeline and `IndexingPipeline.apply_change` both refuse anything outside the
four source collections.

Data-shape handling (based on live data inspection):

- Restaurant branches exist in two shapes:
  - legacy/brand: `name`, `cuisine`, `cuisineTypes`, `location.city`, `services`;
  - onboarding: `branchName`, `cuisines`, `address.city`, `serviceModes`.
- Cuisine order: `cuisine` -> `cuisineTypes` -> `cuisines`; comma-joined tag strings
  are expanded into separate cuisine values.
- Prices are intentionally **not** embedded (use live prices from the app API).
- Review documents are included only when published/approved and non-empty; the
  `user` and `booking` fields are never embedded.
- Orphan categories/items whose parent branch no longer exists are skipped safely and
  counted in the run summary.
- `metadata.is_active` is computed from branch state (`isActive && status == "approved"
  && !isDeleted`) combined with child flags (category `isActive`; item `isActive` and
  `isAvailable`; review publication state).
- Two active/ready review chunks: reviewer identity or ids are not part of `text` or
  `metadata`.

### Chunking rules

- Deterministic chunk `_id`: `<source_type>:<source_id>:<chunk_index>` (e.g.
  `menu_item:6aa7f4e02096911a62529e03:0`).
- `content_hash` = SHA-256 of the normalized text that gets embedded.
- Limits: `MAX_CHUNK_CHARS=900`, `CHUNK_OVERLAP_CHARS=120`, `MAX_REVIEW_CHARS=2000`.
- Text is embedded as `passage: <text>`; search queries are embedded as `query: <text>`.
- Vectors are L2-normalized `float32` lists of length 384.

Live chunk counts from the current `bookmytable` data:

| Source type | Chunks | Active |
|---|---:|---:|
| `restaurant_description` | 15 | 12 |
| `menu_category` | 25 | 23 |
| `menu_item` | 61 | 59 |
| `review` | 2 | 2 |
| **Total** | **103** | **96** |

Skipped during live run: `categories_missing_parent=1`, `items_missing_parent=1`.

---

## 3. Vector document schema (`BMT_Vector.knowledge_chunks`)

```json
{
  "_id": "menu_item:6aa7f4e02096911a62529e03:0",
  "chunk_id": "menu_item:6aa7f4e02096911a62529e03:0",
  "restaurant_id": "6aa7f...restaurant branch ObjectId string",
  "source_type": "menu_item",
  "source_id": "6aa7f...menu item ObjectId string",
  "chunk_index": 0,
  "text": "Chicken Biryani is served at ...",
  "content_hash": "sha256-hex-of-normalized-text",
  "embedding_model": "intfloat/multilingual-e5-small",
  "metadata": {
    "city": "Mumbai",
    "cuisine": ["Indian", "Biryani", "North Indian"],
    "is_active": true,
    "status": "approved",
    "restaurant_name": "Example Restaurant",
    "category_id": "category ObjectId string",
    "category_name": "Biryani",
    "item_name": "Chicken Biryani",
    "food_type": "non_veg",
    "embedding_model": "intfloat/multilingual-e5-small"
  },
  "source_updated_at": "2026-05-11T10:01:37.065000+00:00",
  "embedding": [0.0123, -0.0456, "... 384 floats ..."],
  "embedding_dim": 384,
  "indexed_at": "2026-12-23 17:31:59.394000",
  "updated_at": "2026-12-23 17:31:59.394000"
}
```

Metadata varies slightly by source type:

- `restaurant_description`: `city`, `cuisine`, `is_active`, `status`, `restaurant_name`,
  `embedding_model`.
- `menu_category`: adds `category_name`.
- `menu_item`: adds `category_id`, `category_name`, `item_name`, `food_type`.
- `review`: `branch_type`, `rating` (no user/reviewer identifiers).

### Secondary indexes on `knowledge_chunks` (created idempotently by `ensure_schema`)

| Name | Key |
|---|---|
| `restaurant_source_type` | `{ restaurant_id: 1, source_type: 1 }` |
| `source_type_source_id` | `{ source_type: 1, source_id: 1 }` |
| `content_hash` | `{ content_hash: 1 }` |

---

## 4. Atlas Vector Search index

Index name: `knowledge_chunks_vector_index` on `BMT_Vector.knowledge_chunks`.
Definition (`ATLAS_VECTOR_INDEX_DEFINITION` in `vector/constants.py`):

```json
{
  "name": "knowledge_chunks_vector_index",
  "type": "vectorSearch",
  "definition": {
    "fields": [
      { "type": "vector", "path": "embedding", "numDimensions": 384, "similarity": "cosine" },
      { "type": "filter", "path": "restaurant_id" },
      { "type": "filter", "path": "source_type" },
      { "type": "filter", "path": "metadata.city" },
      { "type": "filter", "path": "metadata.cuisine" },
      { "type": "filter", "path": "metadata.is_active" },
      { "type": "filter", "path": "metadata.embedding_model" }
    ]
  }
}
```

`python -m vector.cli atlas-index` (or `ensure_vector_search_index`):

1. Inspects existing search indexes via `$listSearchIndexes` (falls back to
   `list_search_indexes()`).
2. If the pinned index exists with matching type + definition: leaves it untouched and
   waits for `READY` if needed (`action: "unchanged"`).
3. If absent: creates it and waits for `READY`.
4. If present with a **different** definition: refuses (`AtlasIndexMismatchError`) unless
   `--recreate` is passed; `--recreate` drops and recreates it.
5. If inspection/creation is rejected for permissions, prints guidance and the manual
   Atlas UI JSON fallback below.

Manual Atlas UI fallback: Atlas -> Search & Vector Search -> Create Search Index ->
`BMT_Vector` / `knowledge_chunks` -> JSON Editor -> paste the definition above.

---

## 5. Indexing and diff behavior

Entry points: `python -m vector.cli index` (full index) and `python -m vector.cli sync`
(incremental reconciliation sync). Both use `IndexingPipeline`.

For every expected chunk (computed from current source documents):

| State | Action |
|---|---|
| `_id` missing in vector store | embed + `ReplaceOne` upsert |
| `content_hash` changed | embed + `ReplaceOne` upsert |
| `embedding_model` changed | embed + `ReplaceOne` upsert |
| stored `embedding_dim != 384` | embed + `ReplaceOne` upsert |
| same hash/model/dims, metadata or `source_updated_at` changed | `$set` metadata/timestamps only (no embed) |
| otherwise | skip (unchanged) |

After processing, stale chunk ids for the affected scope are deleted. Full index uses
global obsolete cleanup; incremental sync / worker scopes cleanup to affected sources
when reconciling a specific source, and uses global cleanup on a full reconciliation.

`--force` re-embeds every expected chunk. Run summaries are stored in
`BMT_Vector.indexer_checkpoints` under `_id: "last_full_index"` / `"last_incremental_sync"`
with keys: `run_id`, `mode`, `status`, `started_at`, `finished_at`, `duration_seconds`,
`sources`, `skipped`, `expected_chunks`, `new_chunks`, `changed_chunks`,
`embedded_chunks`, `metadata_updated_chunks`, `unchanged_chunks`, `deleted_chunks`,
`failed_chunks`, `embedding_batches`, `vector_count_after`, `errors`.

---

## 6. Change Stream worker

Run as a separate long-running process: `python -m vector.cli worker`.

- Watches **only** `restaurantbranches`, `menucategories`, `menuitems`, `reviews` via
  `$match: { "ns.coll": { "$in": [...] } }`.
- Opens the change stream with `full_document="updateLookup"`.
- Handles `insert`, `update`, `replace`, `delete`. The latest source document is always
  re-fetched from `bookmytable` as the source of truth, which makes event application
  (and retries) idempotent.
- Application rules (`IndexingPipeline.apply_change`):
  - `menuitems`: re-fetch item, rebuild its chunk(s); old/new category chunks are also
    refreshed using stored `metadata.category_id`.
  - `menucategories`: re-fetch category and reindex its items.
  - `restaurantbranches`: re-fetch branch and reconcile branch + categories + items +
    reviews for that branch.
  - `reviews`: published & non-empty -> upsert; unpublished/deleted/missing -> delete.
  - Non-whitelisted collections raise `IndexingError("Refusing to vectorize ...")`.
- Resume token is stored in `indexer_checkpoints` (`_id` = `CHANGE_STREAM_CHECKPOINT_ID`,
  default `change_stream`) **only after** vector work for that event succeeds.
  Duplicate/replayed events converge to the same state.
- If no resume token exists (first run, or after clearing), a fresh stream is opened
  first and then an initial reconciliation sync runs, so changes that happen during the
  sync are buffered and applied afterwards.
- Expired/invalid resume tokens (codes 260/280/286 or matching messages) clear the
  checkpoint and trigger a reconciliation resync.
- `drop`/`rename`/`invalidate` events clear the checkpoint and request a resync.
- Failures during event application are retried with exponential backoff
  (`CHANGE_STREAM_MAX_RETRIES`, `CHANGE_STREAM_RETRY_BASE_SECONDS`). The checkpoint is
  not advanced for a failed event. Fatal errors (auth/permission codes 13/18,
  configuration errors, worker errors) exit non-zero.
- Transient stream errors cause reconnection with backoff up to `CHANGE_STREAM_MAX_RETRIES`.
- Heartbeat/status is written to `indexer_checkpoints` `_id: "worker_status"` (state,
  pid, events_processed, retries, resyncs, timestamps, sanitized last_error).
- SIGINT/SIGTERM requests a graceful stop after the current step.
- The worker never vectorizes bookings, users, interactions, auth or payment data.

Checkpoint/status documents in `BMT_Vector.indexer_checkpoints`:

| `_id` | Purpose |
|---|---|
| `change_stream` | resume token + last processed event metadata (token is never exposed in status output) |
| `last_full_index` | summary of last `index` run |
| `last_incremental_sync` | summary of last `sync` or worker initial sync |
| `worker_status` | worker heartbeat/state |

---

## 7. Search API (FastAPI)

Start from `bookmytable-recommendation`:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### `GET /health`

Liveness + pinned configuration. No DB access.

```json
{
  "status": "ok",
  "service": "bookmytable-vector-search",
  "vector_db": "BMT_Vector",
  "collection": "knowledge_chunks",
  "embedding_model": "intfloat/multilingual-e5-small",
  "embedding_dimensions": 384
}
```

### `POST /search/semantic`

Request body (`extra="forbid"`):

| Field | Type | Constraints / default |
|---|---|---|
| `query` | string | required, 1..500 chars (trimmed) |
| `limit` | int | 1..20, default 5 |
| `restaurant_id` | string? | 1..64 chars `[A-Za-z0-9_-]` |
| `source_type` | string? | one of `restaurant_description`, `menu_category`, `menu_item`, `review` |
| `city` | string? | 1..80 chars, exact match on `metadata.city` (case-sensitive) |
| `cuisine` | string? | 1..80 chars, exact match on a `metadata.cuisine` array element |
| `active_only` | bool | default `true`; filters `metadata.is_active == true` |
| `num_candidates` | int? | 1..1000, must be >= `limit`; default `min(max(limit*10, 50), 1000)` |
| `min_score` | float? | 0..1, optional post-filter on `vectorSearchScore` |

Always applied: `metadata.embedding_model == "intfloat/multilingual-e5-small"` filter.
The query is embedded with the `query: ` prefix using E5.

Response:

```json
{
  "query": "creamy curry",
  "count": 3,
  "results": [
    {
      "chunk_id": "menu_item:...:0",
      "score": 0.9206,
      "restaurant_id": "...",
      "source_type": "menu_item",
      "source_id": "...",
      "chunk_index": 0,
      "text": "...",
      "metadata": { "city": "Mumbai", "cuisine": ["..."], "is_active": true }
    }
  ]
}
```

Errors: invalid input -> `422` (validation) or `422` detail from service `ValueError`;
embedding/Atlas search unavailable -> `503`; unexpected status failure -> `503`.

```powershell
$body = @{ query = "creamy curry"; limit = 5; city = "Mumbai"; source_type = "menu_item" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/search/semantic" `
  -ContentType "application/json" -Body $body
```

### `GET /vector/status?include_atlas_index=true`

Returns vector DB/collection names, model + dimensions, vector counts (total, by
`source_type`, by `embedding_dim`, inactive count), checkpoint/run summaries, worker
status, and Atlas vector index state (`present`, `status`, `queryable`,
`definition_matches`, other search indexes). Pass `include_atlas_index=false` to skip
Atlas Search index inspection if the connection user lacks search-index permissions.
The raw resume token is never returned (only `resume_token_saved`).

---

## 8. CLI reference

Run from `bookmytable-recommendation` (activation optional):

```powershell
# One-time environment setup (if venv is not already provisioned)
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Full index: embeds new/changed chunks and removes obsolete chunks
.\.venv\Scripts\python.exe -m vector.cli index

# Force re-embed everything (e.g. after model upgrade or corruption)
.\.venv\Scripts\python.exe -m vector.cli index --force

# Incremental reconciliation sync (no change stream needed)
.\.venv\Scripts\python.exe -m vector.cli sync
.\.venv\Scripts\python.exe -m vector.cli sync --force

# Create/inspect the Atlas Vector Search index (inspect first; never overwrites
# a mismatched index without --recreate)
.\.venv\Scripts\python.exe -m vector.cli atlas-index
.\.venv\Scripts\python.exe -m vector.cli atlas-index --no-wait
.\.venv\Scripts\python.exe -m vector.cli atlas-index --recreate --timeout 300

# Change Stream worker (separate terminal / process manager; Ctrl+C to stop)
.\.venv\Scripts\python.exe -m vector.cli worker

# Status (counts, run summaries, worker heartbeat, Atlas index state)
.\.venv\Scripts\python.exe -m vector.cli status
.\.venv\Scripts\python.exe -m vector.cli status --no-atlas-index

# Semantic search
.\.venv\Scripts\python.exe -m vector.cli search "creamy curry" --limit 5
.\.venv\Scripts\python.exe -m vector.cli search "spicy biryani" --city Mumbai `
  --source-type menu_item --cuisine "North Indian" --limit 3
# Other flags: --restaurant-id <id> --include-inactive --num-candidates 100 --min-score 0.4

# FastAPI server
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Notes:

- `--city` and `--cuisine` are exact, case-sensitive Atlas filter values (examples from
  live data: `Mumbai`, `Kota`, `North Indian`, `Italian`).
- CLI JSON output is UTF-8 safe; on Windows consoles with legacy code pages it falls
  back to `\uXXXX` escapes when the output stream cannot encode a character.
- `index`/`sync` return exit code 1 if the summary status is not `success` (partial
  failures are reported in `errors`/`failed_chunks`).

---

## 9. Environment variables

The existing `.env` in `bookmytable-recommendation` is reused and never modified by
the code. Only variable names are listed here.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `MONGO_URI` | yes | - | Reused from existing `.env`; masked in `Settings.__repr__`, never logged; Mongo URIs in errors are redacted as `[redacted-uri]` |
| `VECTOR_APP_DB_NAME` | no | `bookmytable` | Source DB; refused if set to `BMT_Vector` |
| `INDEX_BATCH_SIZE` | no | `32` | Source/chunk processing batch size |
| `EMBEDDING_BATCH_SIZE` | no | `32` | Model encode batch size |
| `INDEX_LOG_LEVEL` | no | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `CHANGE_STREAM_CHECKPOINT_ID` | no | `change_stream` | `_id` of resume-token checkpoint doc |
| `CHANGE_STREAM_MAX_RETRIES` | no | `5` | Retries per event and per stream failure (>= 0) |
| `CHANGE_STREAM_RETRY_BASE_SECONDS` | no | `2.0` | Exponential backoff base for event retries |
| `CHANGE_STREAM_MAX_AWAIT_MS` | no | `1000` | Change stream `max_await_time_ms` (>= 100) |
| `SEARCH_API_HOST` | no | `127.0.0.1` | Informational/default host for the FastAPI service |
| `SEARCH_API_PORT` | no | `8000` | Informational/default port |
| `SEARCH_API_CORS_ORIGINS` | no | `http://localhost:8080,http://localhost:5173` | Comma-separated CORS allowlist |
| `MONGO_TIMEOUT_MS` | no | `15000` | Mongo client server selection timeout (>= 1000) |

Fixed by code (not env): vector DB `BMT_Vector`, collections `knowledge_chunks` /
`indexer_checkpoints`, index name `knowledge_chunks_vector_index`, model
`intfloat/multilingual-e5-small`, dimensions `384`.

The `.env` file must never be committed or printed; use the variable names above in
deployment configuration managers.

---

## 10. Tests

The vector tests use in-memory fakes for MongoDB/embeddings and never touch production
data; one test loads the real E5 model (cached) to verify 384 dimensions, `passage: ` /
`query: ` prefixes, normalization, and cosine similarity.

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_vector_chunking.py tests/test_vector_embedding.py `
  tests/test_vector_embedding_real.py tests/test_vector_indexing.py `
  tests/test_vector_change_stream.py tests/test_vector_search_api.py -q
```

Latest result: **153 passed**.

Coverage highlights:

- `test_vector_chunking.py` (24): deterministic ids/hashes, both branch shapes, comma
  tags, city/cuisine extraction, active flags, orphan skipping, review PII exclusion,
  price exclusion, chunk splitting/overlap, source whitelist.
- `test_vector_embedding.py` + `test_vector_embedding_real.py`: E5 prefix enforcement,
  batching, dimension/NaN validation, normalization, real model shape/prefix behavior.
- `test_vector_indexing.py`: diff rules (new/changed/metadata-only/unchanged/forced),
  obsolete cleanup, batch summaries, idempotent re-runs, failure isolation, event
  handlers for items/categories/branches/reviews (including cleanup of a stale chunk
  when a previously published review is no longer published during branch reconcile).
- `test_vector_change_stream.py` (16): watch filter/updateLookup, insert/update/replace/
  delete handling, checkpoint only after success, retries + backoff, token expiry
  resync, fatal errors, graceful stop, ignored operations, non-watched collection skip,
  initial sync before tailing, heartbeat, no duplicate vectors, no interaction vectorization.
- `test_vector_search_api.py` (69): filter construction, `$vectorSearch` pipeline shape,
  embedded query prefix, score filtering, validation, FastAPI endpoints/errors/status,
  checkpoint serialization/token redaction, Atlas index inspect/create/recreate/wait
  logic, CLI behavior.

Do not run the older `tests/test_e1.py`, `tests/test_ncf.py`,
`tests/test_ranking_metrics.py` as part of this suite (they belong to earlier work).

---

## 11. Live verification log (performed on 2026-12-23)

1. `python -m vector.cli index`: `status=success`, `expected_chunks=103`,
   `embedded_chunks=103`, 4 embedding batches, `vector_count_after=103`, no errors.
2. `python -m vector.cli sync`: `embedded_chunks=0`, `metadata_updated_chunks=0`,
   `unchanged_chunks=103`, `deleted_chunks=0`, `vector_count_after=103` (idempotent).
3. `python -m vector.cli atlas-index`: inspected existing indexes (`[]`), created
   `knowledge_chunks_vector_index`, observed `status=READY`, `queryable=true`,
   `observed_definition_matches=true`. A second run returned `action=unchanged`.
   `$listSearchIndexes` works with the current Atlas user.
4. `python -m vector.cli status`: 103 total chunks, `by_source_type` =
   `{menu_category: 25, menu_item: 61, review: 2, restaurant_description: 15}`,
   `by_embedding_dim` = `{384: 103}`, `inactive_chunks=7`, Atlas index READY /
   queryable / definition matches.
5. Direct collection inspection: secondary indexes present
   (`restaurant_source_type`, `source_type_source_id`, `content_hash`), every sample
   embedding has 384 float values, metadata has no reviewer PII.
6. `python -m vector.cli search "creamy curry" --limit 5` returned relevant menu items
   and categories (top score 0.9206); filtered search
   `"spicy chicken biryani" --city Mumbai --source-type menu_item --cuisine "North Indian"`
   returned 3 matching active Mumbai menu items only.
7. FastAPI run with `uvicorn app.main:app --host 127.0.0.1 --port 8000`:
   `/health` 200, `POST /search/semantic` 200 with filtered results,
   `GET /vector/status` 200 with `atlas_vector_search.status=READY`, and an empty query
   returned `422`.
8. Change Stream worker smoke test against the live cluster: opened the real stream on
   the four collections, ran the initial reconciliation sync (`embedded=0`,
   `unchanged=103`, `vector_count=103`), wrote `worker_status` heartbeat
   (`state=running`), then stopped cleanly (`state=stopped`) without errors. No source
   documents were modified. No live event was injected into production collections;
   event handling paths are covered by the 16 worker tests and the indexing tests.

---

## 12. Manual / operational steps

1. **Deploy/run the worker continuously** in a process manager (systemd, PM2,
   Windows Task Scheduler/NSSM, container). Restart policy should be "always".
   Run only one worker per environment/collection to avoid redundant embedding work
   (the pipeline is idempotent, so brief overlap is harmless).
2. **After deploys that change chunk text logic**, run `python -m vector.cli index`
   (or `sync`) manually once. `content_hash` changes trigger re-embedding and obsolete
   cleanup automatically; the worker only reacts to source-document events.
3. **Next.js/React app integration**: the frontend does not call this FastAPI service
   yet; it is exposed as an independent service on `127.0.0.1:8000` (or deployed
   behind your API gateway). Configure the allowed origins with
   `SEARCH_API_CORS_ORIGINS`.
4. **Atlas permissions**: if the app user cannot manage search indexes, either grant
   search-index permissions or create the index once in the Atlas UI using the JSON in
   section 4. Reads via `$vectorSearch` only need normal data access.
5. **Resume-token reset**: to force a full reconciliation, delete/clear the
   `change_stream` resume token via `CheckpointStore.clear_resume_token()` and restart
   the worker; it will open a fresh stream and run the initial sync.
6. **Model/version upgrade**: changing model or dimensions requires updating
   `constants.py` (and tests), running `index --force`, and recreating the Atlas index
   with `atlas-index --recreate` since the vector dimension/dimension filter would
   change.
7. **Monitoring**: poll `GET /vector/status` or `python -m vector.cli status`.
   Alert on: worker `state` not `running` with fresh `heartbeat_at`, `resume_token` lost
   unexpectedly, vector counts dropping, or Atlas index not `READY`. Never expose the
   raw token; status output already redacts it.

---

## 13. Known limitations / risks

- **Eventual consistency**: the worker is asynchronous; changes appear in search after
  the stream event is processed. For immediate consistency after bulk content edits,
  run `sync`.
- **Single-region / single-cluster assumption**: the vector pipeline pins
  `BMT_Vector` on the same cluster as `MONGO_URI`; deploying the app DB and vector DB
  on different clusters would require passing separate clients.
- **Model download on first run**: `intfloat/multilingual-e5-small` is loaded via
  `sentence-transformers`; the first run downloads weights to the HF cache (network
  needed, ~450 MB) and takes longer. The CLI/worker/API need access to that cache.
- **Exact city/cuisine matching**: filters are case-sensitive and match stored
  metadata values as-is. Normalize filter inputs or add canonicalization before relying
  on user-typed city/cuisine filters.
- **Atlas index field limit**: the definition uses 7 fields; adding many more filters
  must stay within Atlas Search index limits.
- **Costs / performance**: embeddings are computed on CPU in this environment; bulk
  re-embeds take ~37s for 103 chunks. Larger catalogs should use a GPU/embedding
  service and tuned `INDEX_BATCH_SIZE` / `EMBEDDING_BATCH_SIZE`.
- **Checkpoint collections are state**: `indexer_checkpoints` lives in `BMT_Vector`; if
  it is deleted, the worker runs a full reconciliation on next start (safe, just slower).
- **No automatic source schema enforcement**: source documents are read defensively and
  missing required fields are skipped with counters, but new document shapes may
  silently drop content until chunk builders are updated.
- **Production mutations**: live verification intentionally avoided writing to app
  collections. Before enabling the worker in production, test one harmless update in a
  staging DB (`VECTOR_APP_DB_NAME`) and confirm the resulting vector document, resume
  token, and worker status.
- **Windows console encoding**: non-ASCII menu/review text displays as `?` on legacy
  cp1252 consoles; the underlying data and API responses are UTF-8/JSON correct.

---

## 14. File map (`bookmytable-recommendation`)

```
app/
  __init__.py
  config.py              # env loading, Settings repr masking, logging
  db.py                  # Mongo client + app/vector DB handles
  main.py                # FastAPI app (/health, /search/semantic, /vector/status)
  schemas.py             # Pydantic request/response models
vector/
  __init__.py
  constants.py           # pinned names, model, chunk limits, Atlas index definition
  chunks.py              # deterministic chunk builders for the 4 source types
  source_repository.py   # read-only access to bookmytable source collections
  embedding.py           # E5 embedding service with passage/query prefixes
  vector_store.py        # Atlas $vectorSearch + bulk upsert/update/delete + schema
  indexer.py             # diff/embed/apply_change/run_full_index/run_incremental_sync
  checkpoint.py          # resume token, run summaries, worker status
  atlas_index.py         # inspect/create/recreate/wait/overview of Atlas index
  search.py              # filter builder + SemanticSearchService
  status_service.py      # aggregates vector/checkpoint/index state
  change_stream.py       # Change Stream worker
  cli.py                 # index/sync/worker/status/search/atlas-index commands
tests/
  vector_fakes.py
  test_vector_chunking.py
  test_vector_embedding.py
  test_vector_embedding_real.py
  test_vector_indexing.py
  test_vector_change_stream.py
  test_vector_search_api.py
requirements.txt
VECTOR_PIPELINE_GUIDE.md
```
