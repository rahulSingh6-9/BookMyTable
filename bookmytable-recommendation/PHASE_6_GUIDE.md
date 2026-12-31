# Phase 6 — Neural Collaborative Filtering (NCF) Learning Guide

**Project:** BookMyTable Recommendation
**Date executed:** 2026-11-25
**Status:** Complete — implemented, unit-tested, trained, evaluated, and demonstrated with live inference
**Scope:** A reproducible PyTorch NeuMF recommender under the exact Phase 5 evaluation protocol

> **Honest headline:** The executed test results do **not** show NCF outperforming the
> Phase 5 baselines. NCF scored NDCG@5 = 0.0371 versus Item-Based CF 0.0665,
> Hybrid 0.0624, and Advanced 0.0455 on 17 evaluated users, and every paired
> bootstrap confidence interval involving NCF includes zero. This guide reports
> that outcome as observed; it does not claim NCF superiority.

---

## Table of contents

1. [What Phase 6 adds](#1-what-phase-6-adds)
2. [Concepts: from interactions to a learned ranker](#2-concepts-from-interactions-to-a-learned-ranker)
3. [A concrete BookMyTable walkthrough](#3-a-concrete-bookmytable-walkthrough)
4. [Data flow and leakage controls](#4-data-flow-and-leakage-controls)
5. [Every Phase 6 file and what it does](#5-every-phase-6-file-and-what-it-does)
6. [How to run everything](#6-how-to-run-everything)
7. [Actual executed results](#7-actual-executed-results)
8. [Console output (verbatim excerpts)](#8-console-output-verbatim-excerpts)
9. [Interpretation and limitations](#9-interpretation-and-limitations)
10. [Reproducibility checklist](#10-reproducibility-checklist)

---

## 1. What Phase 6 adds

Phases 1–5 built content-based, collaborative-filtering, hybrid, and tuned ranking
models, then fixed the evaluation protocol in `ml/evaluation/PHASE_5_EVALUATION_REPORT.md`.
Phase 6 adds a **learned** ranker without touching any of that work:

- A small **NeuMF** (Neural Matrix Factorization) model in PyTorch: two embedding
  branches (GMF + MLP) fused into one score per `(user, restaurant)` pair.
- A **training-only** pipeline with a leave-latest-out validation split, controlled
  negative sampling, early stopping, and a six-configuration validation grid.
- A **final retrain** of the selected configuration on all 239 training rows.
- An **evaluation adapter** that scores all four models — Item-Based CF, Hybrid,
  Advanced, and NCF — on the same 17 users, the same relevance rule, the same
  candidate universe, and the same K = 5.
- An **inference module** that loads the checkpoint and refuses cold-start,
  unknown, inactive, or explicitly-seen items instead of guessing.

Nothing in `datasets/processed/`, `ml/models/`, `ml/features/`, or
`ml/evaluation/` was modified. All new code lives in `ml/deep_learning/`, all
new checkpoints in `models/deep_learning/`, all new reports in
`outputs/deep_learning/`, and the new tests in `tests/test_ncf.py`.

---

## 2. Concepts: from interactions to a learned ranker

### 2.1 What we actually observe (implicit feedback)

`train_interactions.csv` has columns `user_id`, `restaurant_id`, `timestamp`,
`interaction_weight`. The weight is an **aggregated action score** (views, clicks,
saves, bookings combined by the earlier preparation step). It is *not* a star
rating and a high value does not prove a booking or a "favourite".

The observed distribution:

| Weight | Rows |
|---:|---:|
| 0 | 2 |
| 1 | 89 |
| 2 | 74 |
| 3 | 3 |
| 4 | 45 |
| 5 | 23 |
| 6 | 1 |
| 7 | 1 |
| 8 | 1 |
| **Total** | **239** |

Two decisions follow directly from that semantics:

1. **Training label:** `y = 1` if `interaction_weight > 0`, else `y = 0` is
   *not* assigned. The two weight-0 rows are ignored as labelled examples (but
   their restaurants are still excluded from that user's negative pool).
2. **Evaluation relevance:** a test item is relevant if `weight >= 4`, exactly
   the Phase 5 rule. This threshold was **not** lowered to help NCF.

This mismatch is intentional and important: the model learns "any positive
interaction", while the test asks for "strong interaction". A weak-interaction
prediction is a correct training prediction but a wrong test ranking.

### 2.2 Embeddings: turning IDs into vectors

A lookup table assigns each of the 100 users and 50 restaurants a small dense
vector:

```
u ∈ R^d   (user embedding)
v ∈ R^d   (item embedding)
```

Initially these are random small values (normal, mean 0, std 0.01). Training
moves them so that users and items co-occurring in positive interactions end up
with compatible vectors. This is the same core idea as matrix factorization, but
the compatibility function is **learned** rather than fixed to a dot product.

Every ID in `users.csv` and `restaurants.csv` gets an index, including the 8
inactive restaurants. Inactive rows still teach the model during training; they
are masked at recommendation time so the app never suggests a closed venue.

### 2.3 GMF: Generalized Matrix Factorization

The GMF branch multiplies the two embedding vectors element by element:

```
g = p_u ⊙ q_i          (d_gmf components)
s_gmf = hᵀ g
```

If `p_u[d] = 0.4` and `q_i[d] = 0.3`, that dimension contributes `0.12` to the
latent match. GMF captures the classical latent-factor structure: a user's
preference direction and an item's attributes line up.

### 2.4 MLP: a non-linear interaction function

The MLP branch concatenates the user and item embedding vectors and passes them
through dense layers with ReLU activations:

```
z0 = [ p_u ; q_i ]                       (2 × d_mlp values)
z1 = ReLU(W1 z0 + b1)                    (32 units)
z2 = ReLU(W2 z1 + b2)                    (16 units)
s_mlp = wᵀ z2                            (one scalar)
```

ReLU is `max(0, x)`. It lets the model learn non-linear rules such as "this user
likes this cuisine only in a certain city", which a single dot product cannot
express. Dropout randomly zeroes 20% of activations during training to reduce
memorisation of a very small dataset.

### 2.5 NeuMF fusion

NeuMF concatenates the GMF vector and the last MLP hidden vector, then applies a
single linear layer to produce a **logit**:

```
f    = [ g ; z2 ]                    (8 + 16 = 24 values)
logit = aᵀ f + b
ŷ_ui  = σ(logit) = 1 / (1 + exp(-logit))
```

`ŷ_ui` is interpreted as the model's estimated probability that the user has a
positive interaction with the restaurant. It is **not** a rating, a booking
probability, or a calibrated business metric.

### 2.6 Loss: binary cross-entropy on logits

For a labelled pair `(u, i, y)`:

```
L = -[ y log ŷ_ui + (1 - y) log(1 - ŷ_ui) ]
```

The implementation uses `BCEWithLogitsLoss`, which combines the sigmoid and the
logarithm in one numerically stable operation. Averaging over a mini-batch and
optimising with **Adam** (learning rate 1e-3, weight decay 1e-5) adjusts every
embedding and weight by gradient descent. Gradient norms are clipped at 1.0.

### 2.7 Where the negatives come from

We only observe positive interactions, so the model needs explicit negatives:

- Sample from **active restaurants only** (42 IDs).
- For each user, remove **every** restaurant in that user's training history —
  fit *and* validation rows, including low-weight and zero-weight rows. A
  weight-1 restaurant is not relabelled as "disliked".
- Sample `num_negatives` items uniformly **without replacement** per positive
  row, using a fixed seed, so each run is reproducible.
- The test file is never opened here. A held-out test restaurant can therefore
  be sampled as a training negative. That is a **false-negative risk**, not test
  leakage: no test label influenced the choice.

For C6: `237 positives × 8 negatives = 1,896 negatives`, giving 2,133 training
examples in the final retrain.

### 2.8 Validation split and early stopping

For every user with at least two training rows, the **latest** row by timestamp
(ties broken by restaurant ID) becomes validation; the rest is fit. Users with a
single row stay in fit. Result: 174 fit rows, 65 validation rows, 65 validation
users.

Validation ranking candidates are active restaurants minus the user's positive
fit history, mirroring Phase 5. Validation produces:

- **Mean per-user AUC** over the 52 active positive validation labels. AUC asks:
  if I draw one positive and one negative candidate for this user, how often is
  the positive scored higher? 0.5 = random, 1.0 = perfect.
- **NDCG@5, HR@5, MRR@5** over the 13 strong (weight >= 4) active validation
  users.
- **Validation BCE loss** over all candidate pairs.

Early stopping monitors AUC with patience 10. Selection across the six configs
uses validation AUC first, validation NDCG@5 as tie-break, then fewer parameters.

### 2.9 Ranking metrics used in the final comparison

For each of the 17 evaluated test users:

- **HR@5** = 1 if at least one relevant item is in the top 5, else 0.
- **Precision@5** = relevant items in top 5 / 5.
- **Recall@5** = relevant items in top 5 / total relevant items for that user.
- **NDCG@5** = `DCG / IDCG`, where `DCG = Σ 1[rel_k] / log2(k+1)` over ranks
  1…5. Ranking a relevant item first contributes 1.0, second 0.63, third 0.50,
  and so on. This is the headline metric.
- **MRR** = mean of `1 / rank` of the first relevant item (0 if no hit).
- **Recommendation coverage** = fraction of active restaurants that appear in
  at least one model's top 5.

All metrics are averaged over users. The 95% confidence intervals come from
resampling the 17 users with replacement 2,000 times (seed 42). Paired intervals
resample the *difference* in NDCG between two models per user; an interval that
contains zero means the observed difference is not statistically clear on this
split.

---

## 3. A concrete BookMyTable walkthrough

Take **U001**, whose training history is:

| user | restaurant | weight | interpretation for training |
|---|---|---:|---|
| U001 | R036 | 5 | positive |
| U001 | R014 | 1 | positive (weak, but still > 0) |
| U001 | R049 | 1 | positive (weak, but still > 0) |

Training for U001 creates three positive examples. For each one, 8 negatives are
drawn from the 42 active restaurants minus `{R036, R014, R049}` and minus the 8
inactive restaurants. That yields 24 negative examples for this user.

At inference, `recommend("U001", top_n=5)`:

1. Rejects unknown users and users with no positive training history.
2. Builds candidates = all 42 active restaurants − the 3 positive history IDs
   = **39 candidates**.
3. Computes `σ(logit)` for all 39 pairs in one batched forward pass.
4. Sorts by score descending, restaurant ID ascending for ties.
5. Returns rank 1…5.

The executed output was:

```
 rank restaurant_id           name    city     cuisine  avg_cost_for_two   rating  ncf_score
    1          R016     Desi Zaika Udaipur     Mexican        600.000000 3.700000   0.165696
    2          R009 The Pasta Room Udaipur        Cafe        800.000000 4.100000   0.142623
    3          R006     Noodle Hub   Delhi     Mexican        700.000000 3.600000   0.138979
    4          R048    Urban Spoon    Kota Continental        300.000000 4.700000   0.115904
    5          R017   Olive Bistro Jodhpur     Italian       1000.000000 4.100000   0.111223
```

These scores are close to 0.1 because positive interaction is common in the
sampled training set and the model is still uncertain — not because the
restaurants are "1-star". There is no city or budget filter at inference: the
NCF candidate universe is the same active-minus-seen universe used by Phase 5,
which deliberately does **not** apply the content-based city/budget filter that
caused the old Phase 5 evaluation bug.

---

## 4. Data flow and leakage controls

```
datasets/processed/users.csv ──┐
datasets/processed/restaurants.csv ──┼──► IDMapper (100 users, 50 restaurants)
datasets/processed/train_interactions.csv ──┘
                │
                ▼
      split_train_validation (leave-latest-out)
        ├─ fit 174 rows ──► positives + sampled negatives ──► training
        └─ validation 65 rows ──► 52 active positive labels ──► early stopping / grid
                                           │
                                  selected config C6
                                           │
                all 239 training rows ──► final retrain (9 epochs)
                                           │
                                  models/deep_learning/ncf_best.pt
                                           │
   datasets/processed/test_interactions.csv ──► ground truth ONLY
                                           │
                  evaluate_ncf.py: shared candidate universe, K=5, four models
```

Guarantees, all enforced in code:

- `dataset.py`, `negative_sampling.py`, `ncf_model.py`, and `train_ncf.py` never
  reference `test_interactions.csv`. `config.py` defines `TEST_PATH` but the
  training path does not use it.
- `evaluate_ncf.py` reads the test file only to build ground truth, then asserts
  zero train/test pair overlap, valid temporal order, and verified ranking
  feature provenance.
- The same candidate universe is passed to every model for a given user
  (Jaccard = 1.0000), and every recommendation list is validated to contain only
  active, previously unseen restaurants.
- `evaluate_ncf.py` refuses to write results unless Hybrid and Advanced
  reproduce the saved Phase 5 metrics exactly.
- Checkpoints store the SHA-256 of `train_interactions.csv`; inference and
  evaluation reject a checkpoint trained on a different file.

---

## 5. Every Phase 6 file and what it does

### 5.1 Code

| File | Responsibility |
|---|---|
| `ml/deep_learning/__init__.py` | Package marker and module index. No data loading. |
| `ml/deep_learning/config.py` | Project paths, `NCFConfig` dataclass with validation, the six validation-only configs `C1`–`C6`, shared constants `K=5` and `RELEVANCE_THRESHOLD=4`, `seed_everything()`, CPU/CUDA selection, output-directory creation, and `sha256_file()`. Reads no data at import time. |
| `ml/deep_learning/dataset.py` | `IDMapper` (sorted string IDs ↔ contiguous indices, round-trippable via metadata), `load_training_only_data()` (schema checks, ID coercion, users + restaurants + **train only**), `get_active_restaurant_ids()`, `split_train_validation()` (leave-latest-out, 174/65), `NCFDataset` (user index, item index, float label tensors) and `build_dataset_from_examples()`. |
| `ml/deep_learning/negative_sampling.py` | `build_negative_pools()` (active restaurants minus the user's entire training history, regardless of weight), `sample_training_examples()` (label > 0 rows positive, uniform without-replacement negatives, overlap guard), `build_validation_universes()` (active positive validation labels plus Phase 5-style candidate lists and `strong` flags). |
| `ml/deep_learning/ncf_model.py` | `NCFModel`: GMF embeddings, MLP embeddings + dense/ReLU/dropout layers, fusion layer, forward logits, `predict_proba()`, parameter count. Checkpoint helpers `save_checkpoint()` / `load_checkpoint()` with `weights_only=True`, format version and structural validation, plus exact state-dict equality for tests. |
| `ml/deep_learning/train_ncf.py` | Orchestrates everything: loads train only, splits, builds the validation evaluator (mean per-user AUC, NDCG/HR/MRR @5, BCE), runs each config with Adam + early stopping on AUC, writes `training_history.csv` and `hyperparameter_search.csv`, selects the winner, retrains on all training rows, writes `final_training_history.csv`, and saves both checkpoints plus metadata. `--quick` performs a 5-epoch smoke run into `smoke/` subdirectories. |
| `ml/deep_learning/evaluate_ncf.py` | Phase 5-compatible adapter: rebuilds item-item cosine similarity from train positives only, loads the NCF checkpoint, verifies provenance, scores Item-Based CF / Hybrid / Advanced / NCF on the same 17 users and universe, asserts Phase 5 reproduction, writes `evaluation_results.csv`, `paired_comparisons.csv`, and `per_user_recommendations.csv`. Also exposes `score_item_cf()` and `score_ncf()` for tests. |
| `ml/deep_learning/inference.py` | `NCFRecommender` with `score()` and `recommend()` plus a CLI. Loads checkpoint, validates vocabulary and train-file hash, caches positive history, scores active unseen candidates in batches, and raises `UnknownUserError`, `ColdStartUserError`, `UnknownRestaurantError`, `InactiveRestaurantError`, or `SeenItemError` instead of fabricating results. CLI errors exit with code 2. |
| `tests/test_ncf.py` | 29 unit tests over hand-built fixtures: mappings, split determinism, negative-pool exclusions, sampling counts, validation universes, dataset shapes, config validation, model shapes, checkpoint round-trips, every inference error, hash/vocabulary mismatch, and weight-0 semantics. |

### 5.2 Generated checkpoints

| File | Meaning |
|---|---|
| `models/deep_learning/ncf_best.pt` | **Final model used everywhere**: config C6 retrained on all 239 training rows for 9 epochs. Contains config, full ID vocabularies, state dict, metadata. |
| `models/deep_learning/ncf_best_metadata.json` | Human-readable twin of the final checkpoint: selected config, seed, device, torch version, data counts, `train_csv_sha256`, validation-best metrics, final training loss, `checkpoint_role: final`. |
| `models/deep_learning/ncf_validation_best.pt` | Audit checkpoint: the same selected config at its best validation epoch, trained on the fit partition only. Not used for test scoring. |
| `models/deep_learning/ncf_validation_best_metadata.json` | Metadata for that checkpoint, with `checkpoint_role: validation_best` and `trained_on: fit_partition_only`. |
| `models/deep_learning/smoke/*` | Artifacts from the 5-epoch smoke run, kept to demonstrate the `--quick` path. Never used as a production model. |

### 5.3 Generated reports

| File | Meaning |
|---|---|
| `outputs/deep_learning/hyperparameter_search.csv` | Six validation-only config summaries with parameters, best epoch, AUC, NDCG@5, HR@5, MRR, loss, runtime, and `Selected`. |
| `outputs/deep_learning/training_history.csv` | 120 per-epoch rows (one per config/epoch) with train loss, validation loss, AUC, NDCG@5, HR@5, MRR, and patience counter. |
| `outputs/deep_learning/final_training_history.csv` | 9 rows for the final all-data retrain: loss plus example/positive/negative counts. |
| `outputs/deep_learning/evaluation_results.csv` | Four-model test table with precision, recall, hit rate, NDCG@5 + CI, and coverage columns. |
| `outputs/deep_learning/paired_comparisons.csv` | Six paired NDCG@5 differences with bootstrap CIs and win/tie counts. |
| `outputs/deep_learning/per_user_recommendations.csv` | 340 rows = 17 users × 4 models × 5 ranks, with scores, relevance flags, per-user NDCG, and candidate-pool size. |
| `outputs/deep_learning/smoke/*` | Smoke-run copies of the training CSVs. |

### 5.4 Untouched Phase 1–5 files

`ml/evaluation/ranking_utils.py`, `evaluate_ranking_models.py`, `optimize_ranking_weights.py`,
`PHASE_5_EVALUATION_REPORT.md`, `ml/models/*.py`, `ml/features/build_ranking_features.py`,
`datasets/processed/*.csv`, and `tests/test_ranking_metrics.py` were read but not
edited. Their timestamps and contents are unchanged. `hybrid_recommendation.py`,
`advanced_ranking.py`, and `ranking_utils.py` are imported, never modified.

---

## 6. How to run everything

Run from the project root using the project virtual environment:

```powershell
# 1. Unit tests (29 tests)
.\venv\Scripts\python.exe -m unittest tests.test_ncf -v

# 2. Smoke training — 5 epochs, writes into smoke/ subdirectories
.\venv\Scripts\python.exe -m ml.deep_learning.train_ncf --quick

# 3. Full six-config validation grid + final retrain (deterministic, seed 42)
.\venv\Scripts\python.exe -m ml.deep_learning.train_ncf

# 4. Shared-protocol evaluation (requires ncf_best.pt)
.\venv\Scripts\python.exe -m ml.deep_learning.evaluate_ncf

# 5. Inference for a warm user
.\venv\Scripts\python.exe -m ml.deep_learning.inference --user-id U001 --top-n 5

# 5b. Inference for a user with a strong held-out test item
.\venv\Scripts\python.exe -m ml.deep_learning.inference --user-id U099 --top-n 5
```

Python API example:

```python
from ml.deep_learning.inference import NCFRecommender

recommender = NCFRecommender()          # loads models/deep_learning/ncf_best.pt
top5 = recommender.recommend("U001", top_n=5)
all_scores = recommender.score("U001")  # all eligible active restaurants
```

The checkpoint is self-contained: no training script is needed at serving time.
Passing an unknown ID, a cold-start user, an inactive restaurant, or a restaurant
already in the user's positive history raises a typed exception (and exits with
code 2 from the CLI).

---

## 7. Actual executed results

### 7.1 Environment

| Component | Version |
|---|---|
| Python | 3.13.0 |
| PyTorch | 2.15.0+cpu (CPU only) |
| pandas | 3.1.1 |
| NumPy | 2.5.4 |
| scikit-learn | 1.9.1 |

### 7.2 Dataset facts used

| Fact | Value |
|---|---:|
| Users / restaurants in vocabulary | 100 / 50 |
| Active restaurants | 42 (8 inactive) |
| Training interactions | 239 (237 positive, 2 zero-weight) |
| Test interactions | 80 (all positive; 21 weight >= 4; 17 active strong) |
| Users with training rows | 80 (20 cold-start users) |
| Fit / validation rows | 174 / 65 |
| Validation active positives / strong users | 52 / 13 |
| Evaluated test users | 17 |
| Mean candidate pool / Jaccard | 39.82 / 1.0000 |

### 7.3 Validation-only hyperparameter grid

Selection rule: highest `Best_Val_AUC`, then highest `Best_Val_NDCG@5`, then
fewer parameters. Test data played no part.

| Config | GMF / MLP dims | Layers | Dropout | Neg/pos | Params | Best epoch | Val AUC | Val NDCG@5 | Val HR@5 | Val MRR | Val loss | Selected |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|
| **C6** | 8 / 16 | 32-16 | 0.2 | **8** | 5,209 | 9 | **0.5664** | **0.2700** | **0.4615** | **0.2077** | **0.2217** | **Yes** |
| C1 | 8 / 16 | 32-16 | 0.2 | 4 | 5,209 | 1 | 0.5087 | 0.1485 | 0.2308 | 0.1218 | 0.6787 | No |
| C2 | 16 / 32 | 64-32 | 0.2 | 4 | 13,489 | 19 | 0.5185 | 0.1740 | 0.2308 | 0.1538 | 0.2441 | No |
| C3 | 8 / 16 | 32-16 | 0.0 | 4 | 5,209 | 1 | 0.5210 | 0.2071 | 0.3077 | 0.1731 | 0.6785 | No |
| C4 | 8 / 16 | 32-16 | 0.3 (lr 5e-4) | 4 | 5,209 | 2 | 0.5188 | 0.1639 | 0.2308 | 0.1410 | 0.6790 | No |
| C5 | 4 / 8 | 16-8 | 0.1 | 4 | 2,221 | 28 | 0.5088 | 0.1740 | 0.2308 | 0.1538 | 0.3540 | No |

C6's NDCG@5 peaked at 0.2840 at epochs 6–7, but AUC kept improving until epoch
9; because AUC is the primary selection metric, epoch 9 was chosen. All six
configs used Adam (lr 1e-3 except C4), weight decay 1e-5, batch 256, max 100
epochs, patience 10, seed 42, `BCEWithLogitsLoss`.

### 7.4 Final retrain

- Examples: **2,133** = 237 positives + 1,896 negatives.
- Epochs: **9** (the validation-best epoch).
- Final training loss: **0.3275**.
- Checkpoint: `models/deep_learning/ncf_best.pt` (5,209 parameters).
- Training-file fingerprint: `923f957acf68bc257584348977dca9b7d0468fdb4dfebd81e5de695deadf1dca`.

### 7.5 Test comparison — identical protocol for all four models

Relevance `weight >= 4`, active-minus-seen candidate universe, K = 5, 17 users.

| Model | P@5 | R@5 | HR@5 | NDCG@5 | NDCG@5 95% CI | Rec. coverage | Unique items |
|---|---:|---:|---:|---:|---|---:|---:|
| Item-Based CF | 0.0235 | 0.1176 | 0.1176 | **0.0665** | [0.0000, 0.1702] | 0.7857 | 33 |
| Hybrid | 0.0235 | 0.1176 | 0.1176 | 0.0624 | [0.0000, 0.1620] | 0.8333 | 35 |
| Advanced | 0.0235 | 0.1176 | 0.1176 | 0.0455 | [0.0000, 0.1138] | 0.5952 | 25 |
| NCF | 0.0118 | 0.0588 | 0.0588 | 0.0371 | [0.0000, 0.1113] | 0.1905 | 8 |

Candidate coverage and relevant-item coverage were 1.0000 for all models; no
user was excluded for a small candidate pool. The Phase 5 reproduction check
passed: Hybrid and Advanced matched the saved Phase 5 metrics exactly.

Only three users had any hit in the top 5:

| User | Relevant item | Item-Based CF | Hybrid | Advanced | NCF |
|---|---|---:|---:|---:|---:|
| U038 | R021 | 0.5000 (rank 3) | 0.4307 (rank 4) | 0.3869 (rank 5) | 0.0000 |
| U083 | R005 | 0.6309 (rank 2) | 0.6309 (rank 2) | 0.3869 (rank 5) | 0.0000 |
| U099 | R009 | 0.0000 | 0.0000 | 0.0000 | 0.6309 (rank 2) |

The other 14 evaluated users scored 0.0000 for every model. NCF's single hit is
real, but it exchanged two hits for one.

### 7.6 Paired bootstrap comparisons (NDCG@5)

| Comparison | Mean diff (A − B) | 95% CI | A wins | B wins | Ties |
|---|---:|---|---:|---:|---:|
| Item-Based CF vs Hybrid | +0.0041 | [0.0000, 0.0122] | 1 | 0 | 16 |
| Item-Based CF vs Advanced | +0.0210 | [0.0000, 0.0564] | 2 | 0 | 15 |
| **Item-Based CF vs NCF** | +0.0294 | **[−0.0819, 0.1485]** | 2 | 1 | 14 |
| Hybrid vs Advanced | +0.0169 | [0.0000, 0.0482] | 2 | 0 | 15 |
| **Hybrid vs NCF** | +0.0253 | **[−0.0860, 0.1384]** | 2 | 1 | 14 |
| **Advanced vs NCF** | +0.0084 | **[−0.0886, 0.0910]** | 2 | 1 | 14 |

Every interval involving NCF spans zero. The defensible conclusion is **no
demonstrated statistical difference** on this 17-user split, not that NCF is
better (and not that the baselines are significantly better either).

### 7.7 Inference demonstration

`U099 --top-n 5` (the one user where NCF hit):

```
 rank restaurant_id           name    city     cuisine  avg_cost_for_two   rating  ncf_score
    1          R016     Desi Zaika Udaipur     Mexican        600.000000 3.700000   0.165624
    2          R009 The Pasta Room Udaipur        Cafe        800.000000 4.100000   0.143243
    3          R048    Urban Spoon    Kota Continental        300.000000 4.700000   0.116552
    4          R017   Olive Bistro Jodhpur     Italian       1000.000000 4.100000   0.111428
    5          R034      Taco Town  Jaipur    Mughlai        500.000000 4.900000   0.109829
```

Explicit failure cases, all executed with exit code 2:

```
UnknownUserError: Unknown user ID: U999
ColdStartUserError: User U005 has no positive training history; NCF cannot produce a meaningful user embedding
UnknownRestaurantError: Unknown restaurant ID: R999
InactiveRestaurantError: Restaurant R001 is inactive
SeenItemError: Restaurant R036 is already in the positive training history of U001
```

### 7.8 Integrity checks executed

- `python -m unittest tests.test_ncf -v` → **Ran 29 tests … OK**.
- Smoke training → exit 0, wrote smoke checkpoints and CSVs.
- Full training → exit 0; six configs, 120 history rows, no NaN/Inf.
- Evaluation → exit 0; train/test overlap 0, temporal violations 0, ranking
  feature provenance verified, Phase 5 reproduction PASS.
- Final check of all generated CSVs: zero NaN values in training history, final
  history, evaluation results, and paired comparisons.
- Verification that training-path files contain no test-file reference other
  than documentation and the unused `TEST_PATH` constant in `config.py`.

---

## 8. Console output (verbatim excerpts)

### 8.1 Training — header, grid summary, and final retrain

```
======================================================================
PHASE 6 - NEURAL COLLABORATIVE FILTERING TRAINING
======================================================================
Mode: FULL RUN
Device: cpu
Torch: 2.15.0+cpu
Seed: 42

Data
  Training rows: 239
  Training positives (weight > 0): 237
  Users in vocabulary: 100
  Restaurants in vocabulary: 50
  Active restaurants: 42
  Fit rows: 174
  Fit positives: 173
  Validation rows: 65
  Validation users: 65
  Validation active positive labels: 52
  Validation strong users (weight >= 4): 13

[C6] gmf=8 mlp=16 layers=[32, 16] dropout=0.2 lr=0.001 neg=8
  examples: 1557 | positives: 173 | negatives: 1384
  epoch 001 | train 0.6851 | val 0.6672 | auc 0.4862 | ndcg@5 0.2321 | hr@5 0.3077 *
  ...
  epoch 009 | train 0.3697 | val 0.2217 | auc 0.5664 | ndcg@5 0.2700 | hr@5 0.4615 *
  ...
  epoch 019 | train 0.3172 | val 0.1637 | auc 0.5545 | ndcg@5 0.1740 | hr@5 0.2308
  best epoch 9 | val AUC 0.5664 | val NDCG@5 0.2700 | parameters 5209 | 0.84s

======================================================================
HYPERPARAMETER SEARCH RESULTS (VALIDATION ONLY)
======================================================================
Config_ID  Parameters  Best_Epoch  Best_Val_AUC  Best_Val_NDCG@5  Best_Val_HR@5  Selected
       C6        5209           9        0.5664           0.2700         0.4615      True
       C1        5209           1        0.5087           0.1485         0.2308     False
       C2       13489          19        0.5185           0.1740         0.2308     False
       C3        5209           1        0.5210           0.2071         0.3077     False
       C4        5209           2        0.5188           0.1639         0.2308     False
       C5        2221          28        0.5088           0.1740         0.2308     False

Selected configuration: C6
Selected epochs: 9

======================================================================
FINAL RETRAIN ON ALL TRAINING ROWS
======================================================================
  examples: 2133
  positives: 237
  negatives: 1896
  epochs: 9
  final epoch 001 | train 0.6813
  ...
  final epoch 009 | train 0.3275

The test set was not read by this script.
```

### 8.2 Evaluation — full executed table

```
======================================================================
PHASE 6 - NCF RANKING EVALUATION
======================================================================
Training interactions: 239
Test interactions: 80
Active restaurants: 42

Ground truth
  Unique test pairs: 80
  Strong test pairs: 21
  Active strong pairs used: 17
  Eligible users: 17
  Train/test overlap: 0
  Temporal violations: 0
  Ranking feature provenance: verified

NCF checkpoint loaded | config C6 | parameters 5209 | epochs 9
Phase 5 reproduction check: PASS (Hybrid and Advanced match exactly)

======================================================================
EVALUATION RESULTS
======================================================================
        Model  Evaluated_Users  PRECISION@5  RECALL@5  HIT_RATE@5  NDCG@5  NDCG@5_CI_Low  NDCG@5_CI_High
Item-Based CF               17       0.0235    0.1176      0.1176  0.0665         0.0000          0.1702
       Hybrid               17       0.0235    0.1176      0.1176  0.0624         0.0000          0.1620
     Advanced               17       0.0235    0.1176      0.1176  0.0455         0.0000          0.1138
          NCF               17       0.0118    0.0588      0.0588  0.0371         0.0000          0.1113

Coverage
  Candidate coverage: 1.0000
  Relevant-item coverage: 1.0000
  Users excluded for fewer than K candidates: 0
  Mean candidate pool: 39.82
  Candidate universe Jaccard: 1.0000
  Recommendation coverage: Item-Based CF=0.7857, Hybrid=0.8333, Advanced=0.5952, NCF=0.1905

Paired NDCG@5 comparisons
               Comparison  Mean_Difference_A_minus_B  Difference_CI_Low  Difference_CI_High  A_Wins  B_Wins  Ties
  Item-Based CF vs Hybrid                     0.0041             0.0000              0.0122       1       0    16
Item-Based CF vs Advanced                     0.0210             0.0000              0.0564       2       0    15
     Item-Based CF vs NCF                     0.0294            -0.0819              0.1485       2       1    14
       Hybrid vs Advanced                     0.0169             0.0000              0.0482       2       0    15
            Hybrid vs NCF                     0.0253            -0.0860              0.1384       2       1    14
          Advanced vs NCF                     0.0084            -0.0886              0.0910       2       1    14

Per-user NDCG@5
User_ID  Advanced  Hybrid  Item-Based CF    NCF
...
   U038    0.3869  0.4307         0.5000 0.0000
   U083    0.3869  0.6309         0.6309 0.0000
   U099    0.0000  0.0000         0.0000 0.6309
```

### 8.3 Unit tests

```
Ran 29 tests in 2.525s

OK
```

---

## 9. Interpretation and limitations

1. **NCF did not win on this split.** Its NDCG@5 (0.0371) is below all three
   baselines, it produced one hit instead of two, and it recommended only 8 of
   42 active restaurants across all 17 users (coverage 0.1905). Do not present
   NCF as an improvement.
2. **No statistically clear winner involving NCF.** The paired bootstrap CIs
   for NCF comparisons are wide and include zero. With 17 users and 3 hits in
   total, the experiment has very low power. The same is *not* true for some
   baseline-vs-baseline comparisons, whose CIs exclude zero at the lower bound.
3. **Label/relevance mismatch.** Training treats weight 1–3 as positive; test
   relevance needs weight >= 4. The model never learned to distinguish strong
   from weak interest. A natural next experiment (not performed here) would
   train on strong-only positives with a documented, leakage-free design.
4. **Tiny data.** 239 training rows, 173 fit positives, and 13 strong validation
   users are far below what deep recommenders normally need. Even the 5,209-
   parameter C6 is large relative to the data; early stopping at epoch 9 is the
   main regulariser.
5. **False negatives.** Uniform negatives can label an unobserved but genuinely
   liked restaurant as negative. In particular, a held-out test restaurant may
   be sampled as a training negative. That does not leak test labels, but it can
   suppress NCF's recall.
6. **No content features.** This NeuMF uses IDs only. It cannot use cuisine,
   city, budget, rating, or popularity, which is why the content/hybrid baselines
   have much broader recommendation coverage.
7. **Cold start is unsupported by design.** 20 users have no training rows;
   inference raises `ColdStartUserError` rather than returning arbitrary items.
   A production system would need a content-based fallback.
8. **Inactive restaurants are masked but still trained on.** Their embedding
   vectors receive gradients from 8 known inactive IDs in the training history;
   they are simply removed from the candidate list at serving time.
9. **Two evaluation definitions coexist.** Validation AUC/ranking uses active
   positive labels and strong validation users drawn from training; the final
   comparison uses held-out test labels. They are separate and never mixed.
10. **Implementation issues found and fixed during this phase** (documented for
    transparency, not hidden): (a) `torch.__version__` is a `TorchVersion`
    object rejected by `weights_only=True`, so metadata now stores
    `str(torch.__version__)` and the model was retrained; (b) the Phase 5
    `recommend_advanced()` public function returns the **contextual** ordering
    while the Advanced metric uses `final_score`, so the adapter checks the
    correct column and the reproduction assertion caught the original mistake;
    (c) validation numeric stability was improved with sigmoid on logits and
    deterministic tie-breaking. After the fixes, all executed results above are
    from clean, passing runs.
11. **Scope boundary.** This phase did not tune Phase 5 weights, did not change
    the relevance threshold or candidate universe, did not add features, and did
    not retrain or overwrite any Phase 1–5 model.

---

## 10. Reproducibility checklist

- [x] All randomness seeded: Python `random`, NumPy, PyTorch, DataLoader
      generator, bootstrap resampling (`seed=42` throughout).
- [x] CPU-only deterministic run; checkpoint metadata records device and torch
      version.
- [x] Training path reads `train_interactions.csv` only; fingerprints stored in
      both checkpoints and checked at load time.
- [x] Six-config grid uses validation data only; selection rule fixed in code.
- [x] Final checkpoint retrains the selected config on all training rows for
      the selected epoch count.
- [x] Test set used only by `evaluate_ncf.py` for ground truth and metrics.
- [x] Same 17 users, relevance `>= 4`, 42-restaurant active universe, seen-item
      exclusion, and K = 5 for all four models.
- [x] Phase 5 Hybrid and Advanced metrics reproduced exactly (assertion in
      code).
- [x] 29 unit tests passing; smoke run passing; full run and evaluation passing
      with exit code 0.
- [x] No NaN/Inf in any generated CSV or model output.
- [x] No claim of NCF superiority; paired confidence intervals reported with
      the results.

**Bottom line:** Phase 6 delivers a clean, reproducible, honestly evaluated
deep-learning baseline. It shows that NeuMF is *trainable* on this dataset and
that its scores are usable for inference, but the executed evidence does not
support replacing the Phase 5 models with it.
