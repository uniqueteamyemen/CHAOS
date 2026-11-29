# CHAOS F1 WTI — One-Shot Closure v2

## Scope and immutable boundaries

This isolated closure run is based on `feat/f1-wti-weekly-market-pressure-v1@57fb3846bb65a2c9db8cfb5b812d11d3a3275e85` and runs only on `experiment/f1-wti-weekly-closure-v2`. It does not modify `main-phase2`, the reference branch, or any `experiments/**`, `p2_b_benchmark/**`, or `p1_4_validation/**` paths.

The target remains four-week forward realized volatility of weekly WTI Cushing spot prices (`WCOILWTICO`):

`sqrt(sum((ln(P[t+j] / P[t+j-1]))^2 for j=1..4))`

The target, EIA decision clock, strict `As-Of < decision_date` rules, and label maturity requirement are unchanged. No P4 run, Engine 2 activation, or production authorization is part of this workflow.

## Frozen input artifacts

- FRED/ALFRED initial-release data: run `46196942194`, artifact `15284092334`, `output_type=4`, report SHA-256 `cc699704b4f9c39fd1bfaefff197ca1755c741c950dbfcdac193bb2782bdbf5f`.
- EIA WPSR archive: run `46224784795`, artifact `15295746412`, source commit `57fb3846bb65a2c9db8cfb5b812d11d3a3275e85`, 776/776 issues read. The inner dataset bundle SHA-256 is `9c2bfdf9efd93a35d23acfed4b0ae16be46ae6eadebcacd89af7e57e7798167e`.
- The closure workflow verifies the archived manifests, report hashes, every FRED raw file, every EIA archive/page/Table 1/Table 4 digest, and the EIA bundle before processing. It does not make live EIA or FRED requests.

The pinned WTI series currently ends at observation date **2026-09-04**; the DGS10 source reaches **2026-11-25**, and EIA issues reach **2026-11-25** (the requested archive range ends 2026-11-28). The pipeline reports this actual source coverage and does not impute or extend WTI through November. Forward target labels consequently stop when four future WTI weeks are no longer available.

## Stable origin identity and sample treatment

Each archived weekly origin is identified by:

`SHA256(F1_WTI_ORIGIN_V1|week_end_date|eia_release_date|issue_date)`

Origins with the same `decision_date` are retained separately and are never split between selection and confirmatory holdout. Duplicate `week_end_date` vintages are retained as distinct origins. Predictions, common-origin checks, chronological ordering, and paired moving-block bootstrap are keyed by `origin_id` and ordered by `decision_date`, `week_end_date`, and `origin_id`.

## Frozen predictors and baselines

No raw EIA level, DGS10 level, or DTWEXBGS feature is used in a candidate model. The only multivariate feature families are:

- `eia_core_changes`: four predeclared one-week changes in commercial crude stocks, Cushing crude stocks, crude refinery inputs, and total products supplied.
- `macro_core_changes`: `fred_dgs10_delta_1w` and its absolute value, each derived only from DGS10 releases strictly before the decision cut.
- `core_eia_plus_macro_changes`: the six features above.
- The paired `AR1_plus_*` versions add `latest_matured_target_lag`.

Single-series baselines are persistence, AR(1), and `AR_recent_rv`, which uses only the latest four weeks of realized WTI variation available before the decision cut.

Ridge regularization is selected from the frozen grid `[1.0, 10.0, 50.0, 200.0]` by a chronological internal validation split inside each matured outer-training window. OOS and confirmatory holdout observations are never used for alpha selection.

## One-shot decision rule

The first approximately half of common OOS origins is selection; the remainder is untouched confirmatory holdout. Splits occur only between `decision_date` groups. A multivariate candidate advances only when it beats the strongest of the three single-series baselines in selection and the paired four-week moving-block-bootstrap `CI95 lower bound` for MAE improvement is strictly greater than zero on the confirmatory holdout.

The workflow runs once after code and regression tests pass. It uploads `f1_wti_pipeline_report.json`, the data bundle, panel build audit, rolling OOS results, and checksums. A final `NO_CONFIRMED_MULTIVARIATE_OOS_GAIN` decision closes the WTI path: no further tuning or rerun is allowed. This result does not launch P4 or Engine 2.

## Replay

The final GitHub Actions artifact includes the exact replay command, `run_id`, commit SHA, data bundle SHA-256, source artifact IDs/digests, panel and OOS counts, all selection/holdout MAE and RMSE values, and the paired bootstrap confidence interval.