# Phase 5 — Step 4: Ranking Evaluation Report

**Project:** BookMyTable Recommendation  
**Date executed:** 2026-11-25  
**Scope:** Offline ranking evaluation and leakage-free weight optimization  
**Status:** Complete — evaluation protocol fixed, results executed, baseline weights retained

---

## 1. Executive Summary

The previous ranking evaluation reported **zero for every model and every metric**. The cause was not poor model quality; it was an invalid evaluation candidate universe.

The serving-time content-based model filters candidates by the user's city and budget. The processed interactions were generated independently of those fields. As a result:

- Only **27/239 (11.3%)** training pairs and **9/80 (11.2%)** test pairs satisfy both the city and budget filters.
- Of the **17 active strong test labels** used for ranking evaluation, **0/17** satisfy both filters.
- The old evaluation therefore measured every model on a universe that had already excluded the held-out item. All models scored zero by construction.
- The old evaluation also intersected the Hybrid and Advanced candidate sets, reported a mismatch count without using it to correct the universe, and divided Precision@5 by 5 even when the serving filter returned only 2–4 candidates.

The corrected evaluation uses one shared candidate universe for all three models: **all active restaurants minus the user's positive training history**. The strict city + budget universe is retained as a diagnostic, not as the primary evaluation universe. Relevance remains `interaction_weight >= 4`.

### Final executed test results (17 evaluated users)

| Model | Precision@5 | Recall@5 | HitRate@5 | NDCG@5 | NDCG@5 95% CI | Recommendation Coverage |
|---|---:|---:|---:|---:|---:|---:|
| Hybrid | 0.0235 | 0.1176 | 0.1176 | **0.0624** | [0.0000, 0.1620] | 0.8333 (35/42) |
| Advanced | 0.0235 | 0.1176 | 0.1176 | 0.0455 | [0.0000, 0.1138] | 0.5952 (25/42) |
| Contextual | 0.0118 | 0.0588 | 0.0588 | 0.0228 | [0.0000, 0.0683] | 0.7857 (33/42) |

### Optimization outcome

- Validation split: leave-latest-out from the training data only; **13 eligible validation users**, **159 fit interactions**.
- Grid search: **350 weight configurations** evaluated on validation NDCG@5.
- Best validation configuration: content 0.60 / CF 0.40 / hybrid 0.40 / popularity 0.30 / rating 0.00 / recency 0.30 / cuisine context 0.10.
- Validation NDCG@5 improved from **0.0817** (Advanced baseline) to **0.1870**.
- Paired bootstrap 95% CI for the improvement: **[0.0000, 0.2674]**. The lower bound is not above zero, so the evidence is not reliable.
- The validation-selected configuration scored **0.0000 NDCG@5** on the test split.
- **No tuned weights were adopted.** All baseline weights and serving behavior remain unchanged.

All figures in this report are from executed runs on the project data, not dry-run estimates.

---

## 2. Root Cause

### 2.1 The serving filter and the labels disagree

`ml/models/content_based.py` builds candidates as:

1. active restaurants only;
2. same city as the user;
3. `avg_cost_for_two` within the user's `[min_budget, max_budget]`;
4. exclude restaurants with positive training history.

The processed test labels were not generated under those constraints. The overlap is small:

| Split | Rows satisfying city + budget | Share |
|---|---:|---:|
| Train | 27 / 239 | 11.3% |
| Test | 9 / 80 | 11.2% |
| Active strong test labels (`weight >= 4`) | **0 / 17** | **0.0%** |

For the 17 evaluated users, the strict serving universe has:

- minimum **2** candidates;
- median **5** candidates;
- maximum **8** candidates;
- **8/17** users with fewer than 5 candidates;
- **0/17** users with their held-out relevant item in the universe.

### 2.2 What the old evaluation did

The previous `ml/evaluation/evaluate_ranking_models.py`:

- called `recommend_hybrid(top_n=42)` and `recommend_advanced(top_n=42)`;
- received only the 2–8 city + budget candidates that the serving filter allowed;
- intersected the Hybrid and Advanced candidate sets (`common_ids`);
- ranked the intersection and took the top 5;
- divided Precision@5 by 5 even when fewer than 5 candidates existed;
- never checked whether the held-out relevant item was reachable.

Re-running the old script against a temporary output path produced:

