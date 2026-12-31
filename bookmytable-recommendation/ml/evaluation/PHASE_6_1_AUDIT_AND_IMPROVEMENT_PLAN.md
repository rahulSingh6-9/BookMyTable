# Phase 6.1 — Deep Learning Recommendation Model Audit & Improvement Plan

**Project:** BookMyTable Recommendation
**Date:** 2026-11-25
**Role:** Senior ML engineer audit — recommender systems / NCF / PyTorch
**Status:** Audit and plan only. **No source file, dataset, checkpoint, dependency, or application code was modified. No model was trained. No experiment was run.**
**Scope:** Read-only inspection of Phases 1–6, diagnosis of NCF performance, ranked improvement strategies, and a controlled experiment matrix for later approval.

All findings below were verified against the actual files and data in
`C:\Users\rahul\OneDrive\Desktop\PROJECTS\bookmytable-recommendation`. Read-only
diagnostic computations used the existing checkpoint for scoring only; they did
not write to the project. Figures quoted as "executed" come from the existing
Phase 5/6 artifacts or from those read-only computations.

---

## 1. Executive summary

Phase 6 produced a technically clean NeuMF implementation: train-only data path,
leave-latest-out validation, controlled negative sampling, six-config validation
grid, early stopping, final retrain, checkpointing, typed inference errors, and
29 passing unit tests. The Phase 5 reproduction assertion passes. **No verified
software bug remains in the current Phase 6 code** (three earlier issues —
`TorchVersion` checkpoint serialization, the Advanced/contextual score-column
mismatch, and validation numerical stability — were fixed during Phase 6 and
documented in `PHASE_6_GUIDE.md`).

The problem is **modelling**, not correctness. The current NCF behaves largely
as a **popularity ranker**:

- The mean NCF score per restaurant correlates **0.846** with its number of
  positive training interactions (read-only scoring of the existing checkpoint).
- NCF's top-5 for the 17 evaluated users overlaps **3.65 of 5** on average with
  a trivial ranking by training popularity.
- Between-item score variation (std 0.0189) is about **1.8×** between-user
  variation (std 0.0104).
- Only **8 of 42** active restaurants ever appear in NCF top-5 lists
  (coverage 19.05%), versus 33–35 for the CF/hybrid baselines.

Root contributors, in evidence order:

1. **Verified design mismatch:** training labels are `weight > 0` (237 rows,
   of which 166 = 70% are weak weight 1–3), while evaluation relevance is
   `weight >= 4`. The model optimises "any positive interaction", not the
   target it is tested on.
2. **Verified data sparsity:** median user has 3 positive training items;
   early stopping selects at epoch 9; the model has 5,209 parameters for 237
   positives.
3. **Verified near-chance discrimination:** validation AUC 0.5664 has a
   bootstrap 95% CI of **[0.4794, 0.6500]**, which includes 0.5. C6's win over
   the other five configs (0.5087–0.5210) may be selection noise.
4. **Verified evaluation fragility:** 17 users, exactly **one** active strong
   test item each, and only **three hits total** across all four models; every
   paired CI involving NCF spans zero.
5. **Hypothesis (well supported, not proven causal):** uniform negatives plus
   no false-negative protection teach the model to push down unobserved items
   that may be relevant, reinforcing popularity bias.

**Top three improvements** (ranked in §7):
1. Label strategy ablation — weighted positives rather than a blanket
   threshold change (`E1`).
2. Explicit user/item bias terms plus stronger regularisation and negative-
   sampling ablation (`E2`, `E3`).
3. Validation-tuned fusion or reranking of NCF with the already-stronger
   Hybrid/Item-Based scores (`E4`, `E5`).

**Recommended first experiment: `E1`**, a controlled label-strategy ablation
(current binary control vs weighted positives vs strong-only diagnostic) under
the unchanged 17-user evaluation protocol. It is the cheapest direct test of
the only *verified* objective/evaluation mismatch, and it does not assume that
changing the threshold will help.

**Final recommendation:** keep all existing models and checkpoints as
baselines; do not deploy NCF; approve `E1` first and gate any further work on
its result.

---

## 2. Verified project architecture

### 2.1 Directory layout (inspected)

```
app/main.py                         (empty — no serving code to change)
datasets/raw/                       users.csv, restaurants.csv, interactions.csv
datasets/processed/                 14 CSVs (schemas below)
ml/data/generate_dataset.py         Phase 1 raw generation
ml/preprocessing/clean_data.py      Phase 1 cleaning
ml/preprocessing/prepare_interactions.py  action -> weight mapping
ml/evaluation/split_data.py         temporal train/test split
ml/features/                        content + interaction + ranking features
ml/models/                          content_based, item/user CF, MF, hybrid, advanced
ml/evaluation/ranking_utils.py      shared protocol, metrics, bootstrap, checks
ml/evaluation/optimize_ranking_weights.py, evaluate_ranking_models.py, ...
ml/evaluation/PHASE_5_EVALUATION_REPORT.md
ml/deep_learning/                   Phase 6 (8 files, listed below)
models/deep_learning/               2 production checkpoints + 2 metadata + smoke/
outputs/deep_learning/              6 CSV reports + smoke/
tests/test_ranking_metrics.py       Phase 5 metric tests
tests/test_ncf.py                   Phase 6 tests (29)
PHASE_6_GUIDE.md                    Phase 6 theory/results/limitations
```

