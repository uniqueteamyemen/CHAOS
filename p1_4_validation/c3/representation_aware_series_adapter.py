"""Select the frozen C3 v2.4 multiscale detector from declared input representation.

This adapter deliberately does not inspect series identifiers or infer transforms from
numeric values. It does not modify the detector implementations.
"""
from __future__ import annotations

from typing import Any, Mapping

from .causal_multiscale_adaptive import (
    CausalMultiScaleExcursionDetector,
    CausalMultiScaleFlowDetector,
)

SUPPORTED = {
    "source_level": (CausalMultiScaleExcursionDetector, 0),
    "log_return": (CausalMultiScaleFlowDetector, 1),
    "first_difference": (CausalMultiScaleFlowDetector, 1),
}


def build_detector(source_contract: Mapping[str, Any]):
    """Build the v2.4 detector using only the representation declared by the source contract."""
    representation = source_contract.get("representation_contract", {})
    kind = representation.get("declared_type")
    if kind not in SUPPORTED:
        raise ValueError(f"UNSUPPORTED_OR_MISSING_SOURCE_REPRESENTATION:{kind!r}")

    expected_depth = SUPPORTED[kind][1]
    if representation.get("fail_closed") is not True:
        raise ValueError("SOURCE_REPRESENTATION_CONTRACT_MUST_FAIL_CLOSED")
    if representation.get("series_identifier_must_not_select_representation") is not True:
        raise ValueError("SERIES_ID_BASED_REPRESENTATION_SELECTION_FORBIDDEN")

    evidence = source_contract.get("source_evidence", {})
    if int(evidence.get("derivative_depth", -1)) != expected_depth:
        raise ValueError("SOURCE_REPRESENTATION_DERIVATIVE_DEPTH_MISMATCH")

    parameters = source_contract.get("frozen_detector_parameters")
    if not isinstance(parameters, Mapping):
        raise ValueError("FROZEN_DETECTOR_PARAMETERS_MISSING")

    kwargs = {
        "windows": tuple(int(value) for value in parameters["windows"]),
        "baseline_points": int(parameters["baseline_points"]),
        "guard_points": int(parameters["guard_points"]),
        "initial_quiet_points": int(parameters["initial_quiet_points"]),
        "confirm_points": int(parameters["confirm_points"]),
    }
    detector_class, _ = SUPPORTED[kind]
    if detector_class is CausalMultiScaleFlowDetector:
        return detector_class(
            **kwargs,
            rearm_quiet_points=int(parameters["rearm_quiet_points"]),
        )
    return detector_class(**kwargs)