| Model | Evaluated Users | Precision@5 | Recall@5 | HitRate@5 | NDCG@5 |
|---|---:|---:|---:|---:|---:|
| Hybrid | 17 | 0.0 | 0.0 | 0.0 | 0.0 |
| Advanced | 17 | 0.0 | 0.0 | 0.0 | 0.0 |
| Contextual | 17 | 0.0 | 0.0 | 0.0 | 0.0 |

The old output also reported `Users with candidate-pool mismatches: 0`. That check only compared Hybrid and Advanced, both of which were already constrained by the same serving filter; it did not validate that the evaluation universe contained the labels.

### 2.3 Why lowering the relevance threshold was not the fix

Lowering the threshold from 4 to 3 or 2 would add weaker labels, but it would not make the 17 strong labels reachable. Those strong test labels are outside the city + budget filter. Lowering the threshold would change the target and could make the numbers look better without fixing the protocol. The threshold remains **4** (inclusive).

### 2.4 Secondary protocol bugs fixed

| Bug | Old behavior | New behavior |
|---|---|---|
| Candidate universe | Serving city + budget filter, 2–8 items | Shared all-active-minus-positive-history universe, 38–41 items |
| Cross-model fairness | Hybrid/Advanced sets intersected after generation | One scored table per user; exact same candidate IDs for all models |
| Short recommendation lists | Precision divided by 5 even with 2–4 items | Requires at least K candidates; excludes and documents users below K |
| Duplicate labels | `groupby.apply(set)` without explicit weight resolution | Collapse duplicate user–restaurant rows by maximum interaction weight |
| Leakage checks | None | Train/test overlap, temporal order, and feature provenance checks |
| Ranking features | Read a precomputed CSV without verification | Rebuilt from training data and verified against the saved artifact |
| Feature merge | `how="inner"` could silently drop candidates | `validate="one_to_one"`; missing features raise an error |
| Tie-breaking | Non-deterministic sort order | Deterministic `(score desc, restaurant_id asc)` |

---

## 3. Evaluation Protocol

### 3.1 Data

| Item | Value |
|---|---:|
| Users | 100 |
| Restaurants | 50 |
| Active restaurants | 42 |
| Training interactions | 239 |
| Test interactions | 80 |
| Test users | 80 |
| Test rows per user | 1 |

The split is temporal per user. Verification found:

- **0** train/test user–restaurant overlaps;
- **0** users whose test interaction is older than their latest training interaction.

### 3.2 Relevance labels

- Relevance threshold: **`interaction_weight >= 4`**, inclusive.
- Test rows: **80 unique user–restaurant pairs**.
- Strong test pairs: **21**.
- Strong labels on inactive restaurants: **4** (4 users).
- Active strong labels used: **17** (17 users).
- Duplicate user–restaurant rows, if present, are collapsed by keeping the maximum interaction weight. This dataset has no duplicate test pairs, but the code handles them explicitly.
- NDCG uses binary gains. Because each test user has one strong label, Recall@5 and HitRate@5 are numerically identical on this split. NDCG still distinguishes rank position.

### 3.3 Candidate universe

Primary universe, identical for Hybrid, Advanced, and Contextual:

```text
all active restaurants
minus restaurants with positive interaction history in the training data
```

Rationale:

- The serving models exclude already-seen positive items, so re-recommending them should not be rewarded.
- The universe must contain the held-out labels; the strict serving filter does not.
- Every model is scored on exactly the same rows, so differences reflect ranking, not candidate availability.

The strict city + budget universe is reported separately as a **diagnostic**. It is not used for the primary metrics.

### 3.4 Metrics

For each user, with K = 5:

- **Precision@5** = hits in top 5 / 5.
- **Recall@5** = hits in top 5 / number of relevant items for that user.
- **HitRate@5** = 1 if at least one hit in top 5, else 0.
- **NDCG@5** = DCG@5 / IDCG@5 with binary gains; IDCG uses `min(|relevant|, 5)` ideal hits.
- **Candidate Coverage** = share of eligible users with at least K candidates.
- **Relevant Item Coverage** = share of eligible users whose relevant item is in the shared candidate universe.
- **Recommendation Coverage** = unique recommended active restaurants / 42.
- **Evaluated Users** = users with active strong labels and at least K candidates.

Aggregates are macro-averages over evaluated users. NDCG confidence intervals use a percentile bootstrap with 2,000 resamples and seed 42.

