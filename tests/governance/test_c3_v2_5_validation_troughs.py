from __future__ import annotations

import numpy as np

from p1_4_validation.c3.causal_multiscale_v25 import CausalMultiScaleReversalDetector
from p1_4_validation.c3.run_c3_v2_5_validation_troughs import _stress_seed


def _detector():
    return CausalMultiScaleReversalDetector(
        windows=(3, 6),
        baseline_points=24,
        guard_points=2,
        initial_quiet_points=40,
        confirm_points=2,
    )


def test_reversal_component_is_causal_and_prefix_replayable():
    rng = np.random.default_rng(52025)
    values = 5.0 + rng.normal(0.0, 0.012, 240)
    values[105:] -= 0.85
    detector = _detector()
    scored = detector.score_trace(values)
    assert scored["status"] == "OK"
    assert scored["reversal_component"]["enabled"] is True
    assert any(float(row.get("score_turn_down", 0.0)) > 0.0 for row in scored["scores"])

    full = detector.detect(values, threshold=3.0)
    down_hits = [hit for hit in full["hits"] if int(hit["sign"]) == -1]
    assert down_hits
    for hit in down_hits:
        index = int(hit["index"])
        prefix = detector.detect(values[:index + 1], threshold=3.0)
        assert any(
            int(item["index"]) == index and int(item["sign"]) == -1
            for item in prefix["hits"]
        )


def test_reversal_zero_scale_safety_does_not_emit_nonfinite_scores():
    detector = _detector()
    result = detector.score_trace(np.full(200, 5.0))
    assert result["status"] == "NOT_ELIGIBLE"
    assert result["zero_scale_points"] > 0
    assert all(
        np.isfinite(float(row["score_down"]))
        for row in result.get("scores", [])
    )


def test_phase_seed_is_stable_and_separated():
    args = (
        "f81a4e802e62ff5effaeae2240d1f3835d2e3650037887cdea4aaf79816959c1",
        "UNRATE",
        1,
        "block_bootstrap_stress",
        17,
        "CHAOS:C3_V2_5_VALIDATION_TROUGHS_2000X2_V1_PREREG_20261128",
    )
    first = _stress_seed(*args)
    assert first == _stress_seed(*args)
    assert first != _stress_seed(*args[:3], "holdout", *args[4:])
    assert first != _stress_seed(*args[:3], "development", *args[4:])

def test_focus_prefix_replay_uses_prefix_eligibility_not_full_series_minimum():
    from p1_4_validation import injection_runner
    from p1_4_validation.c3.run_c3_v2_5_validation_troughs import (
        _prefix_replay_focus,
    )

    rng = np.random.default_rng(53025)
    values = rng.normal(0.0, 0.20, 220)
    values[40:78] += 8.0
    values[78:] += 16.0

    # Full operational detection retains the legacy 150-observation minimum.
    full = injection_runner.focus_reset_rearm(
        values, threshold=10.0, frequency="Weekly", max_events=12,
    )
    assert full["status"] == "OK"
    assert [int(hit["detection_index"]) for hit in full["hits"][:2]] == [40, 78]

    # The prefix replay at t=78 contains 79 points, so the 150-point
    # full-series eligibility gate must not suppress a causal replay.
    assert _prefix_replay_focus(
        values,
        [{"index": int(hit["index"]), "sign": int(hit["sign"])} for hit in full["hits"]],
        10.0,
        "Weekly",
    ) == len(full["hits"])