### 2.2 Phase 6 code map (line references verified)

| File | Key locations | Verified responsibility |
|---|---|---|
| `ml/deep_learning/config.py` | paths 25–49; constants `K=5`, `RELEVANCE_THRESHOLD=4`, seed 42 at 58–60; `NCFConfig` 68–131; grid `C1`–`C6` 133–155; `seed_everything` 162; `select_device` 173; `sha256_file` 206 | Config only; no data read at import. `TEST_PATH` exists at line 32 but **is not used by any training module**. |
| `ml/deep_learning/dataset.py` | `IDMapper` 57–143; `from_dataframes` 102–115 (all 100 users / 50 restaurants); `load_training_only_data` 173–247; `get_active_restaurant_ids` 249–263; `split_train_validation` 266–322; `NCFDataset` 324–381 | Train-only loading; sorted ID→index mapping; leave-latest-out split for users with ≥2 rows. |
| `ml/deep_learning/negative_sampling.py` | `build_negative_pools` 25–56; `sample_training_examples` 72–183; `build_validation_universes` 186–257 | Pools = active restaurants minus the user's **entire** training history; uniform without-replacement sampling; validation candidate lists. |
| `ml/deep_learning/ncf_model.py` | `NCFModel` 27–143; embeddings 47–62; MLP 64–75; fusion 77–78; `forward` 101–124; `predict_proba` 126–136; checkpoint helpers 162–263 | NeuMF GMF + MLP; returns logits; sigmoid only for inference; `torch.load(weights_only=True)`. |
| `ml/deep_learning/train_ncf.py` | `ValidationEvaluator` 87–276; AUC logic 208–215; strong-only ranking 217–245; `train_one_epoch` 283–324; `run_configuration` 326–463 (early stop on AUC at 385–397); metadata 470–544; `main` 586+ | Grid, early stopping, final retrain, checkpoints and CSVs. |
| `ml/deep_learning/evaluate_ncf.py` | train-only Item CF 104–159; `score_item_cf` 162–206; `score_ncf` 213–256; Phase 5 assertion 263–333; `main` 357+ | Shared-protocol evaluation; refuses to write if Hybrid/Advanced differ from Phase 5. |
| `ml/deep_learning/inference.py` | errors 49–76; `NCFRecommender` 81+; cold-start guard 178–192; candidate resolution 194–236 (active filter 223–226, seen filter 228–232); batched scoring 242–278; `score` 280–334; `recommend` 336+ | Checkpoint-backed serving; explicit typed failures; sigmoid-score ranking. |
| `ml/deep_learning/__init__.py` | — | Package marker. |

### 2.3 Data flow (verified)

```
users.csv / restaurants.csv / train_interactions.csv
   -> IDMapper (100 users, 50 restaurants, 8 inactive kept in vocabulary)
   -> split_train_validation: 174 fit / 65 validation
   -> fit positives (173) + 8 negatives each = 1,557 grid examples
   -> ValidationEvaluator: 52 active positive labels (AUC), 13 strong (NDCG@5)
   -> 6-config grid -> C6 selected -> retrain on all 239 rows
   -> 2,133 examples (237 + 1,896) -> 9 epochs -> ncf_best.pt

test_interactions.csv -> evaluate_ncf.py ground truth ONLY
   -> 21 strong test rows -> 17 active strong users -> 4-model comparison
```

### 2.4 Checkpoints / reports (verified)

- `models/deep_learning/ncf_best.pt`, `ncf_best_metadata.json`: config C6,
  5,209 params, 9 epochs, trained on all training rows, final loss 0.327542,
  `train_csv_sha256 = 923f957a…5deadf1dca`, validation AUC 0.566356.
- `ncf_validation_best.pt` + metadata: fit-only audit checkpoint.
- `outputs/deep_learning/hyperparameter_search.csv`: 6 rows.
- `outputs/deep_learning/training_history.csv`: 120 rows; no NaN.
- `outputs/deep_learning/final_training_history.csv`: 9 rows; no NaN.
- `outputs/deep_learning/evaluation_results.csv`: 4 model rows.
- `outputs/deep_learning/paired_comparisons.csv`: 6 rows.
- `outputs/deep_learning/per_user_recommendations.csv`: 340 rows = 17×4×5.
- Smoke artifacts retained under `models/deep_learning/smoke/` and
  `outputs/deep_learning/smoke/`; not used as production models.

### 2.5 Existing reports consulted

- `PHASE_6_GUIDE.md` — Phase 6 theory, results, inference examples, limitations.
- `ml/evaluation/PHASE_5_EVALUATION_REPORT.md` — §1 (root cause), §2.3
  (threshold must stay 4), §3.5 (17-user inclusion), §3.6 (leakage controls),
  §6.5 (validation-selected weights scored 0 on test and were **not adopted**).
  Important precedent: Phase 5 already demonstrated that a validation gain did
  not transfer to test; Phase 6.1 must not repeat that mistake.

---

## 3. Dataset and interaction analysis

### 3.1 Schemas (verified)

| File | Columns | Rows |
|---|---|---:|
| `users.csv` | `user_id, city, preferred_cuisine, min_budget, max_budget` | 100 |
| `restaurants.csv` | `restaurant_id, name, city, cuisine, avg_cost_for_two, rating, is_active` | 50 |
| `train_interactions.csv` | `user_id, restaurant_id, timestamp, interaction_weight` | 239 |
| `test_interactions.csv` | same | 80 |
| `restaurant_features.csv` | one-hot city/cuisine + cost/rating/active | 50 |
| `restaurant_ranking_features.csv` | + counts, average party size, recency, popularity | 50 |