### 3.5 User inclusion and exclusion

| Group | Count | Treatment |
|---|---:|---|
| Test users | 80 | All test users |
| Users with at least one strong label (`>= 4`) | 21 | Considered |
| Users whose only strong label is on an inactive restaurant | 4 | Excluded — inactive items cannot be recommended |
| Users with an active strong label | 17 | Eligible |
| Users excluded for fewer than 5 candidates | 0 | None |
| Users evaluated | 17 | All eligible users |

The other 59 test users have no interaction at or above the relevance threshold. They are not silently dropped from a larger metric; they have no positive ranking label under the documented threshold.

### 3.6 Leakage controls

The evaluation and optimizer enforce:

- model fitting and feature construction use training data only;
- test labels are used only as ground truth;
- no train/test user–restaurant overlap;
- test timestamps are not older than the user's latest training timestamp;
- the saved `restaurant_ranking_features.csv` is byte-for-byte reproducible from the training data;
- the optimizer's validation split is a holdout of the training data, not the test set;
- test metrics are reported once after validation selection and are not used to choose weights.

---

## 4. Implementation Changes

### 4.1 Files inspected

Key files reviewed during the audit:

- `ml/models/content_based.py`
- `ml/models/hybrid_recommendation.py`
- `ml/models/advanced_ranking.py`
- `ml/features/build_ranking_features.py`
- `ml/evaluation/evaluate_ranking_models.py`
- `ml/evaluation/inspect_evaluation_data.py`
- `ml/evaluation/split_data.py`
- `ml/evaluation/hybrid_evaluation.py`
- `ml/evaluation/compare_cf_models.py`
- `ml/evaluation/baseline.py`
- `ml/evaluation/evaluate_model.py`
- `datasets/processed/users.csv`
- `datasets/processed/restaurants.csv`
- `datasets/processed/train_interactions.csv`
- `datasets/processed/test_interactions.csv`
- `datasets/processed/restaurant_ranking_features.csv`
- `app/main.py`
- `ml/data/generate_dataset.py`

`app/main.py` is empty and was not modified. No booking app or backend files were changed.

### 4.2 Files modified or added

| File | Status | Change |
|---|---|---|
| `ml/features/build_ranking_features.py` | Modified | Reusable `build_ranking_features(restaurants_df, train_df)` plus CLI; training-only feature construction |
| `ml/models/content_based.py` | Modified | Optional `candidate_ids`; string ID normalization; default serving path unchanged |
| `ml/models/hybrid_recommendation.py` | Modified | `HybridRecommender` class; custom training data; explicit candidate universe; deterministic tie-breaking; backward-compatible `recommend_hybrid` |
| `ml/models/advanced_ranking.py` | Modified | `score_candidates()` shared scorer; tunable weights; custom features/recommender/candidates; backward-compatible `recommend_advanced` |
| `ml/evaluation/ranking_utils.py` | Added | Data validation, ground truth, candidate universes, metrics, coverage, bootstrap CIs, leakage/feature checks, metric self-test |
| `ml/evaluation/evaluate_ranking_models.py` | Rewritten | Shared universe, one scored table per user, coverage reporting, strict diagnostic, consistency checks, CSV output |
| `ml/evaluation/optimize_ranking_weights.py` | Added | Training-only validation split, feature ablations, 350-config grid, validation selection, post-selection test check, CSV outputs |
| `tests/test_ranking_metrics.py` | Added | 18 hand-checkable unit tests |
| `datasets/processed/ranking_model_evaluation.csv` | Regenerated | Final evaluation results |
| `datasets/processed/ranking_optimization_results.csv` | Added | Validation/test optimization results |
| `datasets/processed/ranking_optimization_grid.csv` | Added | Full 350-row validation grid |
| `datasets/processed/restaurant_ranking_features.csv` | Regenerated | Identical SHA-256 to the previous artifact |
| `ml/evaluation/PHASE_5_EVALUATION_REPORT.md` | Added | This report |

### 4.3 Backward compatibility

- Default `recommend_restaurants(...)` behavior is unchanged when `candidate_ids=None`; it still applies the city + budget filter.
- Default `recommend_hybrid(...)` and `recommend_advanced(...)` signatures remain usable.
- Baseline weights are unchanged:
  - Hybrid: content **0.40**, CF **0.60**.
  - Advanced: hybrid **0.50**, popularity **0.20**, rating **0.20**, recency **0.10**.
  - Contextual: base ranking **0.90**, cuisine context **0.10**.
