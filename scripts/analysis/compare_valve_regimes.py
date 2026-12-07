"""Print a valve-regime comparison from the saved benchmark confusion counts."""
import json
from pathlib import Path

REPORT = Path(__file__).resolve().parents[2] / "reports/cross_regime_evaluation.json"
METHODS = {
    "Fixed": "raw_unadapted_metrics",
    "Mean shift": "naive_mean_shift_metrics",
    "Adaptive": "fault_preserving_adapted_metrics",
}


def comparison(report):
    rows = ["| Regime | Method | False positives / normal | Detected / anomalous | F1 |",
            "|---|---|---:|---:|---:|"]
    for regime in ("valve1", "valve2"):
        for method, field in METHODS.items():
            data = report["regime_evaluations"][regime][field]
            tp, fp, tn, fn = (data[key] for key in ("tp", "fp", "tn", "fn"))
            normal, anomalous = tn + fp, tp + fn
            if (normal, anomalous, normal + anomalous) != (
                data["n_normal"], data["n_anomalies"], data["n_samples"]
            ):
                raise ValueError(f"Inconsistent confusion counts for {regime} / {method}")
            f1 = 2 * tp / (2 * tp + fp + fn)
            rows.append(f"| {regime} | {method} | {fp}/{normal} ({fp/normal:.1%}) "
                        f"| {tp}/{anomalous} ({tp/anomalous:.1%}) | {f1:.1%} |")
    return "\n".join(rows)


if __name__ == "__main__":
    print(comparison(json.loads(REPORT.read_text(encoding="utf-8"))))
