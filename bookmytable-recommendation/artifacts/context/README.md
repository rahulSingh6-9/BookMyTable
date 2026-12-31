# Component 4 — Context / Behaviour

**What it does.** Combines conversation context (authenticated user, history,
previous recommendations, follow-up preferences), request context (date/time,
party size, availability) and retrieved knowledge evidence (RAG) into the
signals used by ranking. All context is read-only and server-verified.

**Runtime code (canonical, under `app/`).**

| Module | Responsibility |
|---|---|
| `app/conversational_ai/state.py` | `ChatState` (typed conversation memory + turn state) and `GraphDependencies` |
| `app/conversational_ai/graph.py` | LangGraph workflow: receive → load context → classify → route → tool nodes → generate → finalize |
| `app/conversational_ai/nodes.py` | Pure routing/state helpers, clarification updates, error aggregation |
| `app/conversational_ai/agents.py` | `build_primary_agent` — single primary agent compiled from the graph |
| `app/conversational_ai/tools/chatbot_tools.py` | 8 controlled read-only tools (search, recommendations, retrieval, details, menu, availability, user preferences, explanation) |
| `app/conversational_ai/runtime.py` | Lazy singleton runtime, persistence, SSE event generator, health |
| `app/recommendation/pipeline.py` | Single pipeline reused by tools for candidate + knowledge + ML + ranking stages |
| `app/recommendation/feature_assembly.py` | `history_affinity`, `_rag_scores_by_restaurant`, `soft_matches` |
| `app/retrieval/*` | Atlas Vector Search adapter (`rag_adapter.py`), E5 embeddings, pinned constants (`BMT_Vector`, `knowledge_chunks`, 384 dims) |
| `app/integrations/bmt_backend.py` | Read-only availability bridge to the Node backend (no booking/payment creation) |

**Legacy feature engineering assets (preserved, untouched).**

- `ml/features/build_ranking_features.py`
- `datasets/processed/interactions.csv`, `weighted_interactions.csv`, `restaurant_ranking_features.csv`

**Context / evidence rules.**

- Identity comes only from verified backend auth headers (`X-Internal-Secret`
  + `X-User-Id`); client context (city etc.) is advisory, validated server-side.
- Availability is read-only; the assistant returns navigation guidance and
  never creates bookings or payments.
- RAG is conditional. Embedding prefixes are pinned: `query: ` for queries,
  `passage: ` for indexed chunks; model `intfloat/multilingual-e5-small`,
  384 dimensions, existing Atlas index on `BMT_Vector.knowledge_chunks`.
- No re-embedding or re-indexing was performed during the restructure.