### 3.2 Weight semantics (verified, not assumption)

`ml/preprocessing/prepare_interactions.py:14–29` maps `view=1, click=2,
favorite=4, booking=5`, sets cancelled bookings to 0. `ml/evaluation/split_data.py:22–25`
then aggregates with `interaction_weight = sum(weight)` and `timestamp = max`,
keeping the latest restaurant per user as test. Therefore a weight ≥ 4 is a
**proxy** for strong interest (one favorite/booking, or several weaker actions);
it is not guaranteed to be a favourite or a confirmed booking.

| Weight | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Train | 2 | 89 | 74 | 3 | 45 | 23 | 1 | 1 | 1 |
| Test | 0 | 29 | 28 | 2 | 13 | 6 | 1 | 0 | 1 |

Training: 237 positives, of which **166 (70.0%) are weight 1–3** and 71 are
≥4. Test: 80 positives, 21 ≥4, 17 active ≥4. The label/relevance mismatch is
therefore verified and large.

### 3.3 Split and sparsity (verified)

- 100 users, 80 with training rows, **20 cold-start users**; 15 users have
  exactly one training row.
- `split_train_validation` (dataset.py:266–322) produces 174 fit / 65
  validation rows; 52 active positive validation labels; 13 strong validation
  users. No user has more than one strong validation row; no validation
  positive of a user appears as a "negative" candidate in that user's other
  universes (verified count = 0), so the validation AUC is not contaminated by
  cross-row leakage.
- Positive history per user: median 3, mean 2.96, max 10.
- All 50 restaurants have ≥1 positive training row; 27 have ≥5. Top items:
  R016 (11), R048 (10), R009 (9), R006 (9), R014 (8).
- 8 inactive restaurants (`R001,R002,R003,R007,R020,R031,R044,R050`) hold
  **42 training rows** and 14 test rows. Four strong test rows are on inactive
  items and are excluded from evaluation (Phase 5 report §3.5).

### 3.4 Test evaluation set (verified)

- 17 eligible users, each with **exactly one** active strong test item; no user
  has two. Their relevant items: R019, R034, R021, R018, R033, R040, R021,
  R013, R030, R033, R046, R029, R005, R042, R023, R022, R009.
- Candidate pool sizes 38–41 (mean 39.82); all 17 relevant items are reachable;
  no other positive test item of the same user is inside the candidate pool
  (verified count 0), so weak test positives do not act as false negatives in
  the ranking metric.
- Only **three top-5 hits total** across four models × 17 users: U038/R021,
  U083/R005, U099/R009. The remaining 14 users score 0.0000 for every model.

### 3.5 Read-only scoring diagnostics on the existing checkpoint

Computed by loading `ncf_best.pt` with `weights_only=True` and scoring the
shared candidate universes (no writes, no training):

| Diagnostic | Value | Interpretation |
|---|---:|---|
| Correlation: mean NCF score per item vs positive train count | **0.846** | Scores track popularity strongly |
| NCF top-5 overlap with pure popularity top-5 | **3.65 / 5** | Almost a popularity ranker |
| Std of item mean scores | 0.0189 | Item effect dominates |
| Std of user mean scores | 0.0104 | ~1.8× smaller than item effect |
| Score range over all scored pairs | 0.0628–0.1959 | Low confidence / compressed scores |
| NCF top-5 union across 17 users | 8 items | Matches coverage 8/42 = 19.05% |
| Validation AUC 95% CI (52 labels, C6 fit-only checkpoint) | [0.4794, 0.6500] | Includes chance |
| Validation NDCG@5 95% CI (13 strong users) | [0.1114, 0.4628] | Very wide |

These are **diagnostic evidence**, not a new experiment and not a claim that
popularity is the only factor.

---

## 4. NCF architecture explanation (verified implementation)

`ml/deep_learning/ncf_model.py:27–143`:

- Four embedding tables (`gmf_user`, `gmf_item`, `mlp_user`, `mlp_item`),
  initialised `N(0, 0.01)` (lines 47–62, 85–91).
- GMF branch: element-wise product `p_u ⊙ q_i` (line 115).
- MLP branch: concatenated embeddings → `Linear(32) → ReLU → Dropout(0.2)
  → Linear(16) → ReLU → Dropout(0.2)` (lines 64–75, 117–120).
- Fusion: concat of GMF (8) + MLP output (16) → one logit (lines 77–78,
  122–124); sigmoid applied only in `predict_proba` (126–136).
- Loss: `BCEWithLogitsLoss` (`train_ncf.py:361`); Adam lr 1e-3, weight decay
  1e-5 (356–360); gradient clip 1.0 (`train_one_epoch`, 283–324).
- Selected config C6 (`config.py:154`): 8 negatives per positive, 5,209
  parameters, early stop at epoch 9 on validation AUC (385–397).
- Inference (`inference.py:178–334`): rejects unknown/cold users, unknown/
  inactive restaurants, and explicitly requested seen items; scores all
  active-minus-positive-history candidates and sorts by score then ID.

**Consistency check:** training and inference use the same sigmoid-monotone
score, so ranking order is consistent. The *objectives* are not identical: BCE
is pointwise on sampled pairs, while evaluation is top-5 NDCG on a full
candidate list; a better BCE optimiser is not guaranteed to be a better ranker.

