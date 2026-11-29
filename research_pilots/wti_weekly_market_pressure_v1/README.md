# CHAOS F1 — WTI weekly forward realized volatility

This isolated pilot stays on `feat/f1-wti-weekly-market-pressure-v1`; it does not modify `main-phase2`, the frozen CHAOS baselines, or `experiments/**`.

## Frozen target and source clock

The target is four-week forward realized volatility of weekly WTI Cushing spot prices (`WCOILWTICO`):

`sqrt(sum((ln(P[t+j] / P[t+j-1]))^2 for j=1..4))`

It is a market-turbulence proxy, not a verified physical disruption, causal effect, or directional price forecast. A decision cut is 00:00 UTC on the first Monday strictly after the verified EIA WPSR release date. Date-only EIA/ALFRED vintages are admitted only when their release date is strictly earlier than the decision date. Same-day values are excluded. No imputation, interpolation, revised-value substitution, or blind forward-fill is allowed.

## Full panel-build stage

`f1-wti-weekly-panel-build.yml` reads the previously successful FRED/ALFRED initial-release artifact (`run 46191817127`, artifact `15281384773`) and verifies its report scope, output type 4, contiguous real-time windows, per-file byte counts, SHA-256 values, and observation counts before reuse. This avoids another FRED request and does not require another API-key use.

The workflow independently retrieves every EIA WPSR archive issue in the frozen 2012-01-01 through 2026-11-28 issue-date range. The archive index's release-date entry (encoded in the issue URL) is the canonical publication date; page-level date text is preserved as an audit claim and cannot silently override it. The current-week ending date is accepted only when the headers in mandatory Table 1 and Table 4 agree. This handles stale or malformed page headings while remaining fail-closed when the two source tables disagree or either required table is unreadable. Table 1 and Table 4 columns are mapped using each issue's date headers rather than fixed column positions. Table 11 is retained only where published. Raw responses remain in the workflow artifact, not in Git.

The panel retains source-native dates and availability precision, derives weekly changes only when the prior issue was already public by the current decision cut, and checks all EIA/FRED feature timestamps against each decision. Missing weeks remain missing. Core EIA features and macro features must meet the 95% coverage gate; at least 95% of the indexed EIA issue history must pass schema validation; and at least 250 complete common decision origins are required before model comparison.

## Model comparison protocol

When and only when the panel gate passes, the pipeline compares persistence and AR(1) single-series baselines with predeclared EIA, macro, level, weekly-change, and combined ridge-regression feature sets. Every candidate is evaluated on identical rolling out-of-sample decision origins. The first half of OOS predictions is used to select one baseline and one multivariate candidate. The final half is held out for confirmation; it is not used to rank candidates. The advancement gate requires at least 20 OOS origins in each stage and a positive lower 95% moving-block-bootstrap bound (four-week blocks) for MAE improvement on the untouched holdout.

This is a predictive comparison, not a formal Granger-causality result. A successful workflow does not activate Engine 2 or authorize production. If source, coverage, schema, or sample gates fail, the report records the blocker and no P4 experiment is run.

## Replay

After downloading the pinned source-intake artifact into `artifacts/fred_source_cache`:

```bash
python research_pilots/wti_weekly_market_pressure_v1/f1_wti_panel_pipeline.py \
  --start-date 2012-01-01 \
  --end-date 2026-11-28 \
  --fred-cache-dir artifacts/fred_source_cache \
  --output artifacts/f1_wti_panel_pipeline \
  --workers 4
```

Every run records the GitHub run ID, commit SHA, artifact SHA-256, raw-source SHA-256 digests, and replay command.
