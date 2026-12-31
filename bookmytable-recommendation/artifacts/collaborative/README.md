# Component 2 — Collaborative Filtering

**What it does.** Traditional CF and hybrid baselines built on the processed
interaction matrix (user-based, item-based, matrix factorization, content-based,
hybrid, advanced ranking). Their historical evaluation metrics are preserved as
evidence and are **not** recomputed at request time.

**Runtime code (canonical, under `app/`).**

| Module | Responsibility |
|---|---|
| `app/recommendation/feature_assembly.py` | `history_affinity` — affinity signal derived from the authenticated user's own history in the application DB |
| `app/recommendation/candidate_merger.py` | `rank_with_ml`, `structured_order_from_ml_result`, `fallback_scores_for` — merges model scores with structured ranking |
| `app/recommendation/candidate_generation.py` | `CatalogCandidateGenerator`, `dedupe_candidates` — candidate pool over the verified catalogue |
| `app/recommendation/pipeline.py` | Single `RecommendationPipeline` that wires candidates, retrieval, ML adapter and ranking |

**Legacy sources and evaluation assets (preserved, untouched).**

- `ml/models/content_based.py`
- `ml/models/user_based_cf.py`
- `ml/models/item_based_cf.py`
- `ml/models/matrix_factorization.py`
- `ml/models/hybrid_recommendation.py`
- `ml/models/advanced_ranking.py`
- `ml/features/build_interaction_matrix.py`
- `ml/evaluation/compare_cf_models.py`, `evaluate_model.py`, `hybrid_evaluation.py`, `split_data.py`, `baseline.py`
- `datasets/processed/user_item_matrix.csv`
- `datasets/processed/cf_model_comparison.csv`
- `datasets/processed/hybrid_evaluation.csv`

**Historical metrics (unchanged, read from preserved CSVs).**

- `cf_model_comparison.csv`: User-Based CF NDCG@5 = 0.0397, Item-Based CF
  NDCG@5 = 0.0454, Matrix Factorization NDCG@5 = 0.0363 (76 evaluated users).
- `hybrid_evaluation.csv`: Hybrid Recommendation NDCG@5 = 0.0380 (76 users).

These are stored metric snapshots, not trainable state changed by the
restructure.
