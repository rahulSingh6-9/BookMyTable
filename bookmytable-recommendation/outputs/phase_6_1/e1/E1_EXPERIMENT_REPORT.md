# Phase 6.1 — E1 Weighted Positive Label Experiment Report

**Project:** BookMyTable Recommendation
**Date executed:** 2026-11-25
**Scope:** E1 only — weighted positive labels for NeuMF. No other Phase 6.1 experiment was implemented.
**Status:** Complete. All results below are from executed runs, not estimates.
**Artifact protection:** 26 protected baseline files hashed before and after; **all unchanged**.

---

## 1. Files created or modified

### Created (no existing source file was modified)

| Path | Purpose |
|---|---|
| `ml/deep_learning/e1_experiment.py` | New, self-contained E1 runner: weighted BCE, dataset factory, validation experiments, selection, single final evaluation, reporting finalizer. |
| `tests/test_e1.py` | 15 new unit tests for weighted loss, sample weights, k=0 equivalence, reproducibility, dataset arity, protocol guards, and baseline hash integrity. |
| `outputs/phase_6_1/e1/baseline_hashes_before.json` | SHA-256 of 26 protected artifacts captured **before** implementation. |
| `outputs/phase_6_1/e1/baseline_hashes_after.json` | Same hashes after implementation; `all_unchanged: true`. |
| `outputs/phase_6_1/e1/experiment_configs.csv` | Exact configurations for all six variants. |
| `outputs/phase_6_1/e1/training_history.csv` | 213 per-epoch rows (all six variants). |
| `outputs/phase_6_1/e1/validation_results.csv` | Six validation summaries plus example diagnostics. |
| `outputs/phase_6_1/e1/validation_per_user_ndcg.csv` | 13 strong validation users × 6 variants. |
| `outputs/phase_6_1/e1/final_training_history.csv` | 28 epochs of the selected model's all-data retrain. |
| `outputs/phase_6_1/e1/selection.json` | Selection rule, paired validation CIs, and single-test-evaluation record. |
| `outputs/phase_6_1/e1/test_results.csv` | Selected model + all existing Phase 6/5 baselines. |
| `outputs/phase_6_1/e1/paired_comparisons.csv` | Paired bootstrap NDCG@5 CIs versus baselines. |
| `outputs/phase_6_1/e1/per_user_recommendations.csv` | 85 rows = 17 users × 5 ranks for E1_Selected. |
| `outputs/phase_6_1/e1/E1_EXPERIMENT_REPORT.md` | This report. |
| `models/phase_6_1/e1/E1a_binary.pt`, `E1b_k0.pt`, `E1b_k1.pt`, `E1b_k2.pt`, `E1b_k4.pt`, `E1c_strong_only.pt` (+ `_metadata.json` for each) | Six fit-only validation-best checkpoints. |
| `models/phase_6_1/e1/e1_selected.pt`, `e1_selected_metadata.json` | Final selected checkpoint retrained on all training rows. |

### Not modified

`ml/deep_learning/{config,dataset,negative_sampling,ncf_model,train_ncf,evaluate_ncf,inference}.py`,
all Phase 1–5 source files, all processed CSVs, both Phase 6 checkpoints and
their metadata, all Phase 6 evaluation CSVs, `app/`, and dependencies.

### Commands executed

```powershell
.\venv\Scripts\python.exe -m unittest tests.test_e1 tests.test_ncf tests.test_ranking_metrics -v
.\venv\Scripts\python.exe -m ml.deep_learning.e1_experiment train --device cpu
.\venv\Scripts\python.exe -m ml.deep_learning.e1_experiment evaluate --device cpu
.\venv\Scripts\python.exe -m ml.deep_learning.e1_experiment finalize --device cpu
```

---

## 2. Exact implementation of weighted BCE

In `ml/deep_learning/e1_experiment.py`:

```python
def weighted_bce_with_logits(logits, targets, weights):
    per_example = F.binary_cross_entropy_with_logits(
        logits, targets, reduction="none"
    )
    sample_weights = torch.as_tensor(
        weights, dtype=per_example.dtype, device=per_example.device
    )
    total_weight = sample_weights.sum()
    return (per_example * sample_weights).sum() / total_weight
```

- Sample weights are applied to **individual per-example losses before
  reduction**, then divided by the sum of weights. The binary target is never
  changed.
- `build_sample_weights` returns `1 + k` for a positive whose aggregated
  training `interaction_weight >= 4`, and `1` for weak positives and all
  sampled negatives: `sample_weight = 1 + k · I(weight >= 4)`.
