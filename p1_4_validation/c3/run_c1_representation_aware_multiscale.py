"""One-shot C1 validation of the frozen C3 v2.4 multiscale detector.

The runner reuses the byte-pinned C1 source/protocol, the frozen AR(1..3)
null generator and injection helpers, and the actual comparator outcomes
from run 45714251916. Thresholds and structural parameters come only from
c1_source_representation_contract_v1.json.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from p1_4_validation.c3.representation_aware_series_adapter import build_detector
from p1_4_validation.injection_runner import (
    deterministic_seed,
    evaluate_online_hits,
    generate_ar_null_trace,
    injection_grid,
    select_ar_model,
    wilson_upper,
)
from p1_4_validation.run_evidence_pipeline import load_inputs

POSITIONS = (0.30, 0.50, 0.70)
REPLICATES = 1000
MIN_VALID = 950
EXPECTED = {
    "protocol_sha256": "d4ce2b84ade5d8662e22b4cdc020f0f39a88566aced3eff1bfefd478b75645e4",
    "prepared_zip_sha256": "c83f6e960296fbbdb687650a798959f08cb8d98db68de8ca713d7be278e824fe",
    "selection_json_sha256": "9ad27e0c78e3d851ec9f2c02828eadc15567f84fc1ed8f467588bb7d4f42288b",
    "g1_shards": {
        "shard-0.json": "9d7877331f19cd46e5fa1dcb3dec9d17e4a67830cbb4509b340dbd28d078971f",
        "shard-1.json": "3402efc8eddeb9967d60af52c4e43fd92e0b8390ffd3093393b5c55e35fd7ebf",
        "shard-2.json": "edba4040ff7613ac2f6cb4139d48d280b4064376560d2d91b74b6181b536bd43",
        "shard-3.json": "03323fb424c16108849c575799a01caa306e05d6a0971d9c5a68d0a2a386a1a5",
    },
    "baseline_artifact_sha256": "94ef9bd7b0be3c0ff0632975a6d643cea2798e217d5fef4917e8dbc4dcb815c8",
}
BASELINE_RUN_ID = 45714251916
BASELINE_COMMIT = "e119f3acd70109bf97b11df8e6e1c1f38e205d4a"


def sha_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    if isinstance(value, np.ndarray):
        return [clean(item) for item in value.tolist()]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return value


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(canonical(clean(value)))
    temporary.replace(path)


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_context(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    context = load_inputs(SimpleNamespace(
        manifest=args.manifest,
        protocol=args.protocol,
        selection_json=args.selection_json,
        prepared_zip=args.prepared_zip,
        g1_shards_dir=args.g1_shards_dir,
    ))
    contract = read_json(Path(args.source_contract))
    if contract.get("status") != "FROZEN_BEFORE_C1_MULTISCALE_EXECUTION":
        raise ValueError("SOURCE_REPRESENTATION_CONTRACT_NOT_FROZEN")
    if contract["source_evidence"]["protocol_sha256"] != EXPECTED["protocol_sha256"]:
        raise ValueError("SOURCE_CONTRACT_PROTOCOL_PIN_MISMATCH")
    if context["source_sha256"]["protocol"] != EXPECTED["protocol_sha256"]:
        raise ValueError("FROZEN_PROTOCOL_SHA256_MISMATCH")
    if context["source_sha256"]["prepared_zip"] != EXPECTED["prepared_zip_sha256"]:
        raise ValueError("FROZEN_PREPARED_ZIP_SHA256_MISMATCH")
    if context["source_sha256"]["selection"] != EXPECTED["selection_json_sha256"]:
        raise ValueError("FROZEN_SELECTION_SHA256_MISMATCH")
    for name, expected in EXPECTED["g1_shards"].items():
        if context["source_sha256"]["g1_shards"].get(name) != expected:
            raise ValueError(f"FROZEN_G1_SHARD_SHA256_MISMATCH:{name}")
    if len(context["c1_ids"]) != 20:
        raise ValueError(f"C1_SERIES_COUNT_MISMATCH:{len(context['c1_ids'])}")
    if contract["source_evidence"]["source_artifact_sha256"] != EXPECTED["prepared_zip_sha256"]:
        raise ValueError("SOURCE_CONTRACT_PREPARED_ARTIFACT_PIN_MISMATCH")
    if contract["calibration_contract"]["positions"] != list(POSITIONS):
        raise ValueError("FROZEN_POSITION_PROTOCOL_MISMATCH")
    if contract["calibration_contract"]["development_replicates_per_series_position"] != REPLICATES:
        raise ValueError("FROZEN_DEVELOPMENT_REPLICATE_COUNT_MISMATCH")
    if contract["calibration_contract"]["holdout_replicates_per_series_position"] != REPLICATES:
        raise ValueError("FROZEN_HOLDOUT_REPLICATE_COUNT_MISMATCH")
    if contract["frozen_threshold_grid"] != sorted(set(contract["frozen_threshold_grid"])):
        raise ValueError("THRESHOLD_GRID_MUST_BE_UNIQUE_AND_ASCENDING")
    if len(contract["frozen_threshold_grid"]) < 10:
        raise ValueError("THRESHOLD_GRID_NOT_BROAD")
    return context, contract


def one_sided_p0(scores: list[float], threshold: float) -> dict[str, Any]:
    valid = [float(value) for value in scores if math.isfinite(float(value))]
    alarms = sum(value >= float(threshold) for value in valid)
    return {
        "alarm_traces": int(alarms),
        "valid_replicates": len(valid),
        "p0": alarms / len(valid) if valid else None,
        "wilson_u95_one_sided": wilson_upper(alarms, len(valid)),
        "status": "ESTIMABLE" if len(valid) >= MIN_VALID else "INCONCLUSIVE",
    }


def calibrate_frozen_grid(dev_scores: list[float], thresholds: list[float]) -> dict[str, Any]:
    valid = [float(value) for value in dev_scores if math.isfinite(float(value))]
    if len(valid) < MIN_VALID:
        return {
            "status": "INCONCLUSIVE",
            "reason": "INSUFFICIENT_VALID_DEVELOPMENT_NULL_TRACES",
            "valid_replicates": len(valid),
            "grid": [],
            "selected_threshold": None,
            "kernel_only_threshold": None,
        }
    rows = []
    selected_c3 = None
    kernel_only = None
    for threshold in thresholds:
        result = one_sided_p0(valid, float(threshold))
        row = {"threshold": float(threshold), **result}
        rows.append(row)
        upper = result["wilson_u95_one_sided"]
        if upper is not None and upper <= 0.10 and kernel_only is None:
            kernel_only = float(threshold)
        if upper is not None and upper <= 0.085 and selected_c3 is None:
            selected_c3 = float(threshold)
    selected_row = next((row for row in rows if row["threshold"] == selected_c3), None)
    kernel_row = next((row for row in rows if row["threshold"] == kernel_only), None)
    return {
        "status": "CALIBRATED_C3_DEV" if selected_c3 is not None else "C3_DEV_GATE_FAIL",
        "valid_replicates": len(valid),
        "selected_threshold": selected_c3,
        "kernel_only_threshold_diagnostic": kernel_only,
        "selected_development": selected_row,
        "kernel_only_development_diagnostic": kernel_row,
        "c3_dev_u95_limit": 0.085,
        "kernel_dev_u95_limit": 0.10,
        "c3_dev_gate_pass": selected_row is not None and selected_row["wilson_u95_one_sided"] <= 0.085,
        "kernel_dev_gate_at_selected_threshold_pass": selected_row is not None and selected_row["wilson_u95_one_sided"] <= 0.10,
        "grid": rows,
    }


def trace_max_confirmed(detector: Any, trace: np.ndarray) -> float | None:
    result = detector.score_trace(trace)
    if result.get("status") != "OK":
        return None
    maximum = result.get("max_confirmed_score")
    # An eligible trace with no consecutive confirmed excursion has statistic zero.
    return 0.0 if maximum is None else float(maximum)


def case_key(case: dict[str, Any]) -> tuple[float, float, int] | None:
    if case.get("kind") != "INJECTION":
        return None
    return (
        round(float(case["magnitude_sigma"]), 6),
        round(float(case["position_fraction"]), 6),
        int(case["direction"]),
    )


def outcome_counts(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"tp": 0, "miss": 0, "invalid": 0, "not_eligible": 0, "wrong_direction": 0, "pre_onset_alerts": 0}
    delays = []
    for outcome in outcomes:
        status = outcome.get("status")
        if status == "DETECTED":
            counts["tp"] += 1
            if outcome.get("delay") is not None:
                delays.append(int(outcome["delay"]))
        elif status == "MISSED":
            counts["miss"] += 1
        elif status == "INVALID_INJECTION":
            counts["invalid"] += 1
        else:
            counts["not_eligible"] += 1
        counts["wrong_direction"] += int(outcome.get("wrong_direction_alert_count", 0))
        counts["pre_onset_alerts"] += int(outcome.get("pre_onset_alert_count", 0))
    denominator = counts["tp"] + counts["miss"]
    counts["valid_injection_denominator"] = denominator
    counts["recall"] = counts["tp"] / denominator if denominator else None
    counts["median_delay"] = float(np.median(delays)) if delays else None
    counts["p90_delay"] = float(np.percentile(delays, 90)) if delays else None
    return counts


def load_baselines(baseline_dir: Path) -> dict[str, Any]:
    mad = read_json(baseline_dir / "arm_isolated_pilot_mad.json")
    bartlett = read_json(baseline_dir / "arm_isolated_pilot_bartlett_lrv.json")
    provenance = read_json(baseline_dir / "execution_provenance.json")
    if provenance.get("workflow_run_id") != str(BASELINE_RUN_ID):
        raise ValueError("BASELINE_RUN_ID_MISMATCH")
    if provenance.get("execution_commit") != BASELINE_COMMIT:
        raise ValueError("BASELINE_COMMIT_MISMATCH")
    if provenance.get("recalibration_executed") is not False or provenance.get("new_null_traces_generated") != 0:
        raise ValueError("BASELINE_REUSE_CONTRACT_MISMATCH")
    if mad.get("status") != "COMPLETE" or bartlett.get("status") != "COMPLETE":
        raise ValueError("BASELINE_ARM_ARTIFACT_INCOMPLETE")
    return {"MAD": mad, "BARTLETT_LRV": bartlett, "provenance": provenance}


def baseline_metrics_for_series(baselines: dict[str, Any], sid: str) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for arm in ("MAD", "BARTLETT_LRV"):
        source = baselines[arm]
        eligible = sid in source.get("series", {})
        row: dict[str, Any] = {"eligible_in_source_run": eligible}
        for metric_key in ("POST_QUIET_HUBER", "A_FAST", "A_CONSENSUS"):
            metric = source.get("metrics", {}).get(metric_key, {}).get("per_series", {}).get(sid)
            if metric is None:
                row[metric_key] = None
            else:
                row[metric_key] = {
                    key: metric.get(key)
                    for key in ("tp", "miss", "valid_injection_denominator", "recall", "median_delay", "p90_delay")
                }
        output[arm] = row
    return output


def matched_baseline_metrics(
    baseline_rows: dict[str, Any], sid: str, evaluated_cases: list[dict[str, Any]],
    c3_outcomes_by_key: dict[tuple[float, float, int], dict[str, Any]],
) -> dict[str, Any]:
    output: dict[str, Any] = {}
    eligible_keys = {case_key(case) for case in evaluated_cases}
    eligible_keys.discard(None)
    for arm in ("MAD", "BARTLETT_LRV"):
        arm_row = baseline_rows[arm].get("series", {}).get(sid)
        arm_result: dict[str, Any] = {"eligible_in_source_run": arm_row is not None}
        if arm_row is None:
            for tool in ("POST_QUIET_HUBER", "A_FAST", "A_CONSENSUS"):
                arm_result[tool] = None
            output[arm] = arm_result
            continue
        cases_by_key = {case_key(case): case for case in arm_row.get("cases", []) if case_key(case) is not None}
        for tool in ("POST_QUIET_HUBER", "A_FAST", "A_CONSENSUS"):
            c3_hits = baseline_hits = 0
            c3_misses = baseline_misses = 0
            for key in sorted(eligible_keys):
                case = cases_by_key.get(key)
                baseline_outcome = case.get("tool_outputs", {}).get("outcomes", {}).get(tool) if case else None
                c3_outcome = c3_outcomes_by_key.get(key)
                if baseline_outcome is None or c3_outcome is None:
                    continue
                baseline_status = baseline_outcome.get("status")
                c3_status = c3_outcome.get("status")
                if baseline_status not in {"DETECTED", "MISSED"} or c3_status not in {"DETECTED", "MISSED"}:
                    continue
                if c3_status == "DETECTED":
                    c3_hits += 1
                else:
                    c3_misses += 1
                if baseline_status == "DETECTED":
                    baseline_hits += 1
                else:
                    baseline_misses += 1
            denominator = c3_hits + c3_misses
            arm_result[tool] = {
                "tp": baseline_hits,
                "miss": baseline_misses,
                "invalid": 0,
                "valid_injection_denominator": denominator,
                "recall": baseline_hits / denominator if denominator else None,
                "c3_tp_on_common_cases": c3_hits,
                "c3_miss_on_common_cases": c3_misses,
                "c3_recall_on_common_cases": c3_hits / denominator if denominator else None,
            }
        output[arm] = arm_result
    return output


def calibrate_position(
    x: np.ndarray, sid: str, position: float, context: dict[str, Any],
    contract: dict[str, Any], detector: Any,
) -> dict[str, Any]:
    onset = int(math.floor(position * len(x)))
    model = select_ar_model(x[:onset])
    cell: dict[str, Any] = {
        "position_fraction": position,
        "break_index": onset,
        "ar_model_status": model.get("status"),
        "ar_model_reason": model.get("reason"),
        "selected_ar_order": model.get("order"),
        "ar_coefficients": model.get("ar_coefficients"),
        "residual_sigma": model.get("residual_sigma"),
        "residual_pool_sha256": model.get("residual_pool_sha256"),
        "development_planned": REPLICATES,
        "holdout_planned": REPLICATES,
    }
    if model.get("status") != "OK":
        cell.update({"status": "AR_NOT_ELIGIBLE", "reason": model.get("reason")})
        return cell

    protocol_version = context["protocol"]["protocol_version"]
    threshold_grid = [float(value) for value in contract["frozen_threshold_grid"]]
    phase_scores: dict[str, list[float]] = {"development": [], "holdout": []}
    valid_counts: dict[str, int] = {"development": 0, "holdout": 0}
    invalid_counts: dict[str, int] = {"development": 0, "holdout": 0}
    seed_hashes: dict[str, str] = {}

    for phase in ("development", "holdout"):
        seeds = [
            deterministic_seed(protocol_version, sid, position, int(model["order"]), phase, replicate)
            for replicate in range(REPLICATES)
        ]
        seed_hashes[phase] = sha_bytes(canonical(seeds))
        for seed in seeds:
            trace = generate_ar_null_trace(
                model, x[: int(model["order"])], len(x), seed
            )
            score = trace_max_confirmed(detector, trace)
            if score is None or not math.isfinite(float(score)):
                invalid_counts[phase] += 1
                continue
            valid_counts[phase] += 1
            phase_scores[phase].append(float(score))

    development = calibrate_frozen_grid(phase_scores["development"], threshold_grid)
    cell["development_valid_replicates"] = valid_counts["development"]
    cell["development_invalid_replicates"] = invalid_counts["development"]
    cell["holdout_valid_replicates"] = valid_counts["holdout"]
    cell["holdout_invalid_replicates"] = invalid_counts["holdout"]
    cell["development_seed_ledger_sha256"] = seed_hashes["development"]
    cell["holdout_seed_ledger_sha256"] = seed_hashes["holdout"]
    cell["development_calibration"] = development

    selected = development.get("selected_threshold")
    if selected is None:
        cell.update({
            "status": "C3_DEV_GATE_FAIL" if valid_counts["development"] >= MIN_VALID else "NULL_INCONCLUSIVE",
            "frozen_threshold": None,
            "holdout_evaluation": {"status": "NOT_RUN_NO_C3_DEVELOPMENT_THRESHOLD"},
        })
        return cell

    holdout = one_sided_p0(phase_scores["holdout"], selected)
    holdout.update({
        "kernel_u95_limit": 0.10,
        "kernel_holdout_gate_pass": (
            holdout["wilson_u95_one_sided"] is not None
            and holdout["wilson_u95_one_sided"] <= 0.10
            and holdout["valid_replicates"] >= MIN_VALID
        ),
        "no_threshold_retuning": True,
    })
    cell["frozen_threshold"] = float(selected)
    cell["holdout_evaluation"] = holdout
    cell["status"] = (
        "CALIBRATED_DEV_AND_HOLDOUT_PASS"
        if holdout["kernel_holdout_gate_pass"]
        else "CALIBRATED_DEV_HOLDOUT_FAIL_OR_INCONCLUSIVE"
    )
    return cell


def run_series(sid: str, context: dict[str, Any], contract: dict[str, Any], baseline_rows: dict[str, Any]) -> dict[str, Any]:
    series = context["series"][sid]
    x = np.asarray(series["values"], dtype=float)
    detector = build_detector(contract)
    position_cells = {
        f"{position:.2f}": calibrate_position(x, sid, position, context, contract, detector)
        for position in POSITIONS
    }

    original_threshold = position_cells["0.50"].get("frozen_threshold")
    if original_threshold is None:
        original = {"status": "NOT_EVALUATED_NO_MIDPOINT_C3_THRESHOLD", "hit_count": None, "hits": []}
    else:
        result = detector.detect(x, threshold=float(original_threshold))
        original = {
            "status": result.get("status"),
            "threshold": float(original_threshold),
            "hit_count": int(result.get("event_count", len(result.get("hits", [])))),
            "hits": [
                {"index": int(hit["index"]), "sign": int(hit["sign"]), "score": float(hit["score"])}
                for hit in result.get("hits", [])
            ],
            "case_role": "ORIGINAL_UNANNOTATED_SERIES_NOT_INCLUDED_IN_RECALL",
        }

    outcomes: list[dict[str, Any]] = []
    evaluated_cases: list[dict[str, Any]] = []
    evaluated_outcomes: dict[tuple[float, float, int], dict[str, Any]] = {}
    for case_index, case in enumerate(injection_grid(x), start=1):
        key = f"{float(case.get('position_fraction', 0.3)):.2f}"
        cell = position_cells.get(key, {})
        threshold = cell.get("frozen_threshold")
        record: dict[str, Any] = {
            "case_index": case_index,
            "kind": "INJECTION",
            "magnitude_sigma": case.get("magnitude_sigma"),
            "position_fraction": case.get("position_fraction"),
            "direction": case.get("direction"),
            "true_break_index": case.get("true_break_index"),
        }
        if case.get("status") != "OK":
            outcome = {
                "status": "NOT_ELIGIBLE",
                "reason": case.get("reason", "INJECTION_CASE_NOT_ELIGIBLE"),
                "detected": False,
                "excluded_from_recall": True,
            }
        elif threshold is None:
            outcome = {
                "status": "NOT_ELIGIBLE",
                "reason": "NO_FROZEN_C3_DEVELOPMENT_THRESHOLD_FOR_POSITION",
                "detected": False,
                "excluded_from_recall": True,
            }
        else:
            detected = detector.detect(case["values"], threshold=float(threshold))
            normalized_hits = [
                {"detection_index": int(hit["index"]), "sign": int(hit["sign"])}
                for hit in detected.get("hits", [])
            ]
            outcome = evaluate_online_hits(
                normalized_hits,
                true_break_index=int(case["true_break_index"]),
                true_direction=int(case["direction"]),
            )
            record["detector_status"] = detected.get("status")
            record["frozen_threshold"] = float(threshold)
            if outcome.get("status") in {"DETECTED", "MISSED"}:
                evaluated_cases.append(case)
                evaluated_outcomes[case_key(case)] = outcome
        record["outcome"] = outcome
        outcomes.append(record)

    counts = outcome_counts([item["outcome"] for item in outcomes])
    baseline_published = baseline_metrics_for_series(baseline_rows, sid)
    baseline_matched = matched_baseline_metrics(baseline_rows, sid, evaluated_cases, evaluated_outcomes)
    return {
        "series_id": sid,
        "series_length": int(len(x)),
        "g1_failure_class": context["classes"][sid],
        "candidate_sha256": context["candidate_hashes"][sid],
        "input_representation": contract["representation_contract"]["declared_type"],
        "detector_class": type(detector).__name__,
        "position_cells": position_cells,
        "original_series_case": original,
        "injection_cases": outcomes,
        "injection_summary": counts,
        "evaluated_injection_cases": len(evaluated_cases),
        "baseline_run_id": BASELINE_RUN_ID,
        "baseline_published_full_run_metrics": baseline_published,
        "baseline_matched_to_c3_evaluated_cases": baseline_matched,
    }


def aggregate_baseline_published(baselines: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for arm in ("MAD", "BARTLETT_LRV"):
        data = baselines[arm]
        row = {"eligible_series_count": data["eligible_series_count"], "processed_cases": data["processed_cases"]}
        for name in ("POST_QUIET_HUBER", "A_FAST", "A_CONSENSUS"):
            metric = data["metrics"][name]
            row[name] = {
                "series_count": metric.get("series_count"),
                "mean_series_recall": metric.get("mean_recall"),
                "median_series_recall": metric.get("median_recall"),
                "series_cluster_bootstrap_95": metric.get("series_cluster_bootstrap_95"),
            }
        result[arm] = row
    return result


def aggregate_matched(rows: list[dict[str, Any]], arm: str, metric_name: str) -> dict[str, Any]:
    c3_values = []
    baseline_values = []
    matched_cases = 0
    for row in rows:
        baseline = row["baseline_matched_to_c3_evaluated_cases"].get(arm, {}).get(metric_name)
        if baseline is None or baseline.get("recall") is None or baseline.get("c3_recall_on_common_cases") is None:
            continue
        c3_values.append(float(baseline["c3_recall_on_common_cases"]))
        baseline_values.append(float(baseline["recall"]))
        matched_cases += int(baseline["valid_injection_denominator"])
    if not c3_values:
        return {"series_count": 0, "matched_case_count": 0, "mean_c3_series_recall": None, "mean_baseline_series_recall": None, "mean_delta_percentage_points": None}
    c3_mean = float(np.mean(c3_values))
    baseline_mean = float(np.mean(baseline_values))
    return {
        "series_count": len(c3_values),
        "matched_case_count": matched_cases,
        "mean_c3_series_recall": c3_mean,
        "mean_baseline_series_recall": baseline_mean,
        "mean_delta_percentage_points": (c3_mean - baseline_mean) * 100.0,
    }


def make_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# C1 Representation-Aware Causal MultiScale v2.4 — One-Shot Result",
        "",
        f"- Run ID: `{report['run_id']}`",
        f"- Commit SHA: `{report['commit_sha']}`",
        f"- Contract SHA-256: `{report['sha256']['source_contract']}`",
        f"- Prepared C1 input SHA-256: `{report['sha256']['prepared_zip']}`",
        f"- Frozen protocol SHA-256: `{report['sha256']['protocol']}`",
        f"- Comparator source: run `{BASELINE_RUN_ID}`, commit `{BASELINE_COMMIT}`",
        "- C1 input representation: `log_return`; routed to Flow without second differencing.",
        "- Thresholds/structural parameters were frozen in the source contract before execution.",
        "- Development selects thresholds; Holdout never selects or changes thresholds.",
        "",
        "## 20-series results",
        "",
        "| Series | n | G1 class | AR orders (.30/.50/.70) | Dev C3 pass | Holdout Kernel pass | C3 recall | Cases | Huber MAD | Huber Bartlett | A_FAST (matched) | A_CONSENSUS (matched) |",
        "|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in report["series"]:
        ar = "/".join(
            str(row["position_cells"][p].get("selected_ar_order") or "-")
            for p in ("0.30", "0.50", "0.70")
        )
        dev_pass = sum(
            bool(cell.get("development_calibration", {}).get("c3_dev_gate_pass"))
            for cell in row["position_cells"].values()
        )
        hold_pass = sum(
            bool(cell.get("holdout_evaluation", {}).get("kernel_holdout_gate_pass"))
            for cell in row["position_cells"].values()
        )
        def value(obj: Any) -> str:
            recall = obj.get("recall") if isinstance(obj, dict) else None
            return "n/a" if recall is None else f"{100.0 * float(recall):.1f}%"
        mad = row["baseline_matched_to_c3_evaluated_cases"]["MAD"]
        bartlett = row["baseline_matched_to_c3_evaluated_cases"]["BARTLETT_LRV"]
        lines.append(
            f"| `{row['series_id']}` | {row['series_length']} | {row['g1_failure_class']} | {ar} | "
            f"{dev_pass}/3 | {hold_pass}/3 | {value(row['injection_summary'])} | "
            f"{row['injection_summary']['valid_injection_denominator']}/{row['evaluated_injection_cases']} | "
            f"{value(mad.get('POST_QUIET_HUBER'))} | {value(bartlett.get('POST_QUIET_HUBER'))} | "
            f"{value(mad.get('A_FAST'))}/{value(bartlett.get('A_FAST'))} | "
            f"{value(mad.get('A_CONSENSUS'))}/{value(bartlett.get('A_CONSENSUS'))} |"
        )
    lines.extend(["", "## Aggregate baselines as published by run 45714251916", ""])
    lines.append("| Arm | Eligible series | Cases | Post-Quiet Huber mean | A_FAST mean | A_CONSENSUS mean |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for arm in ("MAD", "BARTLETT_LRV"):
        row = report["baseline_published_metrics"][arm]
        lines.append(
            f"| {arm} | {row['eligible_series_count']} | {row['processed_cases']} | "
            f"{100*row['POST_QUIET_HUBER']['mean_series_recall']:.2f}% | "
            f"{100*row['A_FAST']['mean_series_recall']:.2f}% | "
            f"{100*row['A_CONSENSUS']['mean_series_recall']:.2f}% |"
        )
    lines.extend(["", "## Matched-case comparison", ""])
    lines.append("| Baseline arm | Detector | Common series | Matched cases | C3 mean series recall | Baseline mean series recall | C3 − baseline (pp) |")
    lines.append("|---|---|---:|---:|---:|---:|---:|")
    for arm in ("MAD", "BARTLETT_LRV"):
        for metric in ("POST_QUIET_HUBER", "A_FAST", "A_CONSENSUS"):
            item = report["matched_case_aggregate"][arm][metric]
            fmt = lambda x: "n/a" if x is None else f"{100*x:.2f}%"
            delta = "n/a" if item["mean_delta_percentage_points"] is None else f"{item['mean_delta_percentage_points']:+.2f}"
            lines.append(
                f"| {arm} | {metric} | {item['series_count']} | {item['matched_case_count']} | "
                f"{fmt(item['mean_c3_series_recall'])} | {fmt(item['mean_baseline_series_recall'])} | {delta} |"
            )
    lines.extend([
        "",
        "## Gate interpretation",
        "",
        "- C3 Development threshold selection limit: one-sided Wilson U95 ≤ 0.085.",
        "- Shared Kernel Development and Holdout limit: one-sided Wilson U95 ≤ 0.10.",
        "- A threshold is never selected or adjusted using Holdout.",
        "- Cells without a Development threshold passing the stricter C3 gate remain uncalibrated; their injection cases are recorded as not eligible, not silently omitted.",
        "- The original series is evaluated once at the frozen midpoint-position threshold and is excluded from recall because no historical truth label exists.",
        "- This is an injected-break validation; it is not a historical event evaluation or production authorization.",
        "",
        "## Reproducibility",
        "",
        f"- Replay command: `{report['replay_command']}`",
        f"- Artifact SHA-256 inventory: `SHA256SUMS.txt`",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-zip", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--protocol", required=True)
    parser.add_argument("--selection-json", required=True)
    parser.add_argument("--g1-shards-dir", required=True)
    parser.add_argument("--baseline-dir", required=True)
    parser.add_argument("--source-contract", default="p1_4_validation/c3/c1_source_representation_contract_v1.json")
    parser.add_argument("--output", default="artifacts/p1_4/c1_representation_aware")
    args = parser.parse_args()

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    run_id = os.environ.get("GITHUB_RUN_ID")
    commit_sha = os.environ.get("GITHUB_SHA")
    if not run_id or not commit_sha:
        raise RuntimeError("GITHUB_RUN_ID_AND_SHA_REQUIRED_FOR_REPRODUCIBLE_EXECUTION")

    context, contract = load_context(args)
    baseline_zip = Path(args.baseline_dir).parent / "c1-baseline-run-45714251916.zip"
    if not baseline_zip.is_file() or sha_file(baseline_zip) != EXPECTED["baseline_artifact_sha256"]:
        raise ValueError("BASELINE_ARTIFACT_ZIP_SHA256_MISMATCH")
    baselines = load_baselines(Path(args.baseline_dir))

    series_rows = []
    for index, sid in enumerate(context["c1_ids"], start=1):
        print(f"[{index}/20] C1 series {sid}", flush=True)
        row = run_series(sid, context, contract, baselines)
        series_rows.append(row)
        write_json(output_dir / f"series_{index:02d}.json", row)

    adapter_path = ROOT / "p1_4_validation" / "c3" / "representation_aware_series_adapter.py"
    detector_path = ROOT / "p1_4_validation" / "c3" / "causal_multiscale_adaptive.py"
    profile_path = ROOT / "p1_4_validation" / "c3" / "causal_multiscale_adaptive_profile_v1.json"
    baseline_metrics = aggregate_baseline_published(baselines)
    all_cells = [cell for row in series_rows for cell in row["position_cells"].values()]
    calibration_summary = {
        "planned_series": 20,
        "completed_series": len(series_rows),
        "planned_series_position_cells": 60,
        "ar_models_ok": sum(cell.get("ar_model_status") == "OK" for cell in all_cells),
        "c3_development_gate_pass": sum(bool(cell.get("development_calibration", {}).get("c3_dev_gate_pass")) for cell in all_cells),
        "holdout_kernel_gate_pass": sum(bool(cell.get("holdout_evaluation", {}).get("kernel_holdout_gate_pass")) for cell in all_cells),
        "kernel_only_threshold_without_c3_pass": sum(
            cell.get("development_calibration", {}).get("selected_threshold") is None
            and cell.get("development_calibration", {}).get("kernel_only_threshold_diagnostic") is not None
            for cell in all_cells
        ),
        "series_with_estimable_injection_recall": sum(row["injection_summary"]["recall"] is not None for row in series_rows),
        "injection_cases_planned": 20 * 18,
        "injection_cases_evaluated": sum(row["evaluated_injection_cases"] for row in series_rows),
    }
    null_trace_count_generated = sum(
        int(cell.get("development_valid_replicates", 0)) + int(cell.get("development_invalid_replicates", 0))
        + int(cell.get("holdout_valid_replicates", 0)) + int(cell.get("holdout_invalid_replicates", 0))
        for cell in all_cells
    )
    matched = {
        arm: {
            metric: aggregate_matched(series_rows, arm, metric)
            for metric in ("POST_QUIET_HUBER", "A_FAST", "A_CONSENSUS")
        }
        for arm in ("MAD", "BARTLETT_LRV")
    }
    replay = (
        "python p1_4_validation/c3/run_c1_representation_aware_multiscale.py "
        "--prepared-zip /tmp/c1-inputs/prepared.zip "
        "--manifest p1_4_validation/cohort_manifest.json "
        "--protocol p1_4_validation/pilot_protocol.json "
        "--selection-json /tmp/c1-inputs/cohort_selection.json "
        "--g1-shards-dir /tmp/c1-inputs/g1-shards "
        "--baseline-dir /tmp/c1-inputs/baseline "
        "--output artifacts/p1_4/c1_representation_aware"
    )
    report = {
        "artifact_type": "CHAOS_C1_REPRESENTATION_AWARE_C3_V24_ONE_SHOT_REPORT",
        "status": "COMPLETE" if len(series_rows) == 20 else "PARTIAL",
        "run_id": str(run_id),
        "commit_sha": commit_sha,
        "source_branch": "experiment/c1-representation-aware-multiscale-v1",
        "input_representation": contract["representation_contract"]["declared_type"],
        "detector_class": type(build_detector(contract)).__name__,
        "threshold_grid_frozen_before_execution": contract["frozen_threshold_grid"],
        "frozen_detector_parameters": contract["frozen_detector_parameters"],
        "calibration_contract": contract["calibration_contract"],
        "injection_contract": contract["injection_contract"],
        "source_calibration_run_id": 45707752707,
        "baseline_run_id": BASELINE_RUN_ID,
        "baseline_commit": BASELINE_COMMIT,
        "baseline_published_metrics": baseline_metrics,
        "calibration_summary": calibration_summary,
        "null_trace_count_generated": null_trace_count_generated,
        "matched_case_aggregate": matched,
        "series": series_rows,
        "replay_command": replay,
        "sha256": {
            "source_contract": sha_file(Path(args.source_contract)),
            "adapter": sha_file(adapter_path),
            "detector_v24_unchanged": sha_file(detector_path),
            "c3_reference_profile": sha_file(profile_path),
            "prepared_zip": sha_file(Path(args.prepared_zip)),
            "protocol": sha_file(Path(args.protocol)),
            "cohort_manifest": sha_file(Path(args.manifest)),
            "selection_json": sha_file(Path(args.selection_json)),
            "baseline_artifact_zip": sha_file(baseline_zip),
            "runner": sha_file(Path(__file__)),
            "g1_shards": context["source_sha256"]["g1_shards"],
        },
    }
    write_json(output_dir / "c1_representation_aware_report.json", report)
    with (output_dir / "c1_representation_aware_report.csv").open("w", newline="", encoding="utf-8") as handle:
        columns = [
            "series_id", "series_length", "g1_failure_class", "representation", "detector_class",
            "ar_order_030", "ar_order_050", "ar_order_070",
            "dev_c3_pass_cells", "holdout_kernel_pass_cells",
            "recall", "tp", "miss", "invalid", "not_eligible", "valid_injection_denominator",
            "huber_mad_matched_recall", "huber_bartlett_matched_recall",
            "a_fast_mad_matched_recall", "a_fast_bartlett_matched_recall",
            "a_consensus_mad_matched_recall", "a_consensus_bartlett_matched_recall",
        ]
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in series_rows:
            cells = row["position_cells"]
            dev_pass = sum(bool(cells[p].get("development_calibration", {}).get("c3_dev_gate_pass")) for p in ("0.30", "0.50", "0.70"))
            hold_pass = sum(bool(cells[p].get("holdout_evaluation", {}).get("kernel_holdout_gate_pass")) for p in ("0.30", "0.50", "0.70"))
            mad = row["baseline_matched_to_c3_evaluated_cases"]["MAD"]
            bart = row["baseline_matched_to_c3_evaluated_cases"]["BARTLETT_LRV"]
            writer.writerow({
                "series_id": row["series_id"], "series_length": row["series_length"],
                "g1_failure_class": row["g1_failure_class"], "representation": row["input_representation"],
                "detector_class": row["detector_class"],
                "ar_order_030": cells["0.30"].get("selected_ar_order"),
                "ar_order_050": cells["0.50"].get("selected_ar_order"),
                "ar_order_070": cells["0.70"].get("selected_ar_order"),
                "dev_c3_pass_cells": dev_pass, "holdout_kernel_pass_cells": hold_pass,
                "recall": row["injection_summary"]["recall"], "tp": row["injection_summary"]["tp"],
                "miss": row["injection_summary"]["miss"], "invalid": row["injection_summary"]["invalid"],
                "not_eligible": row["injection_summary"]["not_eligible"],
                "valid_injection_denominator": row["injection_summary"]["valid_injection_denominator"],
                "huber_mad_matched_recall": (mad["POST_QUIET_HUBER"] or {}).get("recall"),
                "huber_bartlett_matched_recall": (bart["POST_QUIET_HUBER"] or {}).get("recall"),
                "a_fast_mad_matched_recall": (mad["A_FAST"] or {}).get("recall"),
                "a_fast_bartlett_matched_recall": (bart["A_FAST"] or {}).get("recall"),
                "a_consensus_mad_matched_recall": (mad["A_CONSENSUS"] or {}).get("recall"),
                "a_consensus_bartlett_matched_recall": (bart["A_CONSENSUS"] or {}).get("recall"),
            })

    (output_dir / "C1_REPRESENTATION_AWARE_REPORT.md").write_text(make_markdown(report), encoding="utf-8")
    provenance = {
        "artifact_type": "CHAOS_C1_REPRESENTATION_AWARE_EXECUTION_PROVENANCE",
        "workflow_run_id": str(run_id),
        "execution_commit": commit_sha,
        "branch": "experiment/c1-representation-aware-multiscale-v1",
        "source_calibration_run_id": 45707752707,
        "baseline_run_id": BASELINE_RUN_ID,
        "baseline_commit": BASELINE_COMMIT,
        "recalibration_of_huber": False,
        "detector_v24_math_modified": False,
        "development_replicates_per_series_position": REPLICATES,
        "holdout_replicates_per_series_position": REPLICATES,
        "series_count": len(series_rows),
        "null_trace_count_planned": len(series_rows) * len(POSITIONS) * 2 * REPLICATES,
        "null_trace_count_generated": null_trace_count_generated,
        "threshold_retuning_after_holdout": False,
        "replay_command": replay,
        "sha256": report["sha256"],
    }
    write_json(output_dir / "execution_provenance.json", provenance)
    inventory = []
    for path in sorted(output_dir.iterdir()):
        if path.is_file() and path.name != "SHA256SUMS.txt":
            inventory.append(f"{sha_file(path)}  {path.name}")
    (output_dir / "SHA256SUMS.txt").write_text("\n".join(inventory) + "\n", encoding="utf-8")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary_handle:
            summary_handle.write(make_markdown(report))
    print(f"RUN_ID={run_id}", flush=True)
    print(f"COMMIT_SHA={commit_sha}", flush=True)
    print(f"SERIES_COMPLETED={len(series_rows)}/20", flush=True)
    print(f"REPORT_SHA256={sha_file(output_dir / 'c1_representation_aware_report.json')}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
