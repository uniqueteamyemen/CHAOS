from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from p1_4_validation import injection_runner as injection
from p1_4_validation.c3 import run_c3_v2_2_equal_risk_evaluation as c3
from p1_4_validation.c3.causal_multiscale_adaptive import (
    CausalMultiScaleExcursionDetector,
    CausalMultiScaleFlowDetector,
)
from p1_4_validation.c3.causal_multiscale_v25 import CausalMultiScaleReversalDetector

PROTOCOL_PATH = Path("p1_4_validation/c3/c3_v2_5_validation_troughs_preregistration.json")
OUT_NAME = "C3_V2_5_VALIDATION_EVALUATION.json"
MANIFEST_NAME = "C3_V2_5_VALIDATION_MANIFEST.json"

REF = "Causal MultiScale v2.4 Reference"
V25 = "Causal MultiScale v2.5 Reversal-Aware"
HUBER = "Post-Quiet Huber + MAD"
FOCUS = "FOCuS legacy (WCOILBRENTEU reference only)"
ARMS = (REF, V25, HUBER)
OIL = "WCOILBRENTEU"
SERIES = ("UNRATE", "PAYEMS", "ICSA", OIL)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        c3.clean(value), ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    ).encode("utf-8") + b"\n"


def _stress_seed(
    tape_sha: str, series_id: str, ar_order: int, phase: str,
    replicate: int, namespace: str,
) -> int:
    identity = (
        f"{namespace}:{tape_sha}:{series_id}:{int(ar_order)}:"
        f"{phase}:{int(replicate)}"
    )
    return int.from_bytes(hashlib.sha256(identity.encode("utf-8")).digest()[:8], "big")


def _detector_for_series(protocol: dict, series_id: str, *, reversal: bool = False):
    cfg = protocol["series_parameters"][series_id]
    args = {
        "windows": tuple(int(v) for v in cfg["windows"]),
        "baseline_points": int(cfg["baseline_points"]),
        "guard_points": int(cfg["guard_points"]),
        "initial_quiet_points": int(cfg["initial_quiet_points"]),
        "confirm_points": int(cfg["confirm_points"]),
    }
    if cfg["representation"] == "level":
        if reversal and series_id == "UNRATE":
            return CausalMultiScaleReversalDetector(**args)
        return CausalMultiScaleExcursionDetector(**args)
    if cfg["representation"] == "first_difference":
        return CausalMultiScaleFlowDetector(
            **args, rearm_quiet_points=int(cfg["rearm_quiet_points"])
        )
    raise ValueError(f"C3_V2_5_UNKNOWN_REPRESENTATION:{series_id}")


def _valid(scores: list[Any]) -> list[float]:
    output = []
    for value in scores:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number):
            output.append(number)
    return output


def _calibrate_continuous(
    scores: list[Any], grid: list[float], *, dev_gate: float, min_valid: int,
) -> dict[str, Any]:
    valid = _valid(scores)
    if len(valid) < min_valid:
        return {
            "status": "INCONCLUSIVE",
            "reason": "INSUFFICIENT_VALID_DEVELOPMENT_REPLICATES",
            "valid_replicates": len(valid),
            "frozen_threshold": None,
            "grid": [],
        }
    rows = []
    for threshold in sorted({float(v) for v in grid}):
        alarms = sum(value >= threshold for value in valid)
        stats = c3.wilson_stats(int(alarms), len(valid))
        point = {"threshold": threshold, **stats}
        rows.append(point)
        upper = stats.get("wilson_upper_95_one_sided")
        if upper is not None and float(upper) <= float(dev_gate):
            return {
                "status": "CALIBRATED",
                "frozen_threshold": threshold,
                "development": point,
                "grid": rows,
                "selection_rule": "lowest preregistered threshold with Development Wilson U95 <= 0.085",
            }
    return {
        "status": "NOT_CALIBRATABLE",
        "reason": "NO_THRESHOLD_MET_DEVELOPMENT_WILSON_GATE",
        "valid_replicates": len(valid),
        "frozen_threshold": None,
        "grid": rows,
    }


def _evaluate_holdout(
    scores: list[Any], frozen: float | None, *, hold_gate: float, min_valid: int,
) -> dict[str, Any]:
    if frozen is None:
        return {
            "status": "NOT_RUN_NO_DEVELOPMENT_THRESHOLD",
            "evaluated": False,
            "holdout_retuning": False,
        }
    valid = _valid(scores)
    alarms = sum(value >= float(frozen) for value in valid)
    stats = c3.wilson_stats(int(alarms), len(valid))
    if len(valid) < min_valid:
        status = "INCONCLUSIVE"
    elif stats.get("wilson_upper_95_one_sided") is not None and (
        float(stats["wilson_upper_95_one_sided"]) <= float(hold_gate)
    ):
        status = "PASS"
    else:
        status = "FAIL"
    return {
        "status": status,
        "evaluated": True,
        **stats,
        "frozen_threshold": float(frozen),
        "holdout_retuning": False,
    }


def _risk_status(dev: dict, hold: dict) -> str:
    if dev.get("status") != "CALIBRATED":
        return "NOT_CALIBRATABLE_OR_INCONCLUSIVE"
    if hold.get("status") == "PASS":
        return "VALIDATED"
    if hold.get("status") == "FAIL":
        return "NOT_VALIDATED"
    return "INCONCLUSIVE"


def _focus_alarm(trace: np.ndarray, threshold: float, frequency: str) -> bool | None:
    result = injection.focus_reset_rearm(
        trace, threshold=float(threshold), quiet_points=40,
        frequency=frequency, max_events=12,
    )
    if result.get("status") != "OK":
        return None
    return bool(result.get("hits"))


