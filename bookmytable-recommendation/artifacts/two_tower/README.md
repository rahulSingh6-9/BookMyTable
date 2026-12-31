# Component 3 — Two-Tower / NCF (NeuMF)

**What it does.** Neural Collaborative Filtering with a Generalized Matrix
Factorization (GMF) tower and an MLP tower over learned user/item embeddings.
Scores candidates for a user; training, evaluation and inference code are
preserved verbatim.

**Checkpoints (preserved, hash-protected, never overwritten).**

| Path | Role |
|---|---|
| `models/deep_learning/ncf_best.pt` + `ncf_best_metadata.json` | Base NeuMF final checkpoint (config C6: GMF 8, MLP 16, layers 32→16, 8 negatives/positive) |
| `models/deep_learning/ncf_validation_best.pt` + metadata | Validation-selected checkpoint |
| `models/deep_learning/smoke/*` | Smoke-test checkpoints (not used at runtime) |
| `models/phase_6_1/e1/e1_selected.pt` + `e1_selected_metadata.json` | Phase 6.1 selected experiment (`E1b_k4`, weighted positive labels) |
| `models/phase_6_1/e1/E1a_binary.pt`, `E1b_k0.pt`, `E1b_k1.pt`, `E1b_k2.pt`, `E1b_k4.pt`, `E1c_strong_only.pt` + metadata | E1 experiment variants |
| `outputs/phase_6_1/e1/selection.json` | Selection record: `E1b_k4`, validation NDCG@5 0.2753, validation AUC 0.5819 |

**Legacy training / evaluation code (preserved, untouched).**

- `ml/deep_learning/config.py`, `dataset.py`, `negative_sampling.py`, `ncf_model.py`
- `ml/deep_learning/train_ncf.py`, `evaluate_ncf.py`, `inference.py`, `e1_experiment.py`
- `workbook`: `ml/deep_learning/e1_experiment.py` (weighted BCE, E1 runner)
- `outputs/deep_learning/*` and `outputs/phase_6_1/e1/*` (training histories,
  comparisons, per-user recommendations, reports)

**Canonical runtime adapter.**

- `app/recommendation/models/ncf_adapter.py` — `MLAdapter` loads the existing
  `NCFRecommender` (`ml/deep_learning/inference.py`) and calls `rank` for
  candidate ids.
- **Honest fallback:** the shipped checkpoint vocabulary is synthetic
  (`U001..U100`, `R001..R050`). Live BookMyTable users/restaurants use MongoDB
  ObjectIds that are not in the vocabulary, so the adapter returns
  `ml_used=False`, `fallback_reason` set (e.g. `structured_fallback`,
  `history_informed_fallback`) and never fabricates ML scores. Ranking then
  uses deterministic structured/history signals from
  `app/recommendation/candidate_merger.py`.
- No retraining, re-indexing, or vocabulary remapping was performed in this
  restructure, and `ml/deep_learning/*` plus the protected model/output files
  match `outputs/phase_6_1/e1/baseline_hashes_before.json`.

**Evidence commands.**

```powershell
.\venv\Scripts\python.exe -m pytest tests\recommendation\test_ncf.py tests\recommendation\test_e1.py -q
```