---

## 5. Performance diagnosis

For each issue: **Evidence** (verified from code/data), **Root cause /
plausible explanation**, **Expected impact**, **Recommended experiment**,
**Success measure**. Items marked *Verified design issue* are facts about the
current system; items marked *Hypothesis* are unproven explanations.

### 5.1 Low recommendation coverage (19.05%)

- **Evidence:** `per_user_recommendations.csv` — NCF shows 8 unique restaurants
  vs Item CF 33, Hybrid 35, Advanced 25. Score diagnostics above: corr 0.846
  with popularity, 3.65/5 overlap with popularity ranking, item-effect std
  > user-effect std.
- **Root cause (verified design issue + supported hypothesis):** pointwise BCE
  over sparse positives with uniform negatives learns a strong global item
  prior. With no content features, the model cannot differentiate contexts, so
  the same few high-prior items win for nearly every user. There is no
  diversity or coverage term in the objective.
- **Expected impact:** even a correct hit must come from a narrow 8-item pool;
  maximum achievable coverage with the current ranker is low, and user
  experience is repetitive.
- **Recommended experiment:** `E2` (bias + regularisation), `E3` (negative
  sampling), `E4` (hybrid fusion).
- **Success measure:** recommendation coverage > 0.1905 with NDCG@5 not
  degraded; reduced item/user score-variance ratio and popularity correlation.

### 5.2 Low NDCG@5 versus Hybrid and Item-Based CF

- **Evidence:** NDCG@5 0.0371 vs 0.0665 / 0.0624 / 0.0455; NCF hit 1 of 3,
  missed U038/R021 and U083/R005; all paired CIs involving NCF include zero.
- **Root cause (verified design issue + hypotheses):** (a) 70% of training
  positives are weak while test relevance is strong; (b) median 3 items per
  user creates very weak user embeddings; (c) content/hybrid baselines exploit
  cuisine, rating and popularity signals NCF never sees; (d) pointwise BCE does
  not optimise top-5 ordering.
- **Expected impact:** NCF cannot be expected to beat metadata-rich models on
  this dataset without metadata or label alignment.
- **Recommended experiment:** `E1`, `E4`, `E5`, `E6`.
- **Success measure:** NDCG@5 improvement with paired bootstrap CI lower bound
  > 0 vs current NCF, plus HR@5/MRR@5 and coverage reported together.

### 5.3 Low validation AUC (0.5664)

- **Evidence:** AUC is a mean of 52 per-user one-vs-rest comparisons
  (`train_ncf.py:208–215`); bootstrap CI [0.4794, 0.6500] includes 0.5. The six
  configs span only 0.5087–0.5664; C6's margin over C3 is 0.045.
- **Root cause (verified fact + hypothesis):** the signal is genuinely weak at
  this sample size; the selection margin may be noise. NDCG@5 for C6 peaked at
  epoch 6–7 (0.2840) while AUC peaked at epoch 9 (0.2700 NDCG), showing metric
  disagreement within one run.
- **Expected impact:** model selection may be unstable; a different seed could
  select a different config.
- **Recommended experiment:** `E9` (seed replication + bootstrap AUC per
  config), then `E2` (regularisation).
- **Success measure:** AUC CI lower bound > 0.5 across ≥2 seeds, or at minimum
  a stable ranking of configs across seeds; do not select on AUC alone.

### 5.4 Training label vs evaluation relevance mismatch

- **Evidence:** `negative_sampling.py:90–92` uses `weight > 0`;
  `config.py:59` and `ranking_utils.py:176–251` use `>= 4`; train composition
  166 weak / 71 strong; weight is a summed action score
  (`prepare_interactions.py:14–29`, `split_data.py:22–25`).
- **Root cause (verified design issue):** the objective rewards weak actions
  equally to strong ones; a weight-2 item can be ranked above a strong test
  item and still be a "correct" training prediction.
- **Expected impact:** systematic target bias, plausibly the largest single
  contributor to low test NDCG.
- **Recommended experiment:** `E1` — binary control vs weighted positives vs
  strong-only **diagnostic**. Do **not** change the evaluation threshold; a
  separate `weight >= 3` diagnostic may be reported but never used for model
  selection (Phase 5 report §2.3).
- **Success measure:** same 17-user, threshold-4 NDCG@5 improves; weighted
  variant must not lose the 38 warm users that strong-only would orphan.

### 5.5 Negative sampling and false-negative risk

- **Evidence:** `build_negative_pools` (25–56) draws uniformly from 42 active
  restaurants minus the user's full training history; `sample_training_examples`
  (72–183) fixes 8 per positive with seed 42; the test file is never read, so
  held-out test items can be sampled as negatives. Verified: validation items
  are **not** sampled as negatives for grid runs because the pool uses all
  training history — so no validation contamination.
- **Root cause (hypothesis):** uniform negatives are easy negatives; the model
  learns "popular/not popular" rather than preference. Some sampled negatives
  are genuinely liked but unobserved (false negatives), pushing down exactly
  the items the test set rewards.
- **Expected impact:** suppresses recall/NDCG; reinforces popularity bias;
  hard-negative variants could help but could also amplify false negatives.
- **Recommended experiment:** `E3` — uniform control vs popularity-aware
  negative weights vs false-negative-protected weights vs model-generated hard
  negatives (fit-only, no test access).