def _calibrate_focus(
    dev_scores: dict[str, list[Any]],
    hold_scores: dict[str, list[Any]],
    grid: list[float], *, dev_gate: float, hold_gate: float, min_valid: int,
) -> dict[str, Any]:
    rows = []
    selected = None
    for threshold in sorted(float(v) for v in grid):
        values = [float(v) for v in dev_scores.get(f"{threshold:.6f}", []) if v is not None]
        if len(values) < min_valid:
            return {
                "development_status": "INCONCLUSIVE",
                "development": {},
                "development_grid": rows,
                "frozen_threshold": None,
                "holdout": {"status": "NOT_RUN_NO_DEVELOPMENT_THRESHOLD", "evaluated": False},
                "risk_validation_status": "INCONCLUSIVE",
                "threshold_grid": grid,
            }
        alarms = sum(bool(v) for v in values)
        stats = c3.wilson_stats(int(alarms), len(values))
        point = {"threshold": threshold, **stats}
        rows.append(point)
        upper = stats.get("wilson_upper_95_one_sided")
        if upper is not None and float(upper) <= float(dev_gate):
            selected = point
            break
    if selected is None:
        return {
            "development_status": "NOT_CALIBRATABLE",
            "development": rows[-1] if rows else {},
            "development_grid": rows,
            "frozen_threshold": None,
            "holdout": {"status": "NOT_RUN_NO_DEVELOPMENT_THRESHOLD", "evaluated": False},
            "risk_validation_status": "NOT_CALIBRATABLE_OR_INCONCLUSIVE",
            "threshold_grid": grid,
        }
    frozen = float(selected["threshold"])
    values = [float(v) for v in hold_scores.get(f"{frozen:.6f}", []) if v is not None]
    alarms = sum(bool(v) for v in values)
    stats = c3.wilson_stats(int(alarms), len(values))
    if len(values) < min_valid:
        status = "INCONCLUSIVE"
    elif stats.get("wilson_upper_95_one_sided") is not None and (
        float(stats["wilson_upper_95_one_sided"]) <= float(hold_gate)
    ):
        status = "PASS"
    else:
        status = "FAIL"
    hold = {
        "status": status, "evaluated": True, **stats,
        "frozen_threshold": frozen, "holdout_retuning": False,
    }
    return {
        "development_status": "CALIBRATED",
        "development": selected,
        "development_grid": rows,
        "frozen_threshold": frozen,
        "holdout": hold,
        "risk_validation_status": (
            "VALIDATED" if status == "PASS" else
            "NOT_VALIDATED" if status == "FAIL" else "INCONCLUSIVE"
        ),
        "threshold_grid": grid,
        "holdout_opened_only_at_development_selected_threshold": True,
        "shared_null_paths": True,
    }


