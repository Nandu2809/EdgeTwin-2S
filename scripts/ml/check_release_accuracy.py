"""Replay independent recordings and enforce the requested SKAB benchmark gates."""

import hashlib
import json
import sys
from pathlib import Path

import joblib
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.ml.train_and_evaluate_skab import (
    REQUIRED_FEATURES,
    load_skab_file,
    resolve_skab_dir,
)


def replay(model, ids, isolate=False):
    totals = np.zeros(4, dtype=int)
    for recording in ids:
        frame = load_skab_file(resolve_skab_dir(), recording, isolate_overlap=isolate)
        actual = frame["anomaly"].to_numpy(dtype=int)
        predicted = model.predict(frame[REQUIRED_FEATURES])
        totals += np.bincount(2 * actual + predicted, minlength=4)
    tn, fp, fn, tp = map(int, totals)
    return dict(
        tn=tn,
        fp=fp,
        fn=fn,
        tp=tp,
        rows=int(totals.sum()),
        accuracy=(tp + tn) / totals.sum(),
        fpr=fp / (tn + fp),
    )


def main():
    path = ROOT / "models/random_forest.joblib"
    manifest = json.loads((ROOT / "reports/training_manifest.json").read_text())
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    train = manifest["split_definitions"]["train"]
    overlap = manifest["partition_leakage_audit"]
    if (
        digest != manifest["model_sha256"]
        or train["sample_count"] != 8392
        or train["files"] != [f"other/{i}.csv" for i in range(1, 9)]
        or any(
            overlap[k]
            for k in (
                "train_val_overlap_rows",
                "train_test_overlap_rows",
                "val_test_overlap_isolated_rows",
            )
        )
    ):
        raise ValueError("Artifact lineage check failed")
    for name, info in manifest["dataset_files"].items():
        source = resolve_skab_dir().parent / name
        if hashlib.sha256(source.read_bytes()).hexdigest() != info["sha256"]:
            raise ValueError(f"Source checksum mismatch: {name}")
    model = joblib.load(path)["model"]
    validation = replay(model, [9, 10], isolate=True)
    test = replay(model, range(11, 15))
    passed = (
        validation["rows"] == 2450
        and validation["fpr"] <= 0.015
        and test["rows"] == 4066
        and test["accuracy"] >= 0.98
        and test["fpr"] < 0.03
    )
    print(
        json.dumps(
            dict(
                model_sha256=digest,
                validation=validation,
                held_out=test,
                benchmark_gate="PASS" if passed else "HOLD",
            ),
            indent=2,
        )
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
