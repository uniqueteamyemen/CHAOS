from __future__ import annotations

import math
from typing import Any

import numpy as np

from p1_4_validation.c3.causal_multiscale_adaptive import (
    CausalMultiScaleExcursionDetector,
)


class CausalMultiScaleReversalDetector(CausalMultiScaleExcursionDetector):
    """C3 v2.5 UNRATE-only detector with a causal local downward-turn score."""

    def _score_rows(self, values: Any) -> dict[str, Any]:
        x = np.asarray(values, dtype=float)
        scored = super()._score_rows(x)
        if scored.get("status") != "OK":
            scored["reversal_component"] = {
                "enabled": True,
                "formula": "0.75 * max(0, (mean(x[t-14:t-8]) - mean(x[t-5:t+1])) / causal_MAD40_diffs)",
                "zero_scale_policy": "score_turn_down=0; never divide by zero",
            }
            return scored

        for row in scored["scores"]:
            t = int(row["index"])
            previous = x[t - 14:t - 8]
            current = x[t - 5:t + 1]
            scale = float(row["scale"])
            if previous.size != 6 or current.size != 6:
                raise ValueError(f"C3_V2_5_REVERSAL_WINDOW_INVALID:{t}")
            if not math.isfinite(scale) or scale <= 1e-12:
                turn_down = 0.0
            else:
                previous_mean = float(np.mean(previous))
                current_mean = float(np.mean(current))
                turn_down = 0.75 * max(0.0, (previous_mean - current_mean) / scale)
            row["score_turn_down"] = float(turn_down)
            row["score_down"] = max(float(row["score_down"]), float(turn_down))
            row.setdefault("window_scores", {})["turn_down"] = {
                "previous_mean": float(np.mean(previous)),
                "current_mean": float(np.mean(current)),
                "score": float(turn_down),
            }

        scored["max_confirmed_score"] = self._max_confirmed_score(
            scored["scores"], self.confirm_points
        )
        scored["reversal_component"] = {
            "enabled": True,
            "weight": 0.75,
            "previous_window": "x[t-14:t-8]",
            "current_window": "x[t-5:t+1]",
            "guard_gap_observations": 3,
            "scale": "same causal MAD_40 of first differences used by v2.4",
            "zero_scale_policy": "score_turn_down=0; never divide by zero",
            "added_to_direction": "score_down=max(excursion_down,score_turn_down)",
        }
        scored["score_definition"] = (
            str(scored.get("score_definition", ""))
            + "; UNRATE v2.5 adds a 0.75-weighted causal six-versus-six local downward-turn component"
        )
        return scored