- Local smoke tests ran successfully for `content_based.py`, `hybrid_recommendation.py`, and `advanced_ranking.py`.
- The original versions of the modified files are backed up outside the repository at `C:\Users\rahul\AppData\Local\Temp\bookmytable_backup_20261125_164526`.

---

## 5. Final Evaluation Results

### 5.1 Headline metrics

Executed with:

```powershell
.\venv\Scripts\python.exe ml\evaluation\evaluate_ranking_models.py
```

| Model | Evaluated Users | Precision@5 | Recall@5 | HitRate@5 | NDCG@5 | NDCG@5 95% CI |
|---|---:|---:|---:|---:|---:|---:|
| Hybrid | 17 | 0.0235 | 0.1176 | 0.1176 | **0.0624** | [0.0000, 0.1620] |
| Advanced | 17 | 0.0235 | 0.1176 | 0.1176 | 0.0455 | [0.0000, 0.1138] |
| Contextual | 17 | 0.0118 | 0.0588 | 0.0588 | 0.0228 | [0.0000, 0.0683] |

### 5.2 Before vs after

| Model | Old P@5 | Old R@5 | Old HR@5 | Old NDCG@5 | New P@5 | New R@5 | New HR@5 | New NDCG@5 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Hybrid | 0.0 | 0.0 | 0.0 | 0.0 | 0.0235 | 0.1176 | 0.1176 | 0.0624 |
| Advanced | 0.0 | 0.0 | 0.0 | 0.0 | 0.0235 | 0.1176 | 0.1176 | 0.0455 |
| Contextual | 0.0 | 0.0 | 0.0 | 0.0 | 0.0118 | 0.0588 | 0.0588 | 0.0228 |

The old zeros were a candidate-universe artifact. The new numbers are low but measurable.

### 5.3 Coverage

| Metric | Value |
|---|---:|
| Eligible users | 17 |
| Evaluated users | 17 |
| Users excluded for fewer than 5 candidates | 0 |
| Candidate Coverage | 1.0000 |
| Relevant Item Coverage | 1.0000 |
| Mean candidate pool | 39.82 |
| Candidate pool range | 38–41 |
| Candidate Universe Jaccard across models | 1.0000 |

Recommendation coverage:

| Model | Unique recommended active restaurants | Recommendation Coverage |
|---|---:|---:|
| Hybrid | 35 / 42 | 0.8333 |
| Advanced | 25 / 42 | 0.5952 |
| Contextual | 33 / 42 | 0.7857 |

### 5.4 Strict serving-context diagnostic

This is not the primary metric. It documents the product-side constraint that caused the old evaluation failure.

| Diagnostic | Value |
|---|---:|
| Active strong test labels in strict city + budget universe | 0 / 17 |
| Strict pool minimum | 2 |
| Strict pool median | 5.0 |
| Strict pool maximum | 8 |
| Users with fewer than 5 strict candidates | 8 / 17 |

The serving model cannot return five items for 8 of the 17 evaluated users, and it cannot return the held-out label for any of them. This is a data/product mismatch, not a ranking-model result.

### 5.5 Per-user hits

Only two users had a hit:

| User | Candidate Pool | Hybrid Hit | Hybrid NDCG | Advanced Hit | Advanced NDCG | Contextual Hit | Contextual NDCG |
|---|---:|---|---:|---|---:|---|---:|
| U038 | 38 | R021 | 0.4307 | R021 | 0.3869 | — | 0.0000 |
| U083 | 38 | R005 | 0.6309 | R005 | 0.3869 | R005 | 0.3869 |

The other 15 evaluated users had no hit and NDCG 0.0000 for all three models.

Full per-user table:

| User | Pool | Hybrid Hit | Advanced Hit | Contextual Hit | Hybrid NDCG | Advanced NDCG | Contextual NDCG |
|---|---:|---|---|---|---:|---:|---:|
| U001 | 39 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U003 | 40 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U006 | 41 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U009 | 41 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U013 | 38 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U035 | 41 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U038 | 38 | R021 | R021 | — | 0.4307 | 0.3869 | 0.0000 |
| U039 | 40 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U051 | 39 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U053 | 40 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U054 | 40 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U056 | 40 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U083 | 38 | R005 | R005 | R005 | 0.6309 | 0.3869 | 0.3869 |
| U084 | 41 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U086 | 41 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U096 | 41 | — | — | — | 0.0000 | 0.0000 | 0.0000 |
| U099 | 39 | — | — | — | 0.0000 | 0.0000 | 0.0000 |