- **Success measure:** validation AUC CI, test NDCG@5/HR@5, coverage; hard
  negatives must be audited for sampled items that are positives in training.

### 5.6 Inactive restaurants in the embedding vocabulary

- **Evidence:** `IDMapper.from_dataframes` (`dataset.py:102–115`) maps all 50;
  `ncf_model.py:47–62` allocates embeddings for all 50; 42 training rows target
  the 8 inactive IDs. `inference.py:223–226` rejects them; evaluation uses
  `active_ids` only.
- **Root cause (verified design choice):** inactive items receive gradients
  but can never be served. Removing them would also remove 42 learning signals
  (e.g. R031 and R050 each have 7 positives).
- **Expected impact:** small capacity waste; unlikely to be a major NDCG cause.
- **Recommended experiment:** `E7` (exclude inactive from training vocabulary)
  as a low-priority ablation.
- **Success measure:** validation/test NDCG unchanged or better; no drop in
  active-item embedding quality.

### 5.7 Cold-start user handling

- **Evidence:** 20 users have no training rows; `inference.py:186–190` raises
  `ColdStartUserError`; `evaluate_ncf.py:172–173` gives Item CF zero scores for
  unseen users; Hybrid/content models can serve them from metadata.
- **Root cause (verified design choice):** ID-only embeddings have no vector
  for an unseen user; the explicit error is correct behaviour, not a bug.
- **Expected impact:** NCF covers 80/100 users; no effect on the 17 warm
  evaluated users, but a production gap.
- **Recommended experiment:** `E8` content-based fallback for cold users
  (routing only; no retraining needed).
- **Success measure:** fraction of all users served increases; warm-user NCF
  metrics unchanged; fallback never silently returns invalid items.

### 5.8 Meaningful preferences vs memorisation

- **Evidence:** popularity correlation 0.846; 3.65/5 overlap with popularity
  top-5; item-effect std 0.0189 vs user-effect 0.0104; only 237 positives for
  5,209 parameters; AUC CI includes chance.
- **Root cause (hypothesis, strongly supported):** the model memorises global
  item priors instead of learning user-specific preference structure. It is
  not *pure* popularity (1.35/5 of top-5 differs), but the user component is
  weak.
- **Expected impact:** poor personalisation and low coverage.
- **Recommended experiment:** `E2` (explicit bias terms to absorb popularity,
  freeing embeddings for preferences; stronger regularisation), `E6` (content
  features), `E9` (seed stability).
- **Success measure:** lower popularity correlation at equal or better NDCG;
  user-effect std approaches item-effect std; AUC CI excludes 0.5.

### 5.9 Consistency between training objective and inference scoring

- **Evidence:** `forward` returns logits (line 124), `predict_proba` applies
  sigmoid (134–136), `score_ncf` (`evaluate_ncf.py:241–246`) and
  `inference.py:266–269` use `predict_proba`; sort is score desc / ID asc in
  both. No verified scoring bug. Differences: training negatives exclude all
  history rows while inference excludes only positive history (weight-0 rows,
  n=2, are therefore recommendable but never trained as negatives); final
  retrain uses 2,133 examples ≈ 9 mini-batches/epoch vs 1,557 ≈ 7 during
  validation, so "9 epochs" is not the same number of updates.
- **Root cause (hypothesis):** pointwise BCE and full-list top-5 NDCG are
  different objectives; the final-retrain update-count shift is a minor
  uncontrolled variable.
- **Expected impact:** modest; mainly affects interpretation of "same epoch
  count" claims.
- **Recommended experiment:** `E2`/`E9` with explicit update-budget matching
  and, if desired, a BPR/listwise loss variant.
- **Success measure:** inference ranking order reproduces evaluation ranking
  order for identical inputs (unit test); validation NDCG stable across seeds.

### 5.10 Evaluation setup limitations

- **Evidence:** 17 users; one relevant item each; 3 hits total; 4 strong test
  rows on inactive items removed; 59 test users have no strong label; strict
  city+budget serving universe contains **0/17** relevant items
  (Phase 5 report §2.1). The shared evaluation universe (all active minus seen,
  38–41 items) is a **fairness device**, not the production candidate set.
  The "Item-Based CF" row in Phase 6 was newly refit from train positives
  (`evaluate_ncf.py:104–159`) — it is not the Phase 3 artifact and is not in
  `ranking_model_evaluation.csv`.
- **Root cause (verified design constraint):** the dataset is tiny and the
  labels were generated independently of the serving filters; offline NDCG has
  very high variance.
- **Expected impact:** all comparisons, including "Hybrid is best", are
  weakly powered; offline NDCG is not a production KPI estimate.
- **Recommended experiment:** `E9` (report CIs, seeds, strict-context
  diagnostic separately); always keep the same 17-user protocol for primary
  results.
- **Success measure:** conclusions require CI-based evidence, not point
  differences; every report states the 17-user limitation.

---

## 6. Verified issues versus hypotheses