def _generate_phase_scores(
    *,
    series_id: str,
    values: np.ndarray,
    tape_sha: str,
    model: dict,
    phase: str,
    replicates: int,
    namespace: str,
    reference_detector,
    reversal_detector,
    frequency: str,
    focus_grid: list[float],
    selected_focus_threshold: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    scores: dict[str, Any] = {REF: [], V25: [], HUBER: []}
    if series_id == OIL:
        focus_keys = (
            [f"{float(value):.6f}" for value in focus_grid]
            if phase == "development" else
            ([f"{float(selected_focus_threshold):.6f}"] if selected_focus_threshold is not None else [])
        )
        scores[FOCUS] = {key: [] for key in focus_keys}

    seeds: list[int] = []
    seed_material: list[str] = []
    for replicate in range(int(replicates)):
        seed = c3.deterministic_seed(
            tape_sha, series_id, int(model["order"]), phase, replicate,
            namespace=namespace,
        )
        seeds.append(int(seed))
        seed_material.append(f"{phase}:{replicate}:{seed}")
        trace = c3.generate_ar_null_trace(
            model, values[:c3.QUIET_POINTS], int(values.size), int(seed)
        )
        reference = reference_detector.score_trace(trace)
        ref_score = reference.get("max_confirmed_score") if reference.get("status") == "OK" else None
        scores[REF].append(ref_score)
        if series_id == "UNRATE":
            reversal = reversal_detector.score_trace(trace)
            v25_score = reversal.get("max_confirmed_score") if reversal.get("status") == "OK" else None
        else:
            v25_score = ref_score
        scores[V25].append(v25_score)
        scores[HUBER].append(c3.huber_max_statistic(trace, "mad"))

        if series_id == OIL:
            for key in focus_keys:
                value = _focus_alarm(trace, float(key), frequency)
                scores[FOCUS][key].append(None if value is None else float(value))

        if (replicate + 1) % 250 == 0:
            print(
                f"C3_V2_5_NULL_PROGRESS series={series_id} phase={phase} "
                f"completed={replicate + 1}/{replicates}",
                flush=True,
            )
    ledger = {
        "phase": phase,
        "replicate_count": len(seeds),
        "first_seed": seeds[0] if seeds else None,
        "last_seed": seeds[-1] if seeds else None,
        "seed_ledger_sha256": _sha256("\n".join(seed_material).encode("utf-8")),
        "seed_phase_disjoint_identity": True,
    }
    return scores, ledger


def _normalize_hits(hits: list[dict], detector_name: str, size: int) -> list[dict]:
    output = []
    for source in hits:
        index = source.get("index", source.get("detection_index"))
        sign = source.get("sign", source.get("direction"))
        if isinstance(index, bool) or not isinstance(index, (int, np.integer)):
            raise ValueError(f"C3_V2_5_INVALID_HIT_INDEX:{detector_name}")
        if isinstance(sign, bool) or int(sign) not in (-1, 1):
            raise ValueError(f"C3_V2_5_INVALID_HIT_SIGN:{detector_name}")
        if not 0 <= int(index) < size:
            raise ValueError(f"C3_V2_5_HIT_INDEX_OUT_OF_RANGE:{detector_name}:{index}")
        output.append({"index": int(index), "sign": int(sign), "score": source.get("score")})
    output.sort(key=lambda row: (row["index"], row["sign"]))
    return output


def _prefix_replay_multi(detector, values: np.ndarray, hits: list[dict], threshold: float) -> int:
    for hit in hits:
        index = int(hit["index"])
        replay = detector.detect(values[:index + 1], threshold=float(threshold))
        if replay.get("status") != "OK" or not any(
            int(item["index"]) == index and int(item["sign"]) == int(hit["sign"])
            for item in replay.get("hits", [])
        ):
            raise ValueError(f"C3_V2_5_MULTI_NO_LOOKAHEAD_PREFIX_REPLAY_FAILED:{index}")
    return len(hits)


def _prefix_replay_huber(values: np.ndarray, hits: list[dict], threshold: float) -> int:
    for hit in hits:
        index = int(hit["index"])
        replay = c3.post_quiet_huber_detector(
            values[:index + 1], scale_mode="mad", quiet_points=40,
            threshold=float(threshold), return_score_trace=False,
        )
        prefix_hits = _normalize_hits(replay.get("hits", []), HUBER, index + 1)
        if replay.get("status") != "OK" or not any(
            row["index"] == index and row["sign"] == hit["sign"] for row in prefix_hits
        ):
            raise ValueError(f"C3_V2_5_HUBER_NO_LOOKAHEAD_PREFIX_REPLAY_FAILED:{index}")
    return len(hits)


def _prefix_replay_focus(
    values: np.ndarray, hits: list[dict], threshold: float, frequency: str,
) -> int:
    for hit in hits:
        index = int(hit["index"])
        replay = injection.focus_reset_rearm(
            values[:index + 1], threshold=float(threshold),
            quiet_points=40, frequency=frequency, max_events=12,
            # Prefix replay intentionally stops at the detection index. Do not
            # re-apply the 150-point full-series eligibility gate here; the
            # causal detector only needs 40 calibration points plus one score.
            min_series_length=41,
        )
        prefix_hits = _normalize_hits(replay.get("hits", []), FOCUS, index + 1)
        if replay.get("status") != "OK" or not any(
            row["index"] == index and row["sign"] == hit["sign"] for row in prefix_hits
        ):
            raise ValueError(f"C3_V2_5_FOCUS_NO_LOOKAHEAD_PREFIX_REPLAY_FAILED:{index}")
    return len(hits)


def _detect_arm(
    detector_name: str, *, values: np.ndarray, threshold: float,
    reference_detector, reversal_detector, frequency: str,
) -> tuple[list[dict], str, dict, int]:
    if detector_name == REF:
        result = reference_detector.detect(values, threshold=float(threshold))
        hits = _normalize_hits(result.get("hits", []), detector_name, len(values))
        replayed = _prefix_replay_multi(reference_detector, values, hits, threshold)
    elif detector_name == V25:
        result = reversal_detector.detect(values, threshold=float(threshold))
        hits = _normalize_hits(result.get("hits", []), detector_name, len(values))
        replayed = _prefix_replay_multi(reversal_detector, values, hits, threshold)
    elif detector_name == HUBER:
        result = c3.post_quiet_huber_detector(
            values, scale_mode="mad", quiet_points=40,
            threshold=float(threshold), return_score_trace=False,
        )
        hits = _normalize_hits(result.get("hits", []), detector_name, len(values))
        replayed = _prefix_replay_huber(values, hits, threshold)
    elif detector_name == FOCUS:
        result = injection.focus_reset_rearm(
            values, threshold=float(threshold), quiet_points=40,
            frequency=frequency, max_events=12,
        )
        hits = _normalize_hits(result.get("hits", []), detector_name, len(values))
        replayed = _prefix_replay_focus(values, hits, threshold, frequency)
    else:
        raise ValueError(f"C3_V2_5_UNKNOWN_ARM:{detector_name}")
    return hits, str(result.get("status", "UNKNOWN")), c3.clean(result), replayed


def _historical_for_series(
    *,
    series_id: str,
    rows: list[dict],
    values: np.ndarray,
    events: list[dict],
    calibration: dict[str, dict],
    reference_detector,
    reversal_detector,
) -> tuple[list[dict], dict[str, dict]]:
    output_rows: list[dict] = []
    unmatched: dict[str, dict] = {}
    frequency = rows[0]["frequency"] if rows else ""
    applicable = (REF, V25, HUBER) + ((FOCUS,) if series_id == OIL else ())
    for detector_name in applicable:
        arm = calibration[detector_name]
        threshold = arm.get("frozen_threshold")
        if threshold is None:
            hits, status, metadata, replayed = [], "ABSTAIN", {
                "reason": "NO_DEVELOPMENT_CALIBRATED_THRESHOLD"
            }, 0
        else:
            hits, status, metadata, replayed = _detect_arm(
                detector_name, values=values, threshold=float(threshold),
                reference_detector=reference_detector,
                reversal_detector=reversal_detector, frequency=frequency,
            )
        metadata = dict(metadata or {})
        metadata["all_hits"] = [
            {
                "index": int(hit["index"]),
                "available_at": rows[int(hit["index"])]["available_at"],
                "sign": int(hit["sign"]),
                "score": hit.get("score"),
            }
            for hit in hits
        ]
        matched_rows, unmatched_summary = c3.match_events_one_to_one(
            rows, events, hits, detector_name
        )
        unmatched_summary["detector_status"] = status
        unmatched_summary["detector_metadata"] = metadata
        unmatched_summary["no_lookahead_prefix_replays"] = int(replayed)
        unmatched[detector_name] = unmatched_summary
        for row in matched_rows:
            output_rows.append({
                **row,
                "risk_validation_status": arm.get("risk_validation_status", "ABSTAINED"),
                "frozen_threshold": threshold,
                "development_wilson_u95": arm.get("development", {}).get(
                    "wilson_upper_95_one_sided"
                ),
                "holdout_wilson_u95": arm.get("holdout", {}).get(
                    "wilson_upper_95_one_sided"
                ),
                "detector_status": status,
                "no_lookahead_prefix_replays": int(replayed),
            })
    return output_rows, unmatched


def _exposure_years(rows: list[dict]) -> float:
    if len(rows) < 2:
        return 0.0
    return max(0.0, (rows[-1]["available_at_obj"] - rows[0]["available_at_obj"]).days / 365.25)


def _anchor_class(anchor_type: str) -> str:
    normalized = str(anchor_type).upper()
    if "TROUGH" in normalized:
        return "trough"
    if "PEAK" in normalized:
        return "peak"
    return "other"


def _summarize_cohort(
    event_rows: list[dict],
    unmatched_by_series: dict[str, dict],
    by_series: dict[str, list[dict]],
    episode_ids: set[str],
    series_ids: tuple[str, ...],
    *,
    include_focus: bool,
) -> dict[str, Any]:
    output: dict[str, Any] = {}
    applicable_detectors = ARMS + ((FOCUS,) if include_focus else ())
    for detector_name in applicable_detectors:
        rows = [
            row for row in event_rows
            if row["detector"] == detector_name
            and row["series_id"] in series_ids
        ]
        if not rows:
            output[detector_name] = {
                "status": "NOT_APPLICABLE_TO_THIS_COHORT",
                "evaluated_event_series_pairs": 0,
            }
            continue
        matched = [row for row in rows if row["hit_miss"] == "HIT"]
        post = [
            row for row in matched
            if row["detection_lag_days"] is not None and int(row["detection_lag_days"]) >= 0
        ]
        early = [
            row for row in matched
            if row["detection_lag_days"] is not None and int(row["detection_lag_days"]) < 0
        ]
        matched_episode_ids = {str(row["episode_id"]) for row in matched}
        post_episode_ids = {str(row["episode_id"]) for row in post}
        per_detector_series = ((OIL,) if detector_name == FOCUS else tuple(series_ids))
        unmatched_count = sum(
            int(unmatched_by_series.get(series_id, {}).get(detector_name, {}).get("unmatched_alarm_count", 0))
            for series_id in per_detector_series
        )
        exposure = sum(_exposure_years(by_series[series_id]) for series_id in per_detector_series)
        breakdown = {}
        for kind in ("peak", "trough", "other"):
            subset = [row for row in rows if _anchor_class(row["anchor_type"]) == kind]
            kind_matches = [row for row in subset if row["hit_miss"] == "HIT"]
            kind_post = [
                row for row in kind_matches
                if row["detection_lag_days"] is not None and int(row["detection_lag_days"]) >= 0
            ]
            kind_early = [
                row for row in kind_matches
                if row["detection_lag_days"] is not None and int(row["detection_lag_days"]) < 0
            ]
            breakdown[kind] = {
                "event_series_pairs": len(subset),
                "matched_pairs": len(kind_matches),
                "post_break_matches": len(kind_post),
                "early_warning_matches": len(kind_early),
                "post_break_recall": len(kind_post) / len(subset) if subset else None,
            }
        output[detector_name] = {
            "status": "EVALUATED",
            "evaluated_event_series_pairs": len(rows),
            "historical_matches_within_pm_12_months": len(matched),
            "post_break_recall": {
                "matched_pairs": len(post),
                "total_pairs": len(rows),
                "recall": len(post) / len(rows) if rows else None,
                "matched_episode_ids": sorted(post_episode_ids),
                "episode_coverage": len(post_episode_ids),
                "total_episode_ids": len(episode_ids),
            },
            "early_warning_matches": {
                "matched_pairs": len(early),
                "episode_ids": sorted({str(row["episode_id"]) for row in early}),
            },
            "all_direction_episode_coverage": {
                "matched_episode_ids": sorted(matched_episode_ids),
                "covered_episode_count": len(matched_episode_ids),
                "total_episode_count": len(episode_ids),
            },
            "peak_trough_breakdown": breakdown,
            "unmatched_alarms": unmatched_count,
            "exposure_years_sum_across_series": round(exposure, 4),
            "unmatched_alarms_per_year": unmatched_count / exposure if exposure > 0 else None,
        }
    return output


def _circular_block_residuals(
    residuals: np.ndarray, size: int, block_length: int, rng: np.random.Generator,
) -> np.ndarray:
    pool = np.asarray(residuals, dtype=float)
    if pool.ndim != 1 or pool.size < block_length or not np.all(np.isfinite(pool)):
        raise ValueError("C3_V2_5_INVALID_BLOCK_RESIDUAL_POOL")
    centered = pool - float(np.mean(pool))
    result = np.empty(int(size), dtype=float)
    cursor = 0
    while cursor < int(size):
        start = int(rng.integers(0, centered.size))
        take = min(int(block_length), int(size) - cursor)
        indices = (start + np.arange(take, dtype=int)) % centered.size
        result[cursor:cursor + take] = centered[indices]
        cursor += take
    return result


def _generate_circular_block_trace(
    model: dict, initial_values: np.ndarray, horizon: int,
    block_length: int, seed: int,
) -> np.ndarray:
    if model.get("status") != "OK":
        raise ValueError("C3_V2_5_AR_MODEL_NOT_ELIGIBLE_FOR_BLOCK_BOOTSTRAP")
    p = int(model["order"])
    phi = np.asarray(model["ar_coefficients"], dtype=float)
    innovations = _circular_block_residuals(
        np.asarray(model["residuals"], dtype=float), int(horizon) - p,
        int(block_length), np.random.default_rng(int(seed)),
    )
    output = np.empty(int(horizon), dtype=float)
    output[:p] = np.asarray(initial_values, dtype=float)[:p]
    intercept = float(model["intercept"])
    for t in range(p, int(horizon)):
        history = np.asarray([output[t - lag - 1] for lag in range(p)])
        output[t] = intercept + float(np.dot(phi, history)) + innovations[t - p]
    if not np.all(np.isfinite(output)):
        raise RuntimeError("C3_V2_5_BLOCK_BOOTSTRAP_NONFINITE_TRACE")
    return output


def _block_bootstrap_stress(
    *,
    series_id: str, values: np.ndarray, model: dict, tape_sha: str,
    namespace: str, replicates: int, block_length: int,
    reference_detector, reversal_detector, frequency: str,
    calibration: dict[str, dict],
) -> dict[str, Any]:
    applicable = (REF, V25, HUBER) + ((FOCUS,) if series_id == OIL else ())
    counts = {name: 0 for name in applicable}
    valid = {name: 0 for name in applicable}
    frozen = {name: calibration[name].get("frozen_threshold") for name in applicable}
    seed_material: list[str] = []
    for replicate in range(int(replicates)):
        seed = _stress_seed(
            tape_sha, series_id, int(model["order"]),
            "block_bootstrap_stress", replicate, namespace,
        )
        seed_material.append(f"block_bootstrap_stress:{replicate}:{seed}")
        trace = _generate_circular_block_trace(
            model, values[:c3.QUIET_POINTS], int(values.size),
            int(block_length), seed,
        )
        if frozen[REF] is not None:
            result = reference_detector.score_trace(trace)
            score = result.get("max_confirmed_score") if result.get("status") == "OK" else None
            if score is not None and math.isfinite(float(score)):
                valid[REF] += 1
                counts[REF] += int(float(score) >= float(frozen[REF]))
        if frozen[V25] is not None:
            detector = reversal_detector if series_id == "UNRATE" else reference_detector
            result = detector.score_trace(trace)
            score = result.get("max_confirmed_score") if result.get("status") == "OK" else None
            if score is not None and math.isfinite(float(score)):
                valid[V25] += 1
                counts[V25] += int(float(score) >= float(frozen[V25]))
        if frozen[HUBER] is not None:
            score = c3.huber_max_statistic(trace, "mad")
            if score is not None and math.isfinite(float(score)):
                valid[HUBER] += 1
                counts[HUBER] += int(float(score) >= float(frozen[HUBER]))
        if series_id == OIL and frozen[FOCUS] is not None:
            alarm = _focus_alarm(trace, float(frozen[FOCUS]), frequency)
            if alarm is not None:
                valid[FOCUS] += 1
                counts[FOCUS] += int(alarm)
        if (replicate + 1) % 250 == 0:
            print(
                f"C3_V2_5_BLOCK_STRESS_PROGRESS series={series_id} "
                f"completed={replicate + 1}/{replicates}",
                flush=True,
            )
    rows = {}
    for name in applicable:
        if frozen[name] is None:
            rows[name] = {
                "status": "NOT_RUN_NO_DEVELOPMENT_THRESHOLD",
                "block_bootstrap_p0": None,
                "block_bootstrap_wilson_u95": None,
                "valid_replicates": 0,
            }
            continue
        stats = c3.wilson_stats(counts[name], valid[name])
        rows[name] = {
            "status": "EVALUATED" if valid[name] >= int(0.95 * replicates) else "INCONCLUSIVE",
            "block_bootstrap_alarm_traces": counts[name],
            "valid_replicates": valid[name],
            "block_bootstrap_p0": stats.get("p0"),
            "block_bootstrap_wilson_u95": stats.get("wilson_upper_95_one_sided"),
            "frozen_threshold": float(frozen[name]),
            "threshold_retuned": False,
        }
    return {
        "phase": "block_bootstrap_stress",
        "replicates_requested": int(replicates),
        "block_length": int(block_length),
        "block_method": "circular moving-block bootstrap",
        "residual_source": "model.residuals fitted on first 40 observations only",
        "seed_ledger_sha256": _sha256("\n".join(seed_material).encode("utf-8")),
        "arms": rows,
    }


def _evaluate_injection_arm(
    detector_name: str, cases: list[dict], frozen_threshold: float,
    *, reference_detector, reversal_detector, frequency: str,
) -> dict[str, Any]:
    case_rows = []
    delays = []
    valid_cases = 0
    detected_cases = 0
    wrong_sign_cases = 0
    wrong_sign_alerts = 0
    pre_onset_alerts = 0
    invalid_cases = 0
    not_eligible_cases = 0
    for case in cases:
        identity = {
            "magnitude_sigma": case.get("magnitude_sigma"),
            "position_fraction": case.get("position_fraction"),
            "direction": case.get("direction"),
            "true_break_index": case.get("true_break_index"),
        }
        if case.get("status") != "OK":
            not_eligible_cases += 1
            case_rows.append({**identity, "status": case.get("status"), "reason": case.get("reason")})
            continue
        injected = np.asarray(case["values"], dtype=float)
        hits, detector_status, metadata, _replayed = _detect_arm(
            detector_name, values=injected, threshold=float(frozen_threshold),
            reference_detector=reference_detector,
            reversal_detector=reversal_detector, frequency=frequency,
        )
        online_hits = [
            {"detection_index": int(hit["index"]), "sign": int(hit["sign"])}
            for hit in hits
        ]
        outcome = injection.evaluate_online_hits(
            online_hits,
            true_break_index=int(case["true_break_index"]),
            true_direction=int(case["direction"]),
            rearm_intervals=(
                metadata.get("rearm_intervals", []) if detector_name == FOCUS else ()
            ),
        )
        pre_onset_alerts += int(outcome.get("pre_onset_alert_count", 0))
        wrong_count = int(outcome.get("wrong_direction_alert_count", 0))
        wrong_sign_alerts += wrong_count
        if outcome.get("status") == "INVALID_INJECTION":
            invalid_cases += 1
        else:
            valid_cases += 1
            if wrong_count:
                wrong_sign_cases += 1
            if outcome.get("status") == "DETECTED":
                detected_cases += 1
                if outcome.get("delay") is not None:
                    delays.append(int(outcome["delay"]))
        case_rows.append({
            **identity,
            "detector_status": detector_status,
            "status": outcome.get("status"),
            "detected": outcome.get("detected"),
            "delay_observations": outcome.get("delay"),
            "pre_onset_alert_count": outcome.get("pre_onset_alert_count"),
            "wrong_direction_alert_count": wrong_count,
            "calibration_overlap_with_injection": outcome.get("calibration_overlap_with_injection", False),
            "invalid_reason": outcome.get("invalid_reason"),
        })
    return {
        "status": "EVALUATED",
        "frozen_threshold": float(frozen_threshold),
        "threshold_retuned": False,
        "planned_cases": len(cases),
        "valid_case_count": valid_cases,
        "invalid_case_count": invalid_cases,
        "not_eligible_case_count": not_eligible_cases,
        "detected_cases": detected_cases,
        "detection_rate": detected_cases / valid_cases if valid_cases else None,
        "median_detection_delay": float(np.median(delays)) if delays else None,
        "delay_unit": "series observations",
        "wrong_sign_case_count": wrong_sign_cases,
        "wrong_sign_alert_count": wrong_sign_alerts,
        "wrong_sign_rate": wrong_sign_cases / valid_cases if valid_cases else None,
        "pre_onset_alert_count": pre_onset_alerts,
        "case_results": case_rows,
    }


def _injection_benchmark(
    *,
    series_id: str, values: np.ndarray, calibration: dict[str, dict],
    reference_detector, reversal_detector, frequency: str,
) -> dict[str, Any]:
    cases = injection.injection_grid(values)
    if len(cases) != 18:
        raise ValueError(f"C3_V2_5_INJECTION_GRID_SIZE_MISMATCH:{series_id}:{len(cases)}")
    applicable = (REF, V25, HUBER) + ((FOCUS,) if series_id == OIL else ())
    results = {}
    for name in applicable:
        arm = calibration[name]
        if arm.get("risk_validation_status") != "VALIDATED":
            results[name] = {
                "status": "NOT_RUN_ARM_NOT_HOLDOUT_VALIDATED",
                "risk_validation_status": arm.get("risk_validation_status"),
                "planned_cases": 18,
                "threshold_retuned": False,
            }
            continue
        results[name] = _evaluate_injection_arm(
            name, cases, float(arm["frozen_threshold"]),
            reference_detector=reference_detector,
            reversal_detector=reversal_detector, frequency=frequency,
        )
    return {
        "grid": {
            "cases": 18, "magnitudes_sigma": [0.5, 1.0, 2.0],
            "positions": [0.3, 0.5, 0.7], "directions": [-1, 1],
            "source": "unmodified injection_runner.injection_grid",
        },
        "threshold_policy": "frozen Development threshold only; benchmark runs only for Holdout VALIDATED arms",
        "arms": results,
    }


def run(args: argparse.Namespace) -> dict[str, Any]:
    protocol_bytes = Path(args.protocol).read_bytes()
    protocol = json.loads(protocol_bytes)
    if protocol.get("status") != "PRE_REGISTERED":
        raise ValueError("C3_V2_5_PROTOCOL_NOT_PREREGISTERED")
    if protocol.get("null_protocol", {}).get("seed_namespace") != (
        "CHAOS:C3_V2_5_VALIDATION_TROUGHS_2000X2_V1_PREREG_20261128"
    ):
        raise ValueError("C3_V2_5_SEED_NAMESPACE_MUTATED")
    if str(args.expected_source_run_id) != "45757611871":
        raise ValueError("C3_V2_5_SOURCE_RUN_ID_NOT_FROZEN")
    replicates = int(protocol["null_protocol"]["replicates_per_phase"])
    if int(args.replicates) != replicates or replicates != 2000:
        raise ValueError("C3_V2_5_REPLICATE_COUNT_MISMATCH")
    min_valid = int(protocol["null_protocol"]["minimum_valid_replicates"])
    if min_valid != 1900:
        raise ValueError("C3_V2_5_MIN_VALID_REPLICATES_MISMATCH")
    dev_gate = float(protocol["risk_gates"]["development_wilson_u95_max"])
    hold_gate = float(protocol["risk_gates"]["holdout_wilson_u95_max"])
    if dev_gate != 0.085 or hold_gate != 0.10:
        raise ValueError("C3_V2_5_WILSON_GATES_MUTATED")

    source_zip = Path(args.source_zip)
    contract_path = Path(args.contract)
    manifest, raw_by_series, contract, repacked_sha, contract_sha = c3.verify_source_bundle(
        source_zip, contract_path
    )
    if str(manifest.get("workflow_run_id")) != "45757611871":
        raise ValueError("C3_V2_5_SOURCE_MANIFEST_RUN_ID_MISMATCH")
    if manifest.get("normalized_tape", {}).get("sha256") != protocol["source"]["normalized_tape_sha256"]:
        raise ValueError("C3_V2_5_NORMALIZED_TAPE_SHA256_MISMATCH")
    if contract_sha != protocol["source"]["evaluation_contract_sha256"]:
        raise ValueError("C3_V2_5_EVALUATION_CONTRACT_SHA256_MISMATCH")
    if protocol["source"]["source_artifact_id"] != 15088960800:
        raise ValueError("C3_V2_5_SOURCE_ARTIFACT_ID_MUTATED")
    if protocol["source"]["source_artifact_zip_sha256"] != (
        "e9760015cad58c96171fb45c486345b8a4ded64f9c5379b59192e435366c45d3"
    ):
        raise ValueError("C3_V2_5_SOURCE_ARTIFACT_SHA_MUTATED")

    by_series, transform_audit = c3.apply_causal_series_transforms(
        source_zip, manifest, raw_by_series, contract
    )
    target_series = tuple(protocol["analysis"]["target_series"])
    if target_series != SERIES or set(by_series) != set(SERIES):
        raise ValueError("C3_V2_5_FOUR_SERIES_SET_MISMATCH")
    target_by_series = {series_id: by_series[series_id] for series_id in target_series}
    analysis_tape_sha = c3.analysis_tape_sha256(target_by_series)
    expected_pairs = sum(
        1 for event in contract["events"]
        for series_id in target_series
        if series_id in event.get("expected_sign_by_series", {})
    )
    episode_ids = {
        str(event["episode_id"])
        for event in contract["events"]
        if any(series_id in event.get("expected_sign_by_series", {}) for series_id in target_series)
    }
    if expected_pairs != 37 or len(episode_ids) != 10:
        raise ValueError(f"C3_V2_5_CONTRACT_COVERAGE_MISMATCH:{expected_pairs}:{len(episode_ids)}")
    comparison_series = ("UNRATE", "PAYEMS", "ICSA")
    expected_comparison_pairs = sum(
        1 for event in contract["events"]
        for series_id in comparison_series
        if series_id in event.get("expected_sign_by_series", {})
    )
    comparison_episodes = {
        str(event["episode_id"])
        for event in contract["events"]
        if any(series_id in event.get("expected_sign_by_series", {}) for series_id in comparison_series)
    }
    if expected_comparison_pairs != 35 or len(comparison_episodes) != 8:
        raise ValueError("C3_V2_5_V2_4_COMPARISON_COHORT_MISMATCH")

    series_reports: dict[str, dict] = {}
    event_rows: list[dict] = []
    unmatched_by_series: dict[str, dict] = {}
    all_seed_ledgers: dict[str, dict] = {}
    for series_id in target_series:
        rows = target_by_series[series_id]
        values = np.asarray([row["value_float"] for row in rows], dtype=float)
        if values.size <= c3.QUIET_POINTS:
            raise ValueError(f"C3_V2_5_SERIES_TOO_SHORT:{series_id}")
        available = [row["available_at_obj"] for row in rows]
        if any(available[i] < available[i - 1] for i in range(1, len(available))):
            raise ValueError(f"C3_V2_5_NON_MONOTONIC_AVAILABLE_AT:{series_id}")
        model = c3.select_ar_model(values[:c3.QUIET_POINTS])
        if model.get("status") != "OK":
            raise ValueError(f"C3_V2_5_AR_MODEL_NOT_ELIGIBLE:{series_id}:{model.get('reason')}")

        reference_detector = _detector_for_series(protocol, series_id)
        reversal_detector = _detector_for_series(
            protocol, series_id, reversal=(series_id == "UNRATE")
        )
        frequency = str(rows[0]["frequency"])
        grids = protocol["series_parameters"][series_id]
        reference_grid = [float(v) for v in grids["reference_threshold_grid"]]
        v25_grid = [float(v) for v in grids["v2_5_threshold_grid"]]
        focus_grid = (
            [float(v) for v in protocol["arms"][FOCUS]["threshold_grid"]]
            if series_id == OIL else []
        )

        dev_scores, dev_ledger = _generate_phase_scores(
            series_id=series_id, values=values, tape_sha=manifest["normalized_tape"]["sha256"],
            model=model, phase="development", replicates=replicates,
            namespace=protocol["null_protocol"]["seed_namespace"],
            reference_detector=reference_detector, reversal_detector=reversal_detector,
            frequency=frequency, focus_grid=focus_grid,
        )
        ref_dev = _calibrate_continuous(
            dev_scores[REF], reference_grid, dev_gate=dev_gate, min_valid=min_valid
        )
        v25_dev = _calibrate_continuous(
            dev_scores[V25], v25_grid, dev_gate=dev_gate, min_valid=min_valid
        )
        huber_grid = [float(v) for v in protocol["arms"][HUBER]["threshold_grid"]]
        huber_dev = _calibrate_continuous(
            dev_scores[HUBER], huber_grid, dev_gate=dev_gate, min_valid=min_valid
        )
        focus_threshold = None
        if series_id == OIL:
            focus_dev = _calibrate_focus(
                dev_scores[FOCUS], {}, focus_grid,
                dev_gate=dev_gate, hold_gate=hold_gate, min_valid=min_valid,
            )
            focus_threshold = focus_dev.get("frozen_threshold")

        hold_scores, hold_ledger = _generate_phase_scores(
            series_id=series_id, values=values, tape_sha=manifest["normalized_tape"]["sha256"],
            model=model, phase="holdout", replicates=replicates,
            namespace=protocol["null_protocol"]["seed_namespace"],
            reference_detector=reference_detector, reversal_detector=reversal_detector,
            frequency=frequency, focus_grid=[],
            selected_focus_threshold=focus_threshold,
        )
        ref_hold = _evaluate_holdout(
            hold_scores[REF], ref_dev.get("frozen_threshold"),
            hold_gate=hold_gate, min_valid=min_valid,
        )
        v25_hold = _evaluate_holdout(
            hold_scores[V25], v25_dev.get("frozen_threshold"),
            hold_gate=hold_gate, min_valid=min_valid,
        )
        huber_hold = _evaluate_holdout(
            hold_scores[HUBER], huber_dev.get("frozen_threshold"),
            hold_gate=hold_gate, min_valid=min_valid,
        )
        calibration = {
            REF: {
                "development": ref_dev.get("development", {}),
                "development_status": ref_dev.get("status"),
                "development_valid_replicates": len(_valid(dev_scores[REF])),
                "development_grid": ref_dev.get("grid", []),
                "holdout": ref_hold,
                "holdout_valid_replicates": len(_valid(hold_scores[REF])),
                "frozen_threshold": ref_dev.get("frozen_threshold"),
                "threshold_grid": reference_grid,
                "risk_validation_status": _risk_status(ref_dev, ref_hold),
                "holdout_retuning": False,
                "shared_null_paths": True,
            },
            V25: {
                "development": v25_dev.get("development", {}),
                "development_status": v25_dev.get("status"),
                "development_valid_replicates": len(_valid(dev_scores[V25])),
                "development_grid": v25_dev.get("grid", []),
                "holdout": v25_hold,
                "holdout_valid_replicates": len(_valid(hold_scores[V25])),
                "frozen_threshold": v25_dev.get("frozen_threshold"),
                "threshold_grid": v25_grid,
                "risk_validation_status": _risk_status(v25_dev, v25_hold),
                "holdout_retuning": False,
                "shared_null_paths": True,
                "reversal_component": (
                    protocol["series_parameters"]["UNRATE"]["v2_5_reversal_component"]
                    if series_id == "UNRATE" else "NOT_APPLICABLE_IDENTICAL_TO_V2_4_REFERENCE"
                ),
            },
            HUBER: {
                "development": huber_dev.get("development", {}),
                "development_status": huber_dev.get("status"),
                "development_valid_replicates": len(_valid(dev_scores[HUBER])),
                "development_grid": huber_dev.get("grid", []),
                "holdout": huber_hold,
                "holdout_valid_replicates": len(_valid(hold_scores[HUBER])),
                "frozen_threshold": huber_dev.get("frozen_threshold"),
                "threshold_grid": huber_grid,
                "risk_validation_status": _risk_status(huber_dev, huber_hold),
                "holdout_retuning": False,
                "shared_null_paths": True,
            },
        }
        if series_id == OIL:
            focus_hold_scores = (
                {f"{float(focus_threshold):.6f}": hold_scores[FOCUS].get(
                    f"{float(focus_threshold):.6f}", []
                )} if focus_threshold is not None else {}
            )
            calibration[FOCUS] = _calibrate_focus(
                dev_scores[FOCUS], focus_hold_scores, focus_grid,
                dev_gate=dev_gate, hold_gate=hold_gate, min_valid=min_valid,
            )

        series_events = [
            {
                **event,
                "series_id": series_id,
                "expected_sign": int(event["expected_sign_by_series"][series_id]),
            }
            for event in contract["events"]
            if series_id in event.get("expected_sign_by_series", {})
        ]
        historical, unmatched = _historical_for_series(
            series_id=series_id, rows=rows, values=values, events=series_events,
            calibration=calibration, reference_detector=reference_detector,
            reversal_detector=reversal_detector,
        )
        event_rows.extend(historical)
        unmatched_by_series[series_id] = unmatched

        block_length = (
            int(protocol["block_bootstrap_stress"]["block_length_by_frequency"]["Weekly"])
            if frequency.startswith("Weekly") else
            int(protocol["block_bootstrap_stress"]["block_length_by_frequency"]["Monthly"])
        )
        stress = _block_bootstrap_stress(
            series_id=series_id, values=values, model=model,
            tape_sha=manifest["normalized_tape"]["sha256"],
            namespace=protocol["null_protocol"]["seed_namespace"],
            replicates=int(protocol["block_bootstrap_stress"]["replicates_per_series"]),
            block_length=block_length,
            reference_detector=reference_detector, reversal_detector=reversal_detector,
            frequency=frequency, calibration=calibration,
        )
        injections = _injection_benchmark(
            series_id=series_id, values=values, calibration=calibration,
            reference_detector=reference_detector, reversal_detector=reversal_detector,
            frequency=frequency,
        )
        phase_ledgers = {
            "development": dev_ledger,
            "holdout": hold_ledger,
            "block_bootstrap_stress": {
                "replicate_count": stress["replicates_requested"],
                "seed_ledger_sha256": stress["seed_ledger_sha256"],
                "phase": "block_bootstrap_stress",
            },
        }
        all_seed_ledgers[series_id] = phase_ledgers
        series_reports[series_id] = {
            "status": "EVALUATED",
            "observation_count": int(values.size),
            "frequency": frequency,
            "series_transform": rows[0].get("series_transform", "level"),
            "analysis_units": rows[0]["units"],
            "first_observation": rows[0]["observation_date"],
            "last_observation": rows[-1]["observation_date"],
            "first_available_at": rows[0]["available_at"],
            "last_available_at": rows[-1]["available_at"],
            "ar_model": {
                key: c3.clean(model.get(key)) for key in (
                    "order", "intercept", "ar_coefficients", "residual_sigma",
                    "residual_pool_sha256", "aic", "roots_abs",
                )
            },
            "calibration": calibration,
            "block_bootstrap_stress": stress,
            "injection_benchmark": injections,
            "seed_ledgers": phase_ledgers,
            "null_trace_protocol": {
                "development_replicates": replicates,
                "holdout_replicates": replicates,
                "shared_null_paths_across_arms": True,
                "holdout_threshold_selection": False,
            },
        }
        print(
            f"C3_V2_5_SERIES_COMPLETE {series_id} "
            + " ".join(
                f"{name}={calibration[name]['risk_validation_status']}"
                for name in ((REF, V25, HUBER) + ((FOCUS,) if series_id == OIL else ()))
            ),
            flush=True,
        )

    if set(series_reports) != set(SERIES) or any(
        item.get("status") != "EVALUATED" for item in series_reports.values()
    ):
        raise ValueError("C3_V2_5_INCOMPLETE_FOUR_SERIES_EXECUTION")

    comparison_series = ("UNRATE", "PAYEMS", "ICSA")
    comparison_summary = _summarize_cohort(
        event_rows, unmatched_by_series, target_by_series,
        comparison_episodes, comparison_series, include_focus=False,
    )
    full_summary = _summarize_cohort(
        event_rows, unmatched_by_series, target_by_series,
        episode_ids, target_series, include_focus=True,
    )
    return {
        "schema_version": "1.0.0",
        "experiment_id": protocol["experiment_id"],
        "status": "COMPLETED_WITH_VALIDATION_RESULTS",
        "run_id": os.environ.get("GITHUB_RUN_ID", "LOCAL_REPLAY"),
        "evaluation_commit": os.environ.get("GITHUB_SHA", "LOCAL_REPLAY"),
        "base_commit": "81b2508342de08ced373690c02ab5df2fe864f9a",
        "protocol_sha256": _sha256(protocol_bytes),
        "source_integrity": {
            "source_intake_run_id": manifest.get("workflow_run_id"),
            "source_artifact_id": protocol["source"]["source_artifact_id"],
            "source_artifact_zip_sha256": protocol["source"]["source_artifact_zip_sha256"],
            "repacked_source_archive_sha256": repacked_sha,
            "normalized_tape_sha256": manifest["normalized_tape"]["sha256"],
            "evaluation_contract_sha256": contract_sha,
            "analysis_tape_sha256": analysis_tape_sha,
            "analysis_transforms": transform_audit,
            "raw_vintage_batches_verified": len(manifest.get("raw_vintage_batches", [])),
            "source_archive_mutated": False,
            "external_data_acquired": False,
        },
        "cohorts": {
            "v2_4_direct_comparison": {
                "series": list(comparison_series),
                "event_series_pairs": expected_comparison_pairs,
                "episode_id_clusters": len(comparison_episodes),
            },
            "full_v2_2_cohort": {
                "series": list(target_series),
                "event_series_pairs": expected_pairs,
                "episode_id_clusters": len(episode_ids),
            },
        },
        "protocol": protocol,
        "series": series_reports,
        "historical_results": event_rows,
        "unmatched_alarm_summary": unmatched_by_series,
        "historical_diagnostic_summary_35_pairs_8_episodes": comparison_summary,
        "historical_diagnostic_summary_37_pairs_10_episodes": full_summary,
        "historical_matching_is_diagnostic_only": True,
        "seed_ledgers": all_seed_ledgers,
        "replay_command": (
            "python p1_4_validation/c3/run_c3_v2_5_validation_troughs.py "
            "--source-zip <repacked-frozen-source-intake.zip> "
            "--contract p1_4_validation/c3/c3_expanded_event_cohort_v2_2.json "
            "--protocol p1_4_validation/c3/c3_v2_5_validation_troughs_preregistration.json "
            "--expected-source-run-id 45757611871 --replicates 2000 "
            "--output-dir artifacts/p1_4/c3/v2_5_validation_troughs"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-zip", required=True)
    parser.add_argument(
        "--contract", default="p1_4_validation/c3/c3_expanded_event_cohort_v2_2.json"
    )
    parser.add_argument("--protocol", default=str(PROTOCOL_PATH))
    parser.add_argument("--expected-source-run-id", required=True)
    parser.add_argument("--replicates", type=int, default=2000)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    report = run(args)
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    report_path = output / OUT_NAME
    report_bytes = _canonical_json(report)
    report_path.write_bytes(report_bytes)
    report_sha = _sha256(report_bytes)
    manifest = {
        "schema_version": "1.0.0",
        "run_id": report["run_id"],
        "evaluation_commit": report["evaluation_commit"],
        "base_commit": report["base_commit"],
        "protocol_sha256": report["protocol_sha256"],
        "source_intake_run_id": report["source_integrity"]["source_intake_run_id"],
        "source_artifact_id": report["source_integrity"]["source_artifact_id"],
        "source_artifact_zip_sha256": report["source_integrity"]["source_artifact_zip_sha256"],
        "repacked_source_archive_sha256": report["source_integrity"]["repacked_source_archive_sha256"],
        "normalized_tape_sha256": report["source_integrity"]["normalized_tape_sha256"],
        "evaluation_contract_sha256": report["source_integrity"]["evaluation_contract_sha256"],
        "analysis_tape_sha256": report["source_integrity"]["analysis_tape_sha256"],
        "raw_vintage_batches_verified": report["source_integrity"]["raw_vintage_batches_verified"],
        "report_path": report_path.name,
        "report_sha256": report_sha,
        "seed_namespace": report["protocol"]["null_protocol"]["seed_namespace"],
        "seed_ledgers": report["seed_ledgers"],
        "replay_command": report["replay_command"],
        "external_data_acquired": False,
    }
    manifest_path = output / MANIFEST_NAME
    manifest_bytes = _canonical_json(manifest)
    manifest_path.write_bytes(manifest_bytes)
    print(json.dumps({
        "experiment_id": report["experiment_id"],
        "status": report["status"],
        "run_id": report["run_id"],
        "report_path": str(report_path),
        "report_sha256": report_sha,
        "manifest_path": str(manifest_path),
        "manifest_sha256": _sha256(manifest_bytes),
        "cohorts": report["cohorts"],
        "historical_35_pair_summary": report["historical_diagnostic_summary_35_pairs_8_episodes"],
        "historical_37_pair_summary": report["historical_diagnostic_summary_37_pairs_10_episodes"],
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
