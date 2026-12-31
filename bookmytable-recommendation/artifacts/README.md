# ML Artifacts Registry (reference only — assets stay in place)

This folder is the **documentation and manifest layer** for the preserved ML
components. It does not contain copies of trained binaries. All checkpoints,
datasets, outputs and legacy training sources remain where they have always
lived so that the SHA-256 guards in
`tests/recommendation/test_e1.py::test_baseline_artifacts_unchanged` and the
baseline recorded in `outputs/phase_6_1/e1/baseline_hashes_before.json` keep
matching.

Nothing under `ml/`, `models/`, `outputs/` or `datasets/processed/` was
modified, retrained, renamed or deleted during the Phase 1 restructure.

## Component index

| # | Component | Canonical runtime code (under `app/`) | Preserved training / evaluation assets |
|---|---|---|---|
| 1 | User Preference | `app/recommendation/preferences.py`, `feature_assembly.py`, `business_rules.py`, `schemas.py` | `ml/preprocessing/`, `ml/features/build_features.py`, `datasets/processed/{users,restaurants,restaurant_features}.csv` |
| 2 | Collaborative Filtering | `app/recommendation/candidate_generation.py`, `candidate_merger.py`; scoring signals in `feature_assembly.py` | `ml/models/` (content-based, user/item CF, matrix factorization, hybrid, advanced ranking), `ml/features/build_interaction_matrix.py`, `datasets/processed/{user_item_matrix,cf_model_comparison,hybrid_evaluation}.csv` |
| 3 | Two-Tower / NCF (NeuMF) | `app/recommendation/models/ncf_adapter.py` (loads `ml/deep_learning/inference.py`) | `ml/deep_learning/`, `models/deep_learning/`, `models/phase_6_1/e1/`, `outputs/deep_learning/`, `outputs/phase_6_1/e1/` |
| 4 | Context / Behaviour | `app/recommendation/pipeline.py`, `feature_assembly.py`; session/context in `app/conversational_ai/{state,graph,nodes}.py`; evidence in `app/retrieval/` | `ml/features/build_ranking_features.py`, `datasets/processed/{interactions,weighted_interactions,restaurant_ranking_features}.csv`, `BMT_Vector.knowledge_chunks` |
| 5 | Ranking | `app/recommendation/{ranking,feature_assembly,business_rules,candidate_merger}.py`, `app/recommendation/evaluation.py` | `ml/evaluation/{ranking_utils,optimize_ranking_weights,evaluate_ranking_models}.py`, `datasets/processed/{ranking_optimization_results,ranking_model_evaluation}.csv`, `ml/evaluation/PHASE_5_EVALUATION_REPORT.md`, `ml/evaluation/PHASE_6_1_AUDIT_AND_IMPROVEMENT_PLAN.md` |

Component detail sheets live in:

- [`preference/README.md`](./preference/README.md)
- [`collaborative/README.md`](./collaborative/README.md)
- [`two_tower/README.md`](./two_tower/README.md)
- [`context/README.md`](./context/README.md)
- [`ranking/README.md`](./ranking/README.md)

## Machine-readable manifest

[`manifest.json`](./manifest.json) lists:

- every protected relative path with its expected SHA-256 (copied verbatim
  from `outputs/phase_6_1/e1/baseline_hashes_before.json`),
- checkpoint metadata summaries,
- the single runtime recommendation pipeline and the five component modules,
- legacy `ai/*` / `vector/*` module → canonical `app/*` module mapping.

## Re-verification

```powershell
.\venv\Scripts\python.exe -m pytest tests\recommendation\test_e1.py -q
.\venv\Scripts\python.exe scripts\verify_phase1.py
```

Both commands recompute the hashes and fail if any protected asset changed.
