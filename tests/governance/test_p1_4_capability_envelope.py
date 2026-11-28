from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from chaos_governance_kernel.capability_envelope import (
    CapabilityViolation, assess_capability, load_envelope, require_capability
)
from p1_4_validation.c3.capability_gate import assess_c3_capability, load_profile

ROOT = Path(__file__).resolve().parents[2]


class CapabilityEnvelopeTests(unittest.TestCase):
    def test_envelope_loads_against_json_schema_and_has_ten_contract_fields(self):
        doc = load_envelope()
        self.assertEqual(doc["decision_contract"]["default"], "fail_closed")
        self.assertFalse(doc["decision_contract"]["production_authorization"])
        required = {
            "name", "role", "time_semantics", "allowed_operations", "input_contract",
            "output_contract", "minimum_observations", "restricted_uses",
            "implementation_status", "validation_history"
        }
        for spec in doc["capabilities"].values():
            self.assertTrue(required.issubset(spec))

    def test_focus_contract_has_unique_40_20_windows_and_minimum_length(self):
        envelope = load_envelope()
        focus = envelope["capabilities"]["FOCUS_RESET_ARL_PILOT"]
        contract = focus["input_contract"]
        self.assertEqual(len(contract), len(set(contract)))
        self.assertEqual(contract.count("40_initial_calibration_observations"), 1)
        self.assertEqual(contract.count("20_post_hit_rearm_calibration_observations"), 1)
        self.assertEqual(focus["minimum_observations"], 150)

    def test_c1_manifest_and_cohort_counts_are_pinned(self):
        m = json.loads((ROOT / "p1_4_validation" / "cohort_manifest.json").read_text(encoding="utf-8"))
        c1, c2 = m["cohorts"]["C1"], m["cohorts"]["C2"]
        self.assertEqual((c1["original_count_claimed"], c1["verified_count"]), (147, 147))
        self.assertEqual(c1["criterion_breakdown"]["g1_fail_total"], 147)
        self.assertEqual(c1["discrepancy_severity"], "material")
        self.assertEqual(c1["pilot_failure_class_counts"], {
            "ADF_PASS_KPSS_FAIL": 12,
            "ADF_FAIL_KPSS_FAIL": 6,
            "ADF_FAIL_KPSS_PASS": 2,
        })
        self.assertTrue(c1["pilot_stratification_summary"]["minimum_quotas_satisfied"])
        self.assertEqual((c2["original_count_claimed"], c2["verified_count"]), (50, 50))
        self.assertEqual(m["pilot_scope"]["series_count"], 40)
        self.assertEqual(m["pilot_scope"]["run_cases"], 760)

    def test_unknown_capability_fails_closed(self):
        d = assess_capability("UNREGISTERED", operation="online_detect", observations=100, online=True)
        self.assertEqual(d["status"], "NOT_ELIGIBLE")
        self.assertEqual(d["reason_codes"], ["UNKNOWN_CAPABILITY"])

    def test_focus_blocked_without_reset_rearm_and_per_series_p0(self):
        d = assess_capability("FOCuS", operation="online_detect", intended_role="online_detector",
                              observations=200, prebreak_observations=80, online=True)
        self.assertEqual(d["status"], "NOT_ELIGIBLE")
        self.assertIn("RESET_REARM_REQUIRED", d["reason_codes"])
        self.assertIn("PER_SERIES_NULL_CALIBRATION_REQUIRED", d["reason_codes"])

    def test_huber_mad_pilot_eligible_only_after_per_series_p0_gate(self):
        args = dict(operation="online_detect", intended_role="online_detector",
                    observations=120, prebreak_observations=40, online=True,
                    context={"per_series_null_calibrated": True,
                             "development_p0_wilson_upper": 0.09,
                             "valid_null_replicates": 1000})
        self.assertEqual(assess_capability("POST_QUIET_HUBER_MAD", **args)["status"], "PILOT_ELIGIBLE")
        args["context"]["development_p0_wilson_upper"] = 0.11
        self.assertIn("PER_SERIES_P0_UPPER_BOUND_EXCEEDS_TARGET",
                      assess_capability("POST_QUIET_HUBER_MAD", **args)["reason_codes"])

    def test_huber_bartlett_is_detector_variant_but_bartlett_is_not_standalone(self):
        args = dict(operation="online_detect", intended_role="online_detector",
                    observations=120, prebreak_observations=40, online=True,
                    context={"per_series_null_calibrated": True,
                             "development_p0_wilson_upper": 0.08,
                             "valid_null_replicates": 1000})
        self.assertEqual(assess_capability("POST_QUIET_HUBER_BARTLETT", **args)["status"], "PILOT_ELIGIBLE")
        d = assess_capability("Bartlett_LRV", operation="emit_alarm", intended_role="online_detector",
                              observations=40, online=True, context={"standalone": True})
        self.assertEqual(d["status"], "NOT_ELIGIBLE")
        self.assertIn("CALIBRATOR_CANNOT_EMIT_DETECTOR_EVENTS", d["reason_codes"])

    def test_bocpd_requires_complete_posterior_export(self):
        args = dict(operation="emit_run_length_features", intended_role="feature_generator",
                    observations=120, prebreak_observations=40, online=True)
        d = assess_capability("BOCPD", **args)
        self.assertIn("FULL_RUN_LENGTH_POSTERIOR_REQUIRED", d["reason_codes"])
        self.assertNotIn("IMPLEMENTATION_NOT_READY", " ".join(d["reason_codes"]))
        args["context"] = {"full_run_length_pmf_exported": True}
        ready = assess_capability("BOCPD", **args)
        self.assertEqual(ready["status"], "PILOT_ELIGIBLE")
        self.assertFalse(ready["authorizes_production"])

    def test_focus_reset_rearm_adapter_requires_per_series_p0(self):
        args = dict(operation="online_detect", intended_role="online_detector",
                    observations=160, prebreak_observations=40, online=True,
                    context={"reset_rearm_implemented": True,
                             "per_series_null_calibrated": True,
                             "development_p0_wilson_upper": 0.08,
                             "valid_null_replicates": 1000})
        decision = assess_capability("FOCUS_RESET_ARL_PILOT", **args)
        self.assertEqual(decision["status"], "PILOT_ELIGIBLE")
        self.assertFalse(decision["authorizes_production"])

    def test_focus_reset_rearm_requires_minimum_150_observations(self):
        args = dict(operation="online_detect", intended_role="online_detector",
                    observations=149, prebreak_observations=40, online=True,
                    context={"reset_rearm_implemented": True,
                             "per_series_null_calibrated": True,
                             "development_p0_wilson_upper": 0.08,
                             "valid_null_replicates": 1000})
        decision = assess_capability("FOCUS_RESET_ARL_PILOT", **args)
        self.assertEqual(decision["status"], "NOT_ELIGIBLE")
        self.assertIn("MINIMUM_OBSERVATIONS_NOT_MET", decision["reason_codes"])
        args["observations"] = 150
        eligible = assess_capability("FOCUS_RESET_ARL_PILOT", **args)
        self.assertEqual(eligible["status"], "PILOT_ELIGIBLE")

    def test_rfpop_is_retrospective_and_requires_frozen_penalty(self):
        args = dict(operation="retrospective_segment", intended_role="offline_segmenter",
                    observations=120, online=False)
        d = assess_capability("R-FPOP", **args)
        self.assertIn("R_FPOP_PENALTY_MUST_BE_FROZEN_BEFORE_HOLDOUT", d["reason_codes"])
        args["context"] = {"penalty_frozen_before_holdout": True}
        d = assess_capability("R-FPOP", **args)
        self.assertEqual(d["status"], "PILOT_ELIGIBLE")
        args["online"] = True
        self.assertIn("RETROSPECTIVE_TOOL_CANNOT_RUN_ONLINE", assess_capability("R-FPOP", **args)["reason_codes"])

    def test_bartlett_requires_allowed_parent(self):
        d = assess_capability("Bartlett_LRV", operation="calibrate_scale",
                              intended_role="calibrator", observations=40,
                              parent_tool="BOCPD", context={"standalone": False})
        self.assertIn("PARENT_TOOL_NOT_ALLOWED", d["reason_codes"])

    def test_eligible_does_not_authorize_production(self):
        args = dict(operation="retrospective_segment", intended_role="offline_segmenter",
                    observations=120, online=False,
                    context={"penalty_frozen_before_holdout": True})
        d = assess_capability("R-FPOP", **args)
        self.assertEqual(d["status"], "PILOT_ELIGIBLE")
        self.assertFalse(d["authorizes_production"])
        self.assertEqual(d["scientific_validation_status"], "PENDING")

    def test_require_capability_raises_for_blocked_runner(self):
        with self.assertRaises(CapabilityViolation):
            require_capability("FOCuS", operation="online_detect", intended_role="online_detector",
                               observations=100, prebreak_observations=40, online=True)



    def _valid_multiscale_gate_args(self):
        profile = load_profile()
        return {
            "series_id": "PAYEMS",
            "threshold": profile["series"]["PAYEMS"]["threshold"],
            "observations": 260,
            "prebreak_observations": 40,
            "online": True,
            "development_wilson_u95": 0.07360,
            "holdout_wilson_u95": 0.06347,
            "per_series_null_calibrated": True,
            "valid_null_replicates": 2000,
            "reset_rearm_implemented": True,
        }

    def test_multiscale_development_gate_fails_above_0_085(self):
        args = self._valid_multiscale_gate_args()
        args["development_wilson_u95"] = 0.08501
        decision = assess_c3_capability(**args)
        self.assertEqual(decision["status"], "NOT_ELIGIBLE")
        self.assertIn("C3_DEVELOPMENT_WILSON_U95_EXCEEDS_0_085", decision["reason_codes"])

    def test_multiscale_holdout_gate_fails_above_0_10(self):
        args = self._valid_multiscale_gate_args()
        args["holdout_wilson_u95"] = 0.10001
        decision = assess_c3_capability(**args)
        self.assertEqual(decision["status"], "NOT_ELIGIBLE")
        self.assertIn("C3_HOLDOUT_WILSON_U95_EXCEEDS_0_10", decision["reason_codes"])

    def test_multiscale_kernel_still_fails_above_its_0_10_target(self):
        decision = assess_capability(
            "CAUSAL_MULTISCALE_ADAPTIVE",
            operation="online_detect", intended_role="online_detector",
            observations=260, prebreak_observations=40, online=True,
            context={
                "per_series_null_calibrated": True,
                "development_p0_wilson_upper": 0.10001,
                "valid_null_replicates": 1000,
                "reset_rearm_implemented": True,
            },
        )
        self.assertEqual(decision["status"], "NOT_ELIGIBLE")
        self.assertIn("PER_SERIES_P0_UPPER_BOUND_EXCEEDS_TARGET", decision["reason_codes"])

    def test_multiscale_kernel_rejects_fewer_than_950_null_replicates(self):
        decision = assess_capability(
            "CAUSAL_MULTISCALE_ADAPTIVE",
            operation="online_detect", intended_role="online_detector",
            observations=260, prebreak_observations=40, online=True,
            context={
                "per_series_null_calibrated": True,
                "development_p0_wilson_upper": 0.08,
                "valid_null_replicates": 949,
                "reset_rearm_implemented": True,
            },
        )
        self.assertEqual(decision["status"], "NOT_ELIGIBLE")
        self.assertIn("INSUFFICIENT_VALID_NULL_REPLICATES", decision["reason_codes"])

    def test_multiscale_kernel_requires_verified_reset_rearm(self):
        decision = assess_capability(
            "CAUSAL_MULTISCALE_ADAPTIVE",
            operation="online_detect", intended_role="online_detector",
            observations=260, prebreak_observations=40, online=True,
            context={
                "per_series_null_calibrated": True,
                "development_p0_wilson_upper": 0.08,
                "valid_null_replicates": 1000,
                "reset_rearm_implemented": False,
            },
        )
        self.assertEqual(decision["status"], "NOT_ELIGIBLE")
        self.assertIn("RESET_REARM_REQUIRED", decision["reason_codes"])

    def test_multiscale_unmitigated_slow_trough_is_rejected(self):
        args = self._valid_multiscale_gate_args()
        decision = assess_c3_capability(**args, active_failure_conditions=["cyclical_slow_troughs"])
        self.assertEqual(decision["status"], "NOT_ELIGIBLE")
        self.assertIn(
            "KNOWN_FAILURE_CONDITION_UNMITIGATED:cyclical_slow_troughs",
            decision["reason_codes"],
        )

    def test_multiscale_is_pilot_eligible_only_inside_all_declared_gates(self):
        args = self._valid_multiscale_gate_args()
        decision = assess_c3_capability(**args)
        self.assertEqual(decision["status"], "PILOT_ELIGIBLE")
        self.assertFalse(decision["authorizes_production"])
        self.assertEqual(decision["c3_risk_gate"]["status"], "PASS")

    def test_multiscale_profile_rejects_unregistered_series_and_wrong_threshold(self):
        args = self._valid_multiscale_gate_args()
        args["series_id"] = "NON_REGISTERED_SERIES"
        decision = assess_c3_capability(**args)
        self.assertIn("C3_PROFILE_SERIES_NOT_REGISTERED", decision["reason_codes"])
        args = self._valid_multiscale_gate_args()
        args["threshold"] = 2.8
        decision = assess_c3_capability(**args)
        self.assertIn("C3_FROZEN_THRESHOLD_MISMATCH", decision["reason_codes"])

    def test_ten_existing_capabilities_and_common_controls_are_byte_semantically_unchanged(self):
        doc = load_envelope()
        self.assertEqual(set(doc["capabilities"]) - {"CAUSAL_MULTISCALE_ADAPTIVE"}, {
            "FOCuS", "FOCUS_RESET_ARL_PILOT", "POST_QUIET_HUBER_MAD",
            "POST_QUIET_HUBER_BARTLETT", "BOCPD", "R-FPOP", "Bartlett_LRV",
            "A_FAST", "A_CONSENSUS", "A_FAST_BARTLETT_PILOT",
        })
        self.assertEqual(doc["common_controls"]["per_series_null_p0_target"], 0.10)
        self.assertEqual(doc["common_controls"]["minimum_valid_null_replicates"], 950)
        legacy = {
            "common_controls": doc["common_controls"],
            "capabilities": {
                key: value for key, value in doc["capabilities"].items()
                if key != "CAUSAL_MULTISCALE_ADAPTIVE"
            },
        }
        digest = hashlib.sha256(json.dumps(
            legacy, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")).hexdigest()
        self.assertEqual(
            digest,
            "4b7323867544d58413997cfa5cdfc9b7feb6919d663bf707af46000ad1b0c6d5",
        )

    def test_multiscale_internal_validation_history_uses_only_four_allowed_fields(self):
        spec = load_envelope()["capabilities"]["CAUSAL_MULTISCALE_ADAPTIVE"]
        self.assertEqual(spec["pilot_enabled"], True)
        self.assertEqual(spec["runtime_supported"], True)
        self.assertEqual(spec["requires_reset"], True)
        self.assertEqual(spec["requires_per_series_p0"], True)
        self.assertEqual(spec["role"], "online_detector")
        self.assertIn("cyclical_slow_troughs", spec["known_failure_conditions"])
        for row in spec["validation_history"]:
            self.assertEqual(set(row), {"evidence_id", "status", "validated_role", "note"})


if __name__ == "__main__":
    unittest.main()