- `build_dataset_for_spec` uses the original 3-tensor `NCFDataset` for plain
  BCE (E1a, E1c) and a 4-tensor `WeightedNCFDataset` for weighted BCE (E1b).
- With all weights equal to 1, the weighted loss is mathematically the plain
  BCE mean. A unit test asserts equality of loss **and resulting model state**
  for k = 0 versus the binary control.
- Controls held fixed: C6 architecture (GMF 8 / MLP 16 / layers 32-16 /
  dropout 0.2, 5,209 parameters), seed 42, 8 negatives per positive,
  174/65 leave-latest-out split, the same validation universes, Adam
  lr 1e-3 / weight decay 1e-5, batch 256, max 100 epochs, patience 10,
  early stopping on validation AUC, relevance threshold 4, K = 5.
- Identical negative samples across E1a/E1b variants: all use the same fit
  positives, seed 42 and ratio 8; a unit test asserts that E1b-k0 and E1b-k4
  have byte-identical example tables and different weight vectors.

---

## 3. Experimental configurations

| Variant | k | Strong positive weight | Weak positive / negative weight | Training rows | Positives | Strong positives | Users | Restaurants |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| E1a_binary | 0 | 1 (plain BCE) | 1 | 1,557 | 173 | 56 | 80 | 50 |
| E1b_k0 | 0 | 1 | 1 | 1,557 | 173 | 56 | 80 | 50 |
| E1b_k1 | 1 | 2 | 1 | 1,557 | 173 | 56 | 80 | 50 |
| E1b_k2 | 2 | 3 | 1 | 1,557 | 173 | 56 | 80 | 50 |
| E1b_k4 | 4 | 5 | 1 | 1,557 | 173 | 56 | 80 | 50 |
| E1c_strong_only | 0 | 1 (plain BCE) | 1 | **504** | **56** | 56 | **42** | **48** |

E1c diagnostics (fit partition): **38 warm users with positive history but no
training example**, so their user embeddings remain at initialisation while
inference would still serve them; **2 restaurants never appear in any
training example**, so their item embeddings also stay untrained. The other
20 users are cold-start users with no training rows at all. E1c is marked
`eligible_for_selection: false` in code and was never allowed to win.

---

## 4. Validation results

Selection rule applied *before* any test scoring: highest validation NDCG@5
among eligible variants, AUC secondary. Early stopping uses validation AUC
with patience 10 (unchanged from Phase 6).

| Variant | Best epoch (AUC) | NDCG peak epoch | Epochs run | Train loss @best | Val loss | Val AUC | Val NDCG@5 | Val HR@5 | Val MRR | Eligible |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|
| E1a_binary | 9 | 7 | 19 | 0.3697 | 0.2217 | 0.5664 | 0.2700 | 0.4615 | 0.2077 | yes |
| E1b_k0 | 9 | 7 | 19 | 0.3697 | 0.2217 | 0.5664 | 0.2700 | 0.4615 | 0.2077 | yes |
| E1b_k1 | 29 | 21 | 39 | 0.3530 | 0.1790 | 0.5810 | 0.2566 | 0.4615 | 0.1910 | yes |
| E1b_k2 | 21 | 25 | 31 | 0.4085 | 0.2076 | 0.5826 | 0.2740 | 0.3846 | 0.2372 | yes |
| **E1b_k4** | **28** | 22 | 38 | 0.4282 | 0.2403 | 0.5819 | **0.2753** | 0.4615 | 0.2141 | yes |
| E1c_strong_only | 57 | 61 | 67 | 0.2876 | 0.1910 | 0.5648 | 0.3315 | 0.5385 | 0.2654 | **no** |

Verified facts:

- E1a and E1b-k0 reproduce **identical** validation metrics (including AUC,
  NDCG@5, HR@5, MRR and loss) — the k=0 control behaves exactly like the
  binary baseline.
- All weighted variants improved validation AUC (0.5810–0.5826 vs 0.5664),
  but NDCG@5 — the primary metric — changed only marginally: k1 was worse
  (0.2566), k2 +0.0040, k4 +0.0053.
- Paired bootstrap CIs on validation NDCG@5 versus E1a (13 strong users,
  2,000 resamples) **all include zero**:
  k1 [-0.0960, 0.0725], k2 [-0.1096, 0.1189], k4 [-0.0839, 0.0893].
  The apparent validation gains are therefore **not statistically credible**.