### 5.6 Interpretation

- Hybrid has the highest test NDCG (0.0624), followed by Advanced (0.0455) and Contextual (0.0228).
- The differences are small and the bootstrap confidence intervals overlap. No model is statistically distinguishable on this split.
- HitRate is 2/17 for Hybrid and Advanced, and 1/17 for Contextual. The absolute numbers are low because only 17 users have a usable strong label and each has only one relevant item.
- The strict city + budget filter explains why the old evaluation was zero; it does not explain the low new numbers. The low new numbers reflect a small, noisy test set and weak feature signal, not an unreachable candidate universe.

---

## 6. Weight Optimization

### 6.1 Validation design

The optimizer never touches the test set during tuning.

```text
training data
  -> sort each user's interactions by timestamp
  -> hold out each user's latest interaction as validation label
  -> fit recommender and ranking features on the remaining 159 interactions
  -> keep validation users with an active strong label (>= 4)
     and positive fit history
```

Validation diagnostics:

| Item | Value |
|---|---:|
| Fit interactions | 159 |
| Held-out validation rows | 80 |
| Validation users with strong active labels | 13 |

### 6.2 Baseline validation

| Model | Precision@5 | Recall@5 | HitRate@5 | NDCG@5 |
|---|---:|---:|---:|---:|
| Hybrid | 0.0308 | 0.1538 | 0.1538 | 0.0971 |
| Advanced | 0.0308 | 0.1538 | 0.1538 | 0.0817 |
| Contextual | 0.0308 | 0.1538 | 0.1538 | 0.0783 |

### 6.3 Grid search

- Content weights: 0.2–0.8.
- Hybrid weights: 0.4–0.8.
- Popularity weights: 0.0–0.3.
- Rating weights: 0.0–0.3.
- Recency weight = remainder, constrained to `[0, 0.3]`.
- Cuisine context weight tuned separately on validation.
- **350 configurations** evaluated.
- Full grid saved to `datasets/processed/ranking_optimization_grid.csv`.

Best validation configuration:

| Parameter | Value |
|---|---:|
| Content weight | 0.60 |
| CF weight | 0.40 |
| Hybrid weight | 0.40 |
| Popularity weight | 0.30 |
| Rating weight | 0.00 |
| Recency weight | 0.30 |
| Cuisine context weight | 0.10 |
| Base ranking weight | 0.90 |

Validation performance of the selected configuration:

| Metric | Baseline Advanced | Selected Configuration | Change |
|---|---:|---:|---:|
| Precision@5 | 0.0308 | 0.0462 | +0.0154 |
| Recall@5 | 0.1538 | 0.2308 | +0.0769 |
| HitRate@5 | 0.1538 | 0.2308 | +0.0769 |
| NDCG@5 | 0.0817 | **0.1870** | **+0.1053** |

Paired bootstrap 95% CI for the NDCG@5 improvement: **[0.0000, 0.2674]**.

The lower bound is not above zero. The validation improvement is therefore **not statistically reliable** with 13 users.

### 6.4 Feature ablations (validation only)

| Configuration | Precision@5 | Recall@5 | HitRate@5 | NDCG@5 |
|---|---:|---:|---:|---:|
| Popularity only | 0.0615 | 0.3077 | 0.3077 | **0.2037** |
| Rating only | 0.0000 | 0.0000 | 0.0000 | 0.0000 |
| Recency only | 0.0154 | 0.0769 | 0.0769 | 0.0385 |
| Hybrid only | 0.0308 | 0.1538 | 0.1538 | 0.0971 |
| Hybrid + Popularity | 0.0154 | 0.0769 | 0.0769 | 0.0485 |
| Hybrid + Rating | 0.0308 | 0.1538 | 0.1538 | 0.0971 |
| Hybrid + Recency | 0.0154 | 0.0769 | 0.0769 | 0.0485 |
| Full baseline | 0.0308 | 0.1538 | 0.1538 | 0.0817 |
| Contextual baseline | 0.0308 | 0.1538 | 0.1538 | 0.0783 |