| # | Finding | Status | Evidence |
|---:|---|---|---|
| 1 | No remaining software bug in Phase 6 training/eval/inference path | **Verified** | Source review; 29 tests pass; Phase 5 reproduction assertion passes; three earlier bugs fixed and documented in `PHASE_6_GUIDE.md` §9 |
| 2 | Training labels (`>0`) differ from test relevance (`>=4`); 70% of train positives are weak | **Verified design issue** | `negative_sampling.py:90–92`, `config.py:59`, weight distribution table §3.2 |
| 3 | NCF is dominated by item popularity | **Verified diagnostic** | corr 0.846; 3.65/5 popularity overlap; variance ratio 1.8× |
| 4 | Coverage 19.05% vs 59–83% for baselines | **Verified** | `evaluation_results.csv`, `per_user_recommendations.csv` |
| 5 | Validation AUC 0.5664 CI includes 0.5 | **Verified diagnostic** | Bootstrap of C6 fit-only per-user AUC (read-only) |
| 6 | 17 users, one relevant item each, 3 total hits | **Verified** | `build_ground_truth` output + per-user CSV |
| 7 | 8 inactive restaurants trained but never served; 20 cold users unsupported | **Verified design choice** | `dataset.py:102–115`, `inference.py:186–190,223–226` |
| 8 | Validation set not contaminated by negative sampling | **Verified** | Pool uses all train history; cross-row validation candidate check = 0 |
| 9 | False negatives from uniform sampling depress recall | **Hypothesis** | Test items can be negatives; no test leakage; causal effect not measured |
| 10 | Strong-only labels would improve test NDCG | **Hypothesis — do not assume** | Only 56 fit strong positives across 42 users; 38 warm users would have untrained embeddings |
| 11 | Hard negatives / content features / hybrid fusion would improve NDCG | **Hypothesis** | Plausible from literature and diagnostics; untested here |
| 12 | C6 beat other configs because of noise, not a real effect | **Hypothesis** | AUC CI includes 0.5; config margins small; no multi-seed replication |
| 13 | Popularity-aware negatives fix low coverage | **Hypothesis** | Item prior dominates; no experiment run |

---

## 7. Improvement strategies ranked by priority

Ranking criteria: feasibility on 239 rows, expected benefit against the verified
diagnostics, and consistency with the leakage-free protocol.

| Rank | Strategy | Feasibility | Expected benefit | Suitability for 239 rows | Verdict |
|---:|---|---|---|---|---|
| 1 | **A: weighted positive labels** (keep weak rows, upweight ≥4); strong-only as diagnostic | High — sample weights in `BCEWithLogitsLoss` | High — directly targets verified mismatch | High — preserves 237 positives and 80 users | **Do first** (`E1`) |
| 2 | **C: explicit bias terms + regularisation / smaller dims** | High — small `NCFModel` change | Medium–high — targets popularity memorisation | High | `E2` |
| 3 | **B: negative-sampling ablation** (popularity-aware, false-negative protection, hard negatives) | Medium | Medium — targets false negatives and easy negatives | Medium — hard negatives need staged training | `E3` |
| 4 | **D: hybrid fusion with existing Hybrid/Item-CF scores**, weight tuned on validation only | Medium–high — reuse `evaluate_ncf.py` tables | **High** — baselines already beat NCF | High — no extra data | `E4` |
| 5 | **D: neural reranking of a baseline shortlist** | Medium | Medium — may raise precision, may cut coverage | Medium | `E5` |
| 6 | **C: content-aware NCF** (cuisine/city/budget/rating/popularity features) | Medium — feature columns already exist | Medium–high — adds signals NCF lacks | Medium — more params on tiny data | `E6` |
| 7 | **Evaluation hardening**: seeds, AUC/NDCG CIs, strict-context diagnostic | High | Medium — prevents false conclusions | High | `E9` (run with every experiment) |
| 8 | **Cold-start fallback** (content model for 20 users) | High — routing only | Low for NDCG, medium for product | High | `E8` |
| 9 | **A/B strict threshold changes** (`>=3`, `>=2`) | High | **Low / risky** — Phase 5 showed threshold changes do not fix reachability | Low | Diagnostic only, never for selection |
| 10 | **C: remove inactive restaurants from training vocabulary** | High | Low — loses 42 signals | Low | `E7`, last |

**Strategy notes**

- **A. Interaction labels.** Binary (current) is safe but misaligned. Strong-only
  is the most direct alignment but leaves only 56 fit positives over 42 users;
  because `sample_training_examples` emits rows only for users with positives,
  38 otherwise-warm users would keep *untrained* embeddings while inference
  still serves them. Weighted positives (e.g. BCE sample weight `1 + k·1[w≥4]`,
  k tuned on validation) keep all users trainable and are the safer first test.
  Alternative thresholds must be training-label experiments only; evaluation
  stays at `>= 4`.
- **B. Negative sampling.** Uniform (current) is reproducible but easy and
  noisy. Popularity-aware weighting can reduce the item prior; false-negative
  protection (lower loss weight for unobserved negatives) is a cheap variant;
  hard negatives from the model's own top-ranked unseen items are the most
  promising but must be generated from fit data only and audited against all
  training positives.
- **C. Architecture.** The largest structural gap is the absence of explicit
  user/item bias; a bias term can absorb the popularity prior so embeddings
  can learn preference. Smaller dims, stronger dropout/weight decay, and
  update-budget matching are low-cost. Content-aware variants can use
  `users.csv` (`city`, `preferred_cuisine`, budgets) and
  `restaurant_ranking_features.csv` (rebuilt from train only for validation).
  Pairwise BPR or listwise losses are an optional later step.
