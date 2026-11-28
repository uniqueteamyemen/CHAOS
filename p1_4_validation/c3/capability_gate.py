from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping

from chaos_governance_kernel.capability_envelope import (
    _validate_schema,
    assess_capability,
    load_envelope,
)

ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = ROOT / "p1_4_validation" / "c3" / "causal_multiscale_adaptive_profile_v1.json"
SCHEMA_PATH = ROOT / "p1_4_validation" / "c3" / "causal_multiscale_adaptive_profile_v1.schema.json"
CAPABILITY_ID = "CAUSAL_MULTISCALE_ADAPTIVE"


def load_profile() -> dict[str, Any]:
    profile = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    _validate_schema(profile, schema, "$", schema)
    envelope = load_envelope()
    gates = profile["calibration_gates"]
    controls = envelope["common_controls"]
    if gates["minimum_valid_null_replicates"] != controls["minimum_valid_null_replicates"]:
        raise ValueError("PROFILE_KERNEL_NULL_REPLICATE_MINIMUM_MISMATCH")
    if gates["holdout_wilson_u95_max"] != controls["per_series_null_p0_target"]:
        raise ValueError("PROFILE_KERNEL_HOLDOUT_P0_TARGET_MISMATCH")
    if gates["development_wilson_u95_max"] > controls["per_series_null_p0_target"]:
        raise ValueError("PROFILE_DEVELOPMENT_GATE_MUST_NOT_EXCEED_KERNEL_TARGET")
    return profile



def build_detector(series_id: str):
    """Instantiate only the frozen v2.4 detector selected by the approved profile."""
    from p1_4_validation.c3.causal_multiscale_adaptive import (
        CausalMultiScaleExcursionDetector,
        CausalMultiScaleFlowDetector,
    )

    profile = load_profile()
    spec = profile["series"].get(series_id)
    if spec is None:
        raise KeyError(f"C3_PROFILE_SERIES_NOT_REGISTERED:{series_id}")
    shared = profile["shared_parameters"]
    kwargs = {
        "windows": tuple(int(value) for value in spec["windows"]),
        "baseline_points": int(shared["baseline_points"]),
        "guard_points": int(spec["guard_points"]),
        "initial_quiet_points": int(shared["initial_quiet_points"]),
        "confirm_points": int(shared["confirm_points"]),
    }
    if spec["detector_class"] == "CausalMultiScaleFlowDetector":
        return CausalMultiScaleFlowDetector(
            **kwargs,
            rearm_quiet_points=int(spec["rearm_quiet_points"]),
        )
    if spec["detector_class"] == "CausalMultiScaleExcursionDetector":
        return CausalMultiScaleExcursionDetector(**kwargs)
    raise ValueError(f"C3_PROFILE_DETECTOR_CLASS_NOT_ALLOWED:{series_id}")



def _valid_probability(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and 0.0 <= float(value) <= 1.0
    )


def assess_c3_capability(
    series_id: str,
    *,
    threshold: float,
    observations: int,
    prebreak_observations: int,
    online: bool,
    development_wilson_u95: float,
    holdout_wilson_u95: float,
    per_series_null_calibrated: bool,
    valid_null_replicates: int,
    reset_rearm_implemented: bool,
    active_failure_conditions: tuple[str, ...] | list[str] = (),
    mitigated_failure_conditions: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Apply the stricter C3 risk contract, then the unchanged shared kernel gate."""
    profile = load_profile()
    spec = profile["series"].get(series_id)
    reasons: list[str] = []
    if spec is None:
        reasons.append("C3_PROFILE_SERIES_NOT_REGISTERED")
    if not _valid_probability(development_wilson_u95):
        reasons.append("C3_DEVELOPMENT_WILSON_U95_REQUIRED")
    elif float(development_wilson_u95) > profile["calibration_gates"]["development_wilson_u95_max"]:
        reasons.append("C3_DEVELOPMENT_WILSON_U95_EXCEEDS_0_085")
    if not _valid_probability(holdout_wilson_u95):
        reasons.append("C3_HOLDOUT_WILSON_U95_REQUIRED")
    elif float(holdout_wilson_u95) > profile["calibration_gates"]["holdout_wilson_u95_max"]:
        reasons.append("C3_HOLDOUT_WILSON_U95_EXCEEDS_0_10")
    if spec is not None:
        if not isinstance(threshold, (int, float)) or isinstance(threshold, bool) or not math.isfinite(float(threshold)):
            reasons.append("C3_FROZEN_THRESHOLD_REQUIRED")
        elif not math.isclose(float(threshold), float(spec["threshold"]), rel_tol=0.0, abs_tol=1e-12):
            reasons.append("C3_FROZEN_THRESHOLD_MISMATCH")
    if reasons:
        return {
            "tool": CAPABILITY_ID,
            "operation": "online_detect",
            "requested_role": "online_detector",
            "status": "NOT_ELIGIBLE",
            "reason_codes": reasons,
            "authorizes_production": False,
            "profile_id": profile["profile_id"],
            "c3_risk_gate": {
                "status": "FAIL",
                "development_wilson_u95": development_wilson_u95,
                "development_limit": profile["calibration_gates"]["development_wilson_u95_max"],
                "holdout_wilson_u95": holdout_wilson_u95,
                "holdout_limit": profile["calibration_gates"]["holdout_wilson_u95_max"],
            },
        }

    decision = assess_capability(
        CAPABILITY_ID,
        operation="online_detect",
        intended_role="online_detector",
        observations=observations,
        prebreak_observations=prebreak_observations,
        online=online,
        active_failure_conditions=active_failure_conditions,
        mitigated_failure_conditions=mitigated_failure_conditions,
        context={
            "per_series_null_calibrated": per_series_null_calibrated,
            "development_p0_wilson_upper": float(development_wilson_u95),
            "valid_null_replicates": valid_null_replicates,
            "reset_rearm_implemented": reset_rearm_implemented,
        },
    )
    decision["profile_id"] = profile["profile_id"]
    decision["selected_series_profile"] = dict(spec)
    decision["c3_risk_gate"] = {
        "status": "PASS",
        "development_wilson_u95": float(development_wilson_u95),
        "development_limit": profile["calibration_gates"]["development_wilson_u95_max"],
        "holdout_wilson_u95": float(holdout_wilson_u95),
        "holdout_limit": profile["calibration_gates"]["holdout_wilson_u95_max"],
    }
    return decision