The popularity-only ablation has the highest validation NDCG (0.2037). This is a warning that the current hybrid and ranking features carry weak signal. It was **not adopted** because:

- it is a feature ablation that removes the hybrid ranking, not a weight configuration;
- it was not part of the approved weight-tuning grid;
- it has no test evidence;
- adopting it would change recommendation behavior beyond the approved scope.

The rating-only ablation scores zero, consistent with the selected grid configuration assigning rating weight 0.00.

### 6.5 Test check and adoption decision

The validation-selected configuration was evaluated once on the test split after selection:

| Model / Configuration | Test NDCG@5 |
|---|---:|
| Hybrid baseline | 0.0624 |
| Advanced baseline | 0.0455 |
| Contextual baseline | 0.0228 |
| Advanced validation-selected | **0.0000** |
| Contextual validation-selected | **0.0000** |

Adoption rule: adopt only if the validation paired-bootstrap lower bound is above zero. It is not. Therefore:

- **Selected configuration adopted: No.**
- **Baseline weights retained: Yes.**
- The test check is reported as a post-selection diagnostic only; it was not used to choose weights.
- The test result also fails the non-regression sanity check (0.0000 < 0.0455), reinforcing the decision.

Baseline test metrics in `ranking_optimization_results.csv` exactly match `ranking_model_evaluation.csv` (verified to 1e-12).

---

## 7. Leakage and Consistency Verification

### 7.1 Automated checks

| Check | Result |
|---|---|
| Train/test user–restaurant overlap | 0 |
| Test timestamp older than latest train timestamp | 0 users |
| Saved ranking features match training-data recomputation | Exact match |
| Regenerated feature CSV SHA-256 | Identical to previous artifact |
| Scored candidate IDs equal shared universe | Exact set equality for every user |
| Public `recommend_hybrid` top-5 equals shared table | Exact match for every user |
| Public `recommend_advanced` top-5 equals shared table | Exact match for every user |
| NaN or infinite scores | None |
| Duplicate restaurant IDs in top-5 | None |
| Inactive or unknown restaurant IDs in top-5 | None |
| Training-history items in top-5 | None |
| Candidate universe Jaccard across models | 1.0000 |
| Output CSV NaN/inf values | None |

### 7.2 Unit tests

`tests/test_ranking_metrics.py` contains 18 hand-checkable tests covering:

- Precision, Recall, HitRate, and NDCG against manually calculated values;
- duplicate and short-list rejection;
- duplicate ground-truth collapse by maximum weight;
- inclusive relevance threshold;
- candidate universe and strict-context universe construction;
- deterministic top-K tie-breaking;
- recommendation validation;
- coverage calculation;
- leakage and temporal-order checks;
- bootstrap confidence intervals.

Executed result: **18 tests passed**.

### 7.3 Independent verification

A separate verification script recomputed every per-user metric from the scored tables and compared the result with the saved CSV. All aggregate metrics matched to floating-point tolerance. It also confirmed:

- the optimization CSV's baseline test rows match the evaluation CSV;
- the validation-selected test rows have NDCG 0.0 and `Adopted=False`;
- baseline rows have `Adopted=True`;
- the 350-row grid has finite numeric values.

---

## 8. Limitations

1. **Small evaluation set.** Only 17 of 80 test users have an active strong label. Each has one relevant item. Confidence intervals are wide and all overlap.
2. **Synthetic data provenance.** The processed 100-user dataset was generated independently of city and budget. The only generator in the repository is a 6-user toy; the generator that produced the processed data is absent. This limits how much the results can be generalized.
3. **Serving filter mismatch remains a product issue.** The strict city + budget filter returns 2–8 candidates for the evaluated users. The new evaluation measures ranking quality on a larger universe; it does not make the serving filter return more items. A product decision is still needed if five recommendations are required in every context.
4. **`average_party_size` is effectively unused.** `split_data.py` does not carry `party_size`, so the ranking feature is zero and contributes no signal.
5. **Single temporal split.** There is no cross-validation or multiple holdout windows. The optimizer's validation set has only 13 users.
6. **Weak feature signal.** Popularity-only outperforms the tuned hybrid configuration on validation, and rating-only scores zero. The current features may not be predictive enough for reliable weight tuning.
7. **No online evaluation.** These are offline metrics. No A/B test or booking outcome data was used.
8. **Test used once, after selection.** The test result is a post-selection check, not an unbiased estimate from a separate final holdout. It is reported for transparency and does not drive weight selection.