- **D. Hybrid learning.** NCF + Hybrid score fusion with a validation-tuned
  weight, or NCF reranking of a Hybrid/Item-CF shortlist, leverages signals
  that already outperform NCF. The main risk is that fusion collapses to the
  baseline (weight → 0) or that reranking changes the candidate universe and
  breaks the shared-protocol comparison; both must be reported transparently.

---

## 8. Controlled experiment matrix

**Non-negotiable protocol for every experiment:** same 17 test users from
`build_ground_truth(threshold=4, active_only=True)`; same candidate universe
`build_candidate_universe` (active minus positive train history); same
seen-item exclusion; relevance `>= 4` (unless a separately labelled diagnostic
is explicitly reported and never used for selection); K = 5; metrics
Precision@5, Recall@5, HitRate@5, NDCG@5, MRR@5, recommendation coverage,
validation AUC, train/validation loss; paired bootstrap 95% CIs (2,000 resamples,
seed 42) against the current NCF and the relevant baseline. **Never select a
model by training loss or validation AUC alone**; select on validation
NDCG@5/AUC jointly, then evaluate once on test.

| ID | Hypothesis | Source files affected (future only) | Data required | Model / training change | Hyperparameters | Evaluation | Expected risks |
|---|---|---|---|---|---|---|---|
| **E1** | Upweighting strong positives (or training on strong only) improves top-5 ranking under the unchanged test threshold | New `experiments/label_strategy.py`; `negative_sampling.py` sample weighting hook; `train_ncf.py` loss call | Train only; Phase 5/6 artifacts | E1a binary control (existing); E1b weighted BCE `1+k·1[w≥4]`; E1c strong-only diagnostic | k ∈ {0,1,2,4}; C6 architecture fixed; seed 42; negative ratio 8; epochs from validation | 17-user shared protocol; all metrics + paired CI; also validation AUC/NDCG CI | E1c leaves 38 users with untrained embeddings; weighting may overfit 71 strong rows; no threshold change allowed |
| **E2** | Explicit bias terms + regularisation reduce popularity memorisation and raise NDCG/coverage | `ncf_model.py` (`forward`, init), `config.py` grid | Train only | Add `user_bias`, `item_bias`, global bias; optional smaller dims | dims (4,8,16), dropout 0.2–0.4, weight decay 1e-5–1e-2, patience 10 | Shared protocol; report popularity correlation and item/user variance ratio before and after | Bias may simply amplify popularity; more grid cells increase selection noise |
| **E3** | Negative sampling design drives false negatives and low recall | `negative_sampling.py`, `train_ncf.py` | Train only; fit-only model for hard negatives | E3a uniform (control); E3b popularity-weighted negative loss; E3c false-negative-protected weights; E3d staged hard negatives | negative ratio 2/4/8; hard-negative top-M ∈ {5,10}; staged epochs | Shared protocol; audit any sampled negative that is a train positive | Hard negatives may be true positives; staged training adds complexity and seed sensitivity |
| **E4** | NCF scores fused with Hybrid/Item-CF scores outperform either alone | New `experiments/hybrid_fusion.py`; reuse `evaluate_ncf.py` score tables | Train + saved ranking features; validation strong users (13) | Learn fusion weight α on validation only: `s = α·ncf_prob + (1−α)·baseline_score` (normalised ranks) | α grid 0…1 step 0.1; baseline ∈ {Hybrid, Item CF} | Shared protocol for final test; compare to Hybrid baseline with paired CI | Validation has 13 users → α unstable; may collapse to baseline; normalisation must be identical across models |
| **E5** | NCF reranking a strong baseline shortlist improves precision without losing too much coverage | `evaluate_ncf.py` (new candidate-set mode) | Same as E4 | Shortlist top-20 by Hybrid/Item CF, then NCF rerank | shortlist size ∈ {10,20,30} | Report as a **separate protocol** plus the shared-universe result | Violates identical-universe rule if used as primary; must not replace the shared comparison |
| **E6** | Content-aware NCF improves personalisation where IDs alone fail | `ncf_model.py`, new feature builder under `ml/deep_learning/` | `users.csv`, `restaurants.csv`, ranking features rebuilt from fit only for validation | Add cuisine/city embeddings, budget/cost/rating numeric features, cuisine-match interaction | feature dropout 0–0.3; dims ≤16 | Shared protocol; ablation per feature group | More parameters on 237 positives; feature provenance must be verified to avoid leakage |
| **E7** | Removing inactive items from the vocabulary does not hurt active-item ranking | `dataset.py`, `ncf_model.py` | Train only | Vocab 42 instead of 50 | Match C6 | Shared protocol | Loses 42 training signals; low expected benefit |
| **E8** | Metadata fallback serves the 20 cold-start users without harming warm users | `inference.py` routing only | `users.csv`, restaurants | Route no-positive-history users to existing content model | n/a | Served-user fraction; warm-user metrics unchanged | Must preserve explicit error semantics or document the fallback clearly |
| **E9** | Reported gains are stable across seeds and CIs | New `experiments/stability.py` (reporting only) | Existing checkpoints + repeated fits | No architecture change; seed replication and bootstrap of validation metrics | seeds {42, 7, 123}; 2,000 bootstrap resamples | Validation AUC/NDCG CIs per config; strict serving-context diagnostic reported separately | More compute; multiple test looks must be avoided — select on validation, evaluate once |

