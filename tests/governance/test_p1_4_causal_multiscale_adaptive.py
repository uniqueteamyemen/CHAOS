from __future__ import annotations

import unittest

import numpy as np

from p1_4_validation.c3.causal_multiscale_adaptive import (
    CausalMultiScaleExcursionDetector,
    CausalMultiScaleFlowDetector,
)
from p1_4_validation.c3.capability_gate import build_detector, load_profile


class CausalMultiScaleAdaptiveTests(unittest.TestCase):
    def _pulse_series(self) -> np.ndarray:
        rng = np.random.default_rng(20261128)
        values = rng.normal(0.0, 0.02, 360)
        values[80:125] += 1.2
        values[170:215] -= 1.2
        values[260:305] += 1.2
        return values

    def test_profile_validates_and_contains_only_approved_reference_arms(self):
        profile = load_profile()
        self.assertEqual(profile["profile_id"], "CHAOS_C3_CAUSAL_MULTISCALE_ADAPTIVE_PROFILE_V1")
        self.assertEqual(set(profile["series"]), {"UNRATE", "ICSA", "PAYEMS", "WCOILBRENTEU"})
        self.assertEqual(profile["series"]["PAYEMS"]["threshold_grid"], [2.5, 2.6, 2.7])
        self.assertEqual(profile["series"]["PAYEMS"]["threshold"], 2.7)
        self.assertEqual(profile["excluded_candidates"], [
            "Causal MultiScale v2.5 Reversal-Aware",
            "Calibrated BOCPD",
            "Slope-Shift v2.3",
        ])


    def test_profile_builds_the_registered_level_and_flow_detectors(self):
        unrate = build_detector("UNRATE")
        payems = build_detector("PAYEMS")
        self.assertIsInstance(unrate, CausalMultiScaleExcursionDetector)
        self.assertIsInstance(payems, CausalMultiScaleFlowDetector)
        self.assertEqual(unrate.windows, (3, 6))
        self.assertEqual(payems.windows, (3, 12))
        self.assertEqual(payems.rearm_quiet_points, 6)

    def test_excursion_detector_rearms_both_directions(self):
        values = self._pulse_series()
        detector = CausalMultiScaleExcursionDetector(
            windows=(3, 6), baseline_points=24, guard_points=2,
            initial_quiet_points=40, confirm_points=2,
        )
        result = detector.detect(values, threshold=3.0)
        positive = [hit for hit in result["hits"] if hit["sign"] == 1]
        negative = [hit for hit in result["hits"] if hit["sign"] == -1]
        self.assertGreaterEqual(len(positive), 2)
        self.assertGreaterEqual(len(negative), 2)
        self.assertEqual(result["status"], "OK")

    def test_flow_detector_uses_six_quiet_points_to_rearm(self):
        values = self._pulse_series()
        detector = CausalMultiScaleFlowDetector(
            windows=(3, 12), baseline_points=24, guard_points=2,
            initial_quiet_points=40, confirm_points=2, rearm_quiet_points=6,
        )
        result = detector.detect(values, threshold=3.0)
        positive = [hit for hit in result["hits"] if hit["sign"] == 1]
        negative = [hit for hit in result["hits"] if hit["sign"] == -1]
        self.assertGreaterEqual(len(positive), 2)
        self.assertGreaterEqual(len(negative), 2)
        self.assertEqual(result["rearm_quiet_points"], 6)

    def test_every_emitted_alarm_replays_at_its_detection_prefix(self):
        values = self._pulse_series()
        detector = CausalMultiScaleExcursionDetector(
            windows=(3, 6), baseline_points=24, guard_points=2,
            initial_quiet_points=40, confirm_points=2,
        )
        complete = detector.detect(values, threshold=3.0)
        self.assertTrue(complete["hits"])
        for hit in complete["hits"]:
            prefix = detector.detect(values[:int(hit["index"]) + 1], threshold=3.0)
            self.assertTrue(any(
                int(candidate["index"]) == int(hit["index"])
                and int(candidate["sign"]) == int(hit["sign"])
                for candidate in prefix["hits"]
            ), f"prefix replay failed at {hit['index']}")

    def test_future_suffix_mutation_cannot_change_prefix_alarms(self):
        values = self._pulse_series()
        cut = 240
        detector = CausalMultiScaleExcursionDetector(
            windows=(3, 6), baseline_points=24, guard_points=2,
            initial_quiet_points=40, confirm_points=2,
        )
        expected = detector.detect(values[:cut], threshold=3.0)["hits"]
        mutated = np.concatenate([values[:cut], np.full(100, 1_000_000.0)])
        actual = [
            hit for hit in detector.detect(mutated, threshold=3.0)["hits"]
            if int(hit["index"]) < cut
        ]
        signature = lambda rows: [(int(row["index"]), int(row["sign"])) for row in rows]
        self.assertEqual(signature(actual), signature(expected))


if __name__ == "__main__":
    unittest.main()