---

## 9. Phase 5 Step 4 Status

**Complete.**

What is now true:

- The zero-metric bug is fixed at its root, not by lowering the relevance threshold.
- Hybrid, Advanced, and Contextual are evaluated on the same users, the same relevance labels, and the same candidate universe.
- The evaluation includes candidate coverage, recommendation coverage, evaluated users, and a strict serving-context diagnostic.
- Leakage checks pass.
- The optimizer tunes only on a training-derived validation split.
- The validation-selected weights were not adopted because the evidence is not reliable.
- Baseline weights and serving behavior are preserved.
- The final evaluation and optimization CSVs are generated from executed runs.

The remaining low absolute metrics are a data and feature limitation, not an evaluation-protocol failure.

---

## 10. Reproduction

Run from the project root:

```powershell
# 1. Unit tests
.\venv\Scripts\python.exe tests\test_ranking_metrics.py

# 2. Rebuild ranking features (optional; output should be identical)
.\venv\Scripts\python.exe ml\features\build_ranking_features.py

# 3. Backward-compatibility smoke tests
.\venv\Scripts\python.exe ml\models\content_based.py
.\venv\Scripts\python.exe ml\models\hybrid_recommendation.py
.\venv\Scripts\python.exe ml\models\advanced_ranking.py

# 4. Final evaluation
.\venv\Scripts\python.exe ml\evaluation\evaluate_ranking_models.py

# 5. Weight optimization
.\venv\Scripts\python.exe ml\evaluation\optimize_ranking_weights.py
```

Expected outputs:

| File | Contents |
|---|---|
| `datasets/processed/ranking_model_evaluation.csv` | Final model metrics, coverage, CIs, relevance threshold |
| `datasets/processed/ranking_optimization_results.csv` | Validation baseline, ablations, top grid rows, selected config, test check |
| `datasets/processed/ranking_optimization_grid.csv` | Full 350-row validation grid |

---

## Appendix A — Baseline weights retained

```text
Hybrid:
  content_weight = 0.40
  cf_weight      = 0.60

Advanced:
  hybrid_weight     = 0.50
  popularity_weight = 0.20
  rating_weight     = 0.20
  recency_weight    = 0.10

Contextual:
  base_ranking_weight    = 0.90
  cuisine_context_weight = 0.10
```

## Appendix B — Metric formulas

```text
Precision@K = hits@K / K
Recall@K    = hits@K / |relevant|
HitRate@K   = 1 if hits@K > 0 else 0
DCG@K       = sum_{i=1..K} gain_i / log2(i + 1)
NDCG@K      = DCG@K / IDCG@K
IDCG@K      = sum_{i=1..min(|relevant|, K)} 1 / log2(i + 1)
```

Binary gain: `gain_i = 1` if the item at rank `i` is relevant, else `0`.

Candidate Coverage = users with at least K candidates / eligible users.

Recommendation Coverage = unique recommended active restaurants / 42.

## Appendix C — Output file schemas

`ranking_model_evaluation.csv`:

```text
Model, Evaluated_Users, Eligible_Users, PRECISION@5, RECALL@5,
HIT_RATE@5, NDCG@5, NDCG@5_CI_Low, NDCG@5_CI_High,
Candidate_Coverage, Relevant_Item_Coverage, Recommendation_Coverage,
Unique_Recommended_Items, Mean_Candidate_Pool,
Candidate_Universe_Jaccard, Relevance_Threshold
```

`ranking_optimization_results.csv`:

```text
Stage, Model, Configuration, Content_Weight, CF_Weight,
Hybrid_Weight, Popularity_Weight, Rating_Weight, Recency_Weight,
Cuisine_Context_Weight, Evaluated_Users, Precision@5, Recall@5,
HitRate@5, NDCG@5, Selected, Adopted, Notes
```

`ranking_optimization_grid.csv`:

```text
Grid_Rank, Content_Weight, CF_Weight, Hybrid_Weight,
Popularity_Weight, Rating_Weight, Recency_Weight,
Evaluated_Users, Precision@5, Recall@5, HitRate@5, NDCG@5
```
