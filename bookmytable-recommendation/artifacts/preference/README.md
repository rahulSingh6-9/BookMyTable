# Component 1 — User Preference

**What it does.** Converts a user's stated needs (city, area, cuisines, budget,
rating, party size, date/time, free-text soft preferences) into a stable,
serialisable preference object, and produces transparent match reasons for
each candidate.

**Runtime code (canonical, under `app/`).**

| Module | Responsibility |
|---|---|
| `app/recommendation/schemas.py` | `Preferences`, `BudgetPreference`, `Intent`, `MatchedPreferences`, `RecommendationCard`, `INTENTS`, `DISCOVERY_INTENTS` |
| `app/recommendation/preferences.py` | `current_preferences`, `merge_preferences`, `required_clarification`, `build_knowledge_query` — merge rules for follow-ups ("make it cheaper") and clarification detection |
| `app/recommendation/feature_assembly.py` | `cuisine_matches`, `soft_matches`, `history_affinity`, `score_candidate`, `_rag_scores_by_restaurant` |
| `app/recommendation/business_rules.py` | `matched_preferences_for`, `fallback_reason` — grounded explanations of why a restaurant matches |
| `app/conversational_ai/nodes.py` | route selection and clarification helpers that consume the preference object |

**Legacy sources (preserved, untouched).**

- `ml/preprocessing/clean_data.py`, `ml/preprocessing/prepare_interactions.py`
- `ml/features/build_features.py`
- `datasets/processed/users.csv`, `restaurants.csv`, `restaurant_features.csv`

**Data / model inputs.** Encoders and preprocessing artefacts remain under
`ml/preprocessing/` and `datasets/processed/`. No encoder was re-fit and no
processed CSV was rewritten.

**Invariants verified.**

- `ai.preferences` / `ai.schemas` resolve to the canonical `app.*` modules
  (shim identity checks in `scripts/verify_phase1.py`).
- Hard constraints (city, budget range, explicit cuisines) stay deterministic;
  Gemini only extracts structured fields and never assigns scores.
- Follow-up refinement preserves earlier preferences unless explicitly
  cleared (`tests/conversational_ai/test_ai_graph.py`).
