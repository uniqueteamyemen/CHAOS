from __future__ import annotations

import json
import os
from pathlib import Path

OUT = Path("artifacts/p1_4/c3/v2_5_validation_troughs")
REPORT = OUT / "C3_V2_5_VALIDATION_EVALUATION.json"


def main() -> int:
    lines = [
        "# C3 v2.5 — Validation, Stress and Troughs",
        "",
        "- Frozen source-intake run: 45757611871",
        "- Frozen source artifact ID: 15088960800",
        "- Replicates: 2,000 Development + 2,000 independent Holdout per series",
        "- Block bootstrap: 2,000 circular-block traces per series",
        "- Injection benchmark: 18 preregistered cases per series",
        "- No external source acquisition; no threshold retuning after Development",
        "",
    ]
    if not REPORT.is_file():
        lines.append("Evaluation JSON unavailable; inspect the failed execution step.")
    else:
        report = json.loads(REPORT.read_text(encoding="utf-8"))
        lines.extend([
            f"- Evaluation commit: {report.get('evaluation_commit')}",
            f"- Evaluation run: {report.get('run_id')}",
            f"- Status: {report.get('status')}",
            "",
            "## Calibration and Holdout gates",
        ])
        for series_id, item in report.get("series", {}).items():
            lines.append(f"### {series_id}")
            for name, arm in item.get("calibration", {}).items():
                dev = arm.get("development", {})
                hold = arm.get("holdout", {})
                lines.append(
                    f"- {name}: status={arm.get('risk_validation_status')}; "
                    f"threshold={arm.get('frozen_threshold')}; "
                    f"Dev U95={dev.get('wilson_upper_95_one_sided')}; "
                    f"Holdout U95={hold.get('wilson_upper_95_one_sided')}"
                )
            lines.append("")
            lines.append("**Block bootstrap stress**")
            for name, row in item.get("block_bootstrap_stress", {}).get("arms", {}).items():
                lines.append(
                    f"- {name}: p0={row.get('block_bootstrap_p0')}; "
                    f"Wilson U95={row.get('block_bootstrap_wilson_u95')}; "
                    f"status={row.get('status')}"
                )
            lines.append("")
            lines.append("**Injection benchmark**")
            for name, row in item.get("injection_benchmark", {}).get("arms", {}).items():
                lines.append(
                    f"- {name}: detection_rate={row.get('detection_rate')}; "
                    f"median_delay={row.get('median_detection_delay')}; "
                    f"wrong_sign_rate={row.get('wrong_sign_rate')}; status={row.get('status')}"
                )
            lines.append("")
        for label, key in (
            ("35 pairs / 8 episodes — direct v2.4 comparison", "historical_diagnostic_summary_35_pairs_8_episodes"),
            ("37 pairs / 10 episodes — complete cohort", "historical_diagnostic_summary_37_pairs_10_episodes"),
        ):
            lines.extend([f"## {label}", ""])
            summary_data = report.get(key, {})
            for name, row in summary_data.items():
                if row.get("status") != "EVALUATED":
                    lines.append(f"- {name}: {row.get('status')}")
                    continue
                post = row.get("post_break_recall", {})
                early = row.get("early_warning_matches", {})
                peak = row.get("peak_trough_breakdown", {}).get("peak", {})
                trough = row.get("peak_trough_breakdown", {}).get("trough", {})
                lines.append(
                    f"- {name}: post-break={post.get('matched_pairs')}/{post.get('total_pairs')}; "
                    f"early-warning={early.get('matched_pairs')}; "
                    f"peaks={peak.get('post_break_matches')}/{peak.get('event_series_pairs')}; "
                    f"troughs={trough.get('post_break_matches')}/{trough.get('event_series_pairs')}; "
                    f"unmatched/year={row.get('unmatched_alarms_per_year')}"
                )
                lines.append("")
        lines.extend([
            "## Integrity and reproducibility",
            "",
            "Source integrity: " + json.dumps(report.get("source_integrity", {}), sort_keys=True),
            "Replay command: " + str(report.get("replay_command")),
        ])
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "C3_V2_5_VALIDATION_SUMMARY.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
