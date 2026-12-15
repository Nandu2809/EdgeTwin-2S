"""Build the two benchmark figures from the frozen evaluation reports."""
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

REPORTS = Path(__file__).resolve().parent / "reports"


def generate():
    scores = json.loads((REPORTS / "random_forest_metrics.json").read_text())
    metrics = scores["per_file_breakdown"]
    fig, ax = plt.subplots(figsize=(8, 4))
    x = np.arange(len(metrics))
    for offset, key, label in [(-1, "accuracy", "Accuracy"), (0, "recall", "Recall"),
                               (1, "false_positive_rate", "False positive rate")]:
        ax.bar(x + .24 * offset, [100 * v[key] for v in metrics.values()], .24, label=label)
    ax.set(xticks=x, xticklabels=[v["file_name"] for v in metrics.values()], ylabel="Percent",
           ylim=(0, 105), title="Held-out performance by recording")
    ax.legend(loc="upper center", ncol=3, bbox_to_anchor=(.5, -.12))
    fig.tight_layout()
    fig.savefig(REPORTS / "report_fig1_per_file.png", dpi=180)
    plt.close(fig)

    # Archived clean raw-level release, commit 246369e (same split).
    old = [54.5991, 90.7310, 62.9062]
    new = scores["overall_metrics"]
    fig, ax = plt.subplots(figsize=(8, 4))
    x = np.arange(3)
    ax.bar(x - .18, old, .36, label="Raw-level release")
    ax.bar(x + .18, [100 * new[k] for k in ["accuracy", "recall", "false_positive_rate"]],
           .36, label="Baseline-relative release")
    ax.set(xticks=x, xticklabels=["Accuracy", "Recall", "False positive rate"], ylabel="Percent",
           ylim=(0, 105), title="Same 4,066 rows, independently calibrated thresholds")
    ax.legend()
    fig.tight_layout()
    fig.savefig(REPORTS / "report_fig2_comparison.png", dpi=180)
    plt.close(fig)


if __name__ == "__main__":
    generate()
