"""Evidence appendix for the EdgeTwin engineering report."""
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from reportlab.platypus import Image, PageBreak, Paragraph, Spacer, Table


def add_appendix(story, root, metrics, manifest, heading, body):
    from generate_report_charts import generate
    from scripts.ml.causal_ensemble import RAW_FEATURES, BaselineTracker
    import joblib

    reports = root / "reports"
    generate()

    def page(title, paragraphs):
        story.extend([PageBreak(), Paragraph(title, heading), Spacer(1, 9)])
        for paragraph in paragraphs:
            story.extend([Paragraph(paragraph, body), Spacer(1, 8)])

    def figure(source, width=490, height=265):
        img = Image(source)
        factor = min(width / img.imageWidth, height / img.imageHeight)
        img.drawWidth, img.drawHeight = img.imageWidth * factor, img.imageHeight * factor
        story.append(img)

    page("Polytropic compression and stage work", [
        "For the engineering reference calculation, treat the gas as ideal and each compression stage as polytropic. Use absolute pressures and Kelvin temperatures. These assumptions describe the thermodynamic comparison, independently of the SKAB classifier.",
        "Starting with p v<super>n</super> = constant and p v = R T gives v2/v1 = (p1/p2)<super>1/n</super>. Substitution yields T2/T1 = (p2/p1)<super>(n-1)/n</super>.",
        "Integrating v dp from inlet to outlet gives specific work w = n R T1 [(p2/p1)<super>(n-1)/n</super> - 1] / (n - 1). Multiplying by mass flow gives gas power in watts when R is expressed in J/(kg K).",
        "Worked example: with T1 = 300 K, pressure ratio 3 and n = 1.30, the idealized outlet is about 386.6 K. At R = 287 J/(kg K), the specific work is about 108 kJ/kg. Motor power additionally depends on mechanical and electrical losses."
    ])
    page("Two-stage compression and intercooling", [
        "Let r = p_out/p_in, x = p_mid/p_in and a = (n - 1)/n. With ideal intercooling to the same inlet temperature, work is proportional to x<super>a</super> + (r/x)<super>a</super> - 2.",
        "Setting the derivative with respect to x to zero gives x<super>2a</super> = r<super>a</super>. The two stages therefore have equal pressure ratio and p_mid = sqrt(p_in p_out). With absolute pressures of 1 and 9 bar, the ideal intermediate pressure is 3 bar.",
        "For cooler effectiveness e, T_cool,out = T_hot,in - e (T_hot,in - T_coolant,in). Heat removed per second is mass flow times specific heat times the gas temperature drop. A warmer second-stage inlet raises its required work.",
        "Measured flow and discharge pressure also reflect valve position, leakage, pressure losses and transients. A pressure-to-flow feature is an empirical hydraulic indicator, not an estimate of compressor efficiency."
    ])
    page("Causal feature and alarm calculations", [
        "For qualifying sample k, let d = x - mean_previous. Update mean_k = mean_previous + d/k and M2_k = M2_previous + d (x - mean_k). The population standard deviation is sqrt(M2_k/k). Both moments freeze at k = 50.",
        "The first qualifying observation has zero deviation. Before the first qualifying observation the current reading supplies the provisional center. A denominator floor of 0.000001 prevents division by zero for constant channels.",
        "For each of eight channels the forest receives signed deviation, standardized deviation, previous ten-sample mean minus baseline, previous-window standard deviation, first difference and absolute standardized deviation. The hydraulic ratio adds one feature, giving 49 in total.",
        "For each channel the envelope reference is the training nominal 99th percentile of the absolute rolling-mean deviation. Let r be the largest channel departure divided by its reference. The envelope score r/(1+r) is bounded. The larger of that score and the forest vote enters the causal gate.",
        "Threshold and envelope selection use isolated validation F1 under FPR at most 1.5%. The operating score is an alarm ranking; its numerical value is not a calibrated fault likelihood."
    ])
    page("Benchmark comparison", [
        "Both releases used files 1 through 8 for fitting. Thresholds were selected on the isolated validation partition. The chart shows the trade-off between false alarms and missed faults on identical test rows.",
        f"The current release missed {metrics['overall_metrics']['fn']} labelled fault samples. Aggregate accuracy remains below the requested 94%."
    ])
    figure(str(reports / "report_fig2_comparison.png"))
    page("Per-recording performance", [
        "A row-level average can conceal missed events. Each file below is a separate experiment with its own feature history and baseline. All 4,066 rows, including startup, contribute to the reported held-out scores.",
        "File 11 is particularly important: the normal class dominates the file, so accuracy alone can conceal zero detection of its fault interval."
    ])
    figure(str(reports / "report_fig1_per_file.png"))
    model = joblib.load(root / "models/random_forest.joblib")["model"]
    for fid in range(1, 15):
        name = f"other/{fid}.csv"
        raw = pd.read_csv(root / "data/raw/skab" / name, sep=";")
        role = "Training" if fid <= 8 else "Validation" if fid <= 10 else "Held-out test"
        df = raw.iloc[:-21] if fid == 10 else raw
        rows = df[RAW_FEATURES].to_numpy()
        tracker = BaselineTracker()
        centers, counts = [], []
        for row in rows:
            tracker.transform_one(row)
            centers.append(tracker.mean[4] if tracker.count else np.nan)
            counts.append(tracker.count)
        complete = np.flatnonzero(np.asarray(counts) == 50)
        freeze = int(complete[0]) + 1 if len(complete) else None
        labels = df["anomaly"].to_numpy()
        details = [f"{role} recording. Source rows: {len(raw):,}. Rows used: {len(df):,}. "
                   f"Labelled anomaly rows: {int(labels.sum()):,}.",
                   f"The 50th valid running observation arrives at sample {freeze}." if freeze else
                   "Fewer than 50 valid running observations occurred. The baseline remained provisional."]
        if fid > 10:
            m = metrics["per_file_breakdown"][f"other_{fid}"]
            details.append(f"TP {m['tp']}, TN {m['tn']}, FP {m['fp']}, FN {m['fn']}. "
                           f"Recall {m['recall']:.2%}; false-positive rate {m['false_positive_rate']:.2%}.")
        if fid == 10:
            details.append("The last 21 source rows duplicate the test boundary and are excluded.")
        page(f"{role} recording / {name}", details)
        fig, axes = plt.subplots(3, 1, figsize=(8, 6), sharex=True, layout="constrained")
        x = np.arange(1, len(rows) + 1)
        axes[0].plot(x, rows[:, 4], lw=.7, label="Temperature")
        axes[0].plot(x, centers, lw=1.4, label="Causal baseline")
        axes[0].set_ylabel("Temperature (C)")
        axes[0].legend(fontsize=8)
        axes[1].plot(x, rows[:, 7], lw=.7, color="#278574")
        axes[1].set_ylabel("Flow (model units)")
        axes[2].plot(x, model.predict_proba(df[RAW_FEATURES])[:, 1], lw=.7)
        axes[2].axhline(model.threshold, ls="--", color="black", lw=.8)
        axes[2].fill_between(x, 0, 1, where=labels.astype(bool), color="#c88056", alpha=.2)
        axes[2].set(xlabel="Recording sample", ylabel="Alarm score", ylim=(-.03, 1.03))
        buf = BytesIO()
        fig.savefig(buf, format="png", dpi=155)
        plt.close(fig)
        buf.seek(0)
        figure(buf, height=365)
        story.append(Paragraph("Shading marks recorded fault labels. The dashed line is the frozen validation threshold. Training-file traces are in-sample diagnostics.", body))
        story.append(Paragraph("Source SHA-256: " + manifest["dataset_files"][name]["sha256"], body))

    screenshots = sorted(reports.glob("hmi_0[1-6]_*.png"))
    for path in screenshots:
        page("SCADA-HMI capture", [escape(path.stem.replace("_", " "))])
        figure(str(path), height=480)
    if not screenshots:
        event = pd.read_csv(reports / "hmi_event_log.csv").iloc[0]
        page("Recorded SCADA-HMI event", [
            "The retained MATLAB HMI log records one nominal event. The table transcribes that observation. The screenshot files were unavailable for this build.",
            "The compressor dashboard provides five channels. The eight-channel SKAB model cannot score this record, and the HMI log explicitly records ML unavailability."
        ])
        story.append(Table([["Field", "Logged value"]] + [[k, str(event[k])[:60]] for k in event.index]))
