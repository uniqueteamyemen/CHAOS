# F1 — WTI weekly forward realized volatility

This is an isolated research pilot on `feat/f1-wti-weekly-market-pressure-v1`, based on
`main-phase2@1042c68e6499eaaf3a5d386bd212e5a0aeaf4497`.

## Frozen target

One continuous target: four-week forward realized volatility of weekly WTI spot prices,
computed as the square root of the sum of four squared weekly log returns.

It is a market-turbulence proxy. It is not a labeled physical disruption, a causal effect,
or a directional price forecast.

## First executable step

The source-intake workflow samples the official EIA WPSR archive across 2012–2026,
retaining original Table 1 and Table 4 CSV snapshots, plus Table 11 where an issue still publishes that legacy table. It probes
FRED/ALFRED using `output_type=4` (initial-release observations only) and an explicit real-time range aligned with the requested observation dates. When FRED's 2,000-vintage output limit is exceeded, the probe bisects the date interval into contiguous nonoverlapping windows and merges the initial-release observations; and records whether
GDELT and NOAA feeds are reachable. It does not build a feature panel or run P4.

The workflow requires a GitHub Actions secret named `FRED_API_KEY`. When it is missing,
the run records `BLOCKED_CREDENTIAL`; it never falls back to current revised FRED values.

## As-Of and stage boundaries

- EIA issue date and exact publication time are recorded separately. No exact time is invented.
- FRED vintage dates remain date-precision metadata; the F1 contract uses a conservative
  weekly decision cut after the source release date rather than guessing an intraday time.
- GDELT's latest 15-minute feed and NOAA's latest GHCN version are availability probes only;
  they do not establish complete historical vintages.
- Raw source snapshots are uploaded as workflow artifacts, never committed into Git.
- No missing-week fill, interpolation, or blind forward-fill.
- No P4/Granger run occurs in this source-intake step. P3/P4/P5/P6 and the Engine 1 handoff
  remain required before formal Engine 2 activation.

## Required evidence

The workflow artifact contains the source-intake report, raw sample issue snapshots,
series-level date coverage, source URLs, retrieval timestamps, byte sizes, and SHA-256
digests. A successful Actions job means the probe code ran; only the report's own status
determines whether source readiness passed.