- E1c had the highest raw validation NDCG@5 (0.3315, +0.0615 vs control) but
  its CI [-0.1044, 0.2345] also includes zero, and it is disqualified by the
  untrained-embedding/coverage problem documented in §3.

**Selected checkpoint:** `models/phase_6_1/e1/e1_selected.pt` (E1b_k4),
retrained on all 239 training rows for the validation-selected 28 epochs:
2,133 examples (237 positives, 71 strong, 1,896 negatives), 80 users, 50
restaurants, final training loss 0.4013.

---

## 5. Final test results (one evaluation)

The `evaluate` command scored **only** the selected checkpoint on the
untouched test set. It produced 17 eligible users, 21 strong test pairs,
17 active strong pairs, zero train/test pair overlap and zero temporal
violations. Relevance threshold `>= 4`, K = 5, candidate universe = active
minus positive training history.

| Metric | E1_Selected (measured now) |
|---|---:|
| Precision@5 | 0.0235 |
| Recall@5 | 0.1176 |
| HitRate@5 | 0.1176 |
| NDCG@5 | **0.0599** |
| MRR@5 | 0.0412 |
| Catalog coverage | 7/42 = **0.1667** |
| Unique recommended items | 7 |
| NDCG@5 bootstrap 95% CI | [0.0000, 0.1485] |

Hits: U056 → R029 at rank 5 (NDCG 0.3869) and U099 → R009 at rank 2
(NDCG 0.6309). The other 15 users scored 0.0000.

### Paired bootstrap comparisons (NDCG@5, 17 users)

| Comparison | Mean difference | 95% CI | Includes zero |
|---|---:|---|:---:|
| E1 vs Item-Based CF | -0.0067 | [-0.1331, 0.1197] | yes |
| E1 vs Hybrid | -0.0026 | [-0.1249, 0.1197] | yes |
| E1 vs Advanced | +0.0144 | [-0.0910, 0.1197] | yes |
| E1 vs Phase 6 NCF | +0.0228 | [0.0000, 0.0683] | **yes** (lower bound rounds to 0) |

No comparison supports a statistically clear superiority claim.

---

## 6. Comparison with existing Phase 6 and Phase 5 baselines

Baseline numbers are read from the existing executed artifacts
(`outputs/deep_learning/evaluation_results.csv`, `per_user_recommendations.csv`,
`datasets/processed/ranking_model_evaluation.csv`); no baseline model was
re-trained or re-evaluated.

| Model | Source | NDCG@5 | MRR@5 | Coverage | Unique items |
|---|---|---:|---:|---:|---:|
| Item-Based CF | Phase 6 | 0.0665 | 0.0490 | 0.7857 | 33 |
| Hybrid | Phase 6 / Phase 5 | 0.0624 | 0.0441 | 0.8333 | 35 |
| **E1_Selected (k=4)** | **this experiment** | **0.0599** | 0.0412 | 0.1667 | 7 |
| Advanced | Phase 6 / Phase 5 | 0.0455 | 0.0235 | 0.5952 | 25 |
| Phase 6 NCF (C6) | Phase 6 | 0.0371 | 0.0294 | 0.1905 | 8 |
| Contextual | Phase 5 only | 0.0228 | n/a¹ | 0.7857 | 33 |

¹ Phase 5 stored aggregate Contextual metrics but no per-user Contextual
ranking file, so MRR is not derivable; the empty field in `test_results.csv`
is intentional, not a model output.

**Measured:** E1 improves NDCG@5 over the old NCF (+0.0228) and Advanced
(+0.0144) but remains below Item-Based CF and Hybrid, and its coverage
(7/42) is slightly worse than the old NCF (8/42) and far below the hybrid
baselines. All comparisons are within bootstrap noise.

---

## 7. Coverage and cold-start observations

- E1's final retrain covers all 80 warm users and all 50 restaurants in its
  training examples; no item and no warm user has an untrained embedding.
- The same 20 users with no training rows remain cold-start users. E1 does
  not change `ml/deep_learning/inference.py`; `ColdStartUserError` behaviour
  and explicit unknown/inactive/seen-item errors are untouched.
- E1c, by contrast, leaves 38 warm users and 2 restaurants without any
  training example in the fit partition. This is why it was excluded even
  though it had the highest raw validation NDCG@5.
- Catalog coverage for E1 is 7 active restaurants (R006, R009, R014, R016,
  R027, R029, R048) out of 42. This is a **measured** narrow-coverage result;
  the explanation (continued popularity dominance) remains a **hypothesis** —
  no popularity-correlation diagnostic was recomputed for the E1 checkpoint.

---

## 8. Statistical limitations