**Minimum success bar for adopting any change:** NDCG@5 on the identical
17-user protocol improves over the current NCF with a paired-bootstrap CI that
does not straddle zero, **or** improves consistently across ≥2 seeds with no
loss in coverage and no degradation of HR@5/MRR@5; validation AUC CI should not
include 0.5; the Phase 5 reproduction assertion must still pass.

---

## 9. Recommended implementation sequence (after approval)

1. **Gate 0 — harness (no model change).** Add a separate experiment runner and
   output directory (e.g. `ml/deep_learning/experiments/`, `outputs/deep_learning/experiments/`).
   Reuse `evaluate_ncf.py` checks verbatim; assert the Phase 5 reproduction.
   Confirm all existing artifacts are byte-identical before and after.
2. **Gate 1 — `E1` label ablation.** Three variants, fixed C6 architecture and
   seeds, validation selection only, one test evaluation for the winner. If
   weighted BCE does not beat the binary control on validation NDCG@5/AUC CIs,
   stop label work and keep the current checkpoint.
3. **Gate 2 — `E2` + `E3` (factorial but small).** Only if E1 shows signal:
   test bias terms and negative-sampling variants on validation; cap the grid
   (e.g. ≤8 configs) to limit selection noise. Use `E9` seed replication on the
   top two.
4. **Gate 3 — `E4` fusion.** Reuse the validation score tables; tune α on the
   13 strong validation users; evaluate the winner once on test. Require a
   paired CI versus Hybrid, not versus NCF alone.
5. **Gate 4 — optional `E6` / `E5` / `E7` / `E8`.** Only if Gates 1–3 leave an
   unexplained gap or a product requirement (cold start, diversity) demands it.
6. **Gate 5 — decision.** Keep the current `ncf_best.pt` as the baseline
   forever. Replace it only with a separately named checkpoint if the success
   bar in §8 is met. Update `PHASE_6_GUIDE.md`/new Phase 6.1 report with
   executed numbers; never claim superiority without executed evidence.

Implementation constraints for later work: never write to
`datasets/processed/`, `ml/models/`, `ml/evaluation/ranking_utils.py`, or any
Phase 1–5 artifact; never overwrite `models/deep_learning/ncf_best.pt` or the
validation-best checkpoint; keep all new outputs under a new experiment folder;
do not touch `app/`, dependencies, or the MERN stack.

---

## 10. Risks and limitations

1. **Statistical power:** 17 users, one relevant item each, three total hits;
   all NCF paired CIs include zero. A "win" could easily be noise. Phase 5
   already had a validation-selected config score 0.0000 on test
   (`PHASE_5_EVALUATION_REPORT.md` §6.5).
2. **Validation size:** 52 active positive labels for AUC, 13 strong users for
   NDCG; fusion weights and grid choices are fragile.
3. **Label semantics:** `>=4` is a summed-action proxy, not guaranteed
   favourite/booking; even perfect label alignment optimises a proxy.
4. **False negatives:** test items can be sampled as training negatives; this
   is not leakage but can depress recall.
5. **Data sparsity / overfitting:** 237 positives, 5,209 parameters, 8
   negatives per positive; more capacity or more aggressive hard negatives can
   memorise faster.
6. **Metric/objective mismatch:** BCE on sampled pairs vs top-5 NDCG on full
   lists; validation metric disagreement (AUC peak epoch 9 vs NDCG peak 6–7).
7. **Evaluation vs production:** the shared all-active-minus-seen universe is
   deliberately not the city+budget serving universe (0/17 labels reachable
   there). Offline NDCG is a comparative signal, not a production KPI.
8. **Scope:** this document is a plan; no strategy has been implemented or
   executed. No numbers here represent new trained-model results.
9. **Protected work:** any future implementation must preserve existing
   checkpoints, CSVs, Phase 1–5 code, tests, and reports; this audit wrote only
   the present file.

---

## 11. Final recommendation

The current NCF is a valid, well-engineered **baseline**, but it is not a
personalised ranker on this data: it is mostly a popularity model, it covers
8/42 active restaurants, and its NDCG@5 advantage is not demonstrated — in fact
it is numerically below all three Phase 5-era baselines. Keep `ncf_best.pt` and
all earlier models intact.

Approve **`E1`** first: a weighted-positive ablation (with binary control and a
strong-only diagnostic) under the exact 17-user protocol, with validation-only
selection and paired bootstrap CIs. It is the cheapest, most direct test of the
only verified objective/evaluation mismatch, and it does not assume that
changing the relevance threshold will help. If E1 fails, prefer **`E4`**
(validation-tuned hybrid fusion) over further architecture tuning, because the
Hybrid and Item-Based baselines already beat NCF on the same data.

**No source changes and no new training are authorised by this document.**
Await explicit approval before implementing any experiment.

---

### Appendix — files read during this audit (read-only)

`PHASE_6_GUIDE.md`; `ml/evaluation/PHASE_5_EVALUATION_REPORT.md`; all eight
`ml/deep_learning/*.py`; `tests/test_ncf.py`; `ml/evaluation/ranking_utils.py`;
`ml/models/advanced_ranking.py`, `hybrid_recommendation.py`, `item_based_cf.py`,
`content_based.py`; `ml/preprocessing/prepare_interactions.py`;
`ml/evaluation/split_data.py`; `ml/data/generate_dataset.py`;
`datasets/processed/*.csv` (schemas and distributions);
`models/deep_learning/*.pt` and `*.json` (loaded read-only for score diagnostics);
`outputs/deep_learning/*.csv`; `app/main.py`.
