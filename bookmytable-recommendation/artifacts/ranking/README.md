# Component 5 — Ranking

**What it does.** Deterministically orders verified candidate restaurants and
assigns the displayed reasons/scores. Gemini never assigns scores or chooses
restaurant ids.

**Runtime code (canonical, under `app/`).**

| Module | Responsibility |
|---|---|
| `app/recommendation/ranking.py` | Facade re-exporting the ranking helpers (preserves `ai.ranking` / `app.recommendation.ranking` imports) |
| `app/recommendation/feature_assembly.py` | `score_candidate`, `soft_matches`, `history_affinity`, `_rag_scores_by_restaurant`, `cuisine_matches` |
| `app/recommendation/business_rules.py` | `matched_preferences_for`, `fallback_reason` |
| `app/recommendation/candidate_merger.py` | `rank_structured`, `rank_with_ml`, `structured_order_from_ml_result`, `fallback_scores_for` |
| `app/recommendation/evaluation.py` | Ranking metric helpers (e.g. NDCG) used by offline evaluation |
| `app/recommendation/pipeline.py` | Ties candidate generation → retrieval → NCF adapter → ranking together |

**Legacy evaluation assets (preserved, untouched).**

- `ml/evaluation/ranking_utils.py` (protected hash)
- `ml/evaluation/optimize_ranking_weights.py`
- `ml/evaluation/evaluate_ranking_models.py`
- `ml/models/advanced_ranking.py`
- `datasets/processed/ranking_optimization_grid.csv`, `ranking_optimization_results.csv`, `ranking_model_evaluation.csv`
- `ml/evaluation/PHASE_5_EVALUATION_REPORT.md`, `ml/evaluation/PHASE_6_1_AUDIT_AND_IMPROVEMENT_PLAN.md` (protected hashes)

**Ordering behaviour.**

1. Hard constraints (city / budget / explicit cuisine) filter candidates.
2. If the existing NCF adapter reports `ml_used=True` (synthetic vocabulary
   match), its scores order candidates and are labelled as model scores.
3. Otherwise the deterministic structured/history signals order candidates and
   `ml_used=False` with an explicit `fallback_reason` is reported honestly.
4. RAG similarity only contributes as an evidence signal; it cannot bypass
   hard filters or invent restaurants.

**Historical metrics** live in `datasets/processed/ranking_model_evaluation.csv`
and `datasets/processed/ranking_optimization_results.csv`; they were not
modified or recomputed during the restructure.