1. Only **17 evaluated users**, each with exactly one active strong test item;
   E1 produced 2 hits total. Per-user NDCG values are mostly zero, so paired
   bootstrap resampling frequently produces all-zero differences.
2. Validation uses 52 active positive labels and only **13 strong users**;
   validation NDCG CIs are very wide.
3. k was tuned on validation NDCG@5, but the k4 advantage (+0.0053) is far
   smaller than its CI half-width (~0.087) — it should be treated as noise,
   not evidence that k=4 is optimal.
4. The E1 vs Phase 6 NCF CI lower bound is exactly 0.0000 after rounding to
   four decimals; by the pre-declared rule (CI must not include zero) this is
   **not** a credible improvement.
5. The test set was scored once for the selected checkpoint only. No other
   experimental checkpoint was evaluated on test data, and test results were
   not used to choose k.
6. Aggregated `interaction_weight >= 4` is still a proxy for strong interest
   (sum of action weights: view 1, click 2, favorite 4, booking 5), not a
   guaranteed favourite or booking.

---

## 9. Did weighted labels improve personalization?

**Measured:** E1 (k=4) achieved higher validation AUC (0.5819 vs 0.5664) and
marginally higher validation NDCG@5 (0.2753 vs 0.2700), and higher test
NDCG@5 than the old NCF (0.0599 vs 0.0371) and Advanced (0.0455). It hit one
additional test user (U056) while retaining U099.

**Not supported:** the improvement is not statistically credible on either
validation or test; coverage did not improve (7 vs 8 items); E1 remains below
Item-Based CF and Hybrid. Therefore the honest conclusion is: **weighted
positive labels produced a small point-estimate improvement but no credible
evidence of better personalization.** It should not replace the Phase 6
checkpoint on this evidence.

---

## 10. Transparency note on executed commands

The first `evaluate` invocation scored the selected checkpoint once and wrote
`test_results.csv` and `per_user_recommendations.csv`, then failed while
computing paired CIs because baseline per-user NDCG arrays still contained
all 5 rank rows per user. This was fixed by deduplicating to one row per user.
Because test results already existed, the one-evaluation guard blocked a
second scoring run. The added `finalize` command completed
`paired_comparisons.csv` and updated `selection.json` from the **saved**
outputs without re-scoring the test set. No experimental checkpoint was
scored on test data more than once.

Implementation bugs found and fixed during this experiment: (a) 4-tensor
weighted datasets were initially passed to the plain BCE training loop —
fixed with `build_dataset_for_spec`; (b) optimizer and loss arguments were
swapped in two `train_one_epoch` calls — fixed; (c) the per-user baseline
aggregation bug above — fixed. All final results come from clean runs after
these fixes.

---

## 11. Recommendation for the next experiment

Recommend **E4 — Hybrid score fusion** next, not E2 or E3.

Rationale (measured): E1's best variant is still below Item-Based CF and
Hybrid on NDCG@5 and has 7/42 coverage versus 33/42 and 35/42. The strongest
measured signals in this project come from the metadata/popularity-based
baselines, so a validation-tuned fusion of NCF scores with Hybrid or Item CF
scores is the most likely way to raise ranking quality without adding more
parameters to a 237-positive dataset.

Rationale (hypothesis, untested): E2 (bias terms/regularisation) could reduce
the popularity dominance diagnosed in the audit, and E3 (negative sampling)
could reduce false negatives, but neither has been shown to beat the baselines
here and both add modelling risk. E4 reuses already-executed score tables and
keeps the same evaluation protocol. Gate E4 on validation-only α selection
and a paired CI versus Hybrid, exactly as specified in the Phase 6.1 audit.

**Do not adopt E1 as a production replacement.** Keep
`models/deep_learning/ncf_best.pt` and all Phase 5 models unchanged.

---

## Verification summary

- **Tests:** 62 passed (`tests.test_e1` 15, `tests.test_ncf` 29,
  `tests.test_ranking_metrics` 18).
- **Protected artifacts:** 26 files hash-checked before and after; 0 changed.
- **Test-data guard:** source inspection test confirms `build_e1_examples`,
  `run_e1_configuration`, `retrain_selected` and `main_train` contain no
  test-file reference.
- **No NaN/Inf:** all E1 training/validation/per-user CSVs contain no missing
  values; the only empty field is the intentionally unavailable Contextual
  MRR in `test_results.csv`.
- **Reproducibility:** seed 42 fixed; k=0 equivalence, identical negatives
  across k, and repeated-run training equality covered by unit tests.
