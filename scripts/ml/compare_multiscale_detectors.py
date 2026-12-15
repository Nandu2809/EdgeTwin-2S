"""Offline candidate comparison. No writes to the deployed artifact."""

import numpy as np
import pandas as pd
from sklearn.neighbors import NearestNeighbors
from sklearn.preprocessing import RobustScaler
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.ml.train_and_evaluate_skab import (
    load_skab_file,
    resolve_skab_dir,
    REQUIRED_FEATURES,
)


def recording(fid):
    df = load_skab_file(resolve_skab_dir(), fid, isolate_overlap=True)
    x = df[REQUIRED_FEATURES].reset_index(drop=True)
    running = (x.iloc[:, 7] > 60) & (x.iloc[:, 3] >= 0)
    ref = x.loc[running & (running.cumsum() <= 50)]
    mu = ref.expanding().mean().reindex(x.index).ffill().fillna(x)
    sd = (
        ref.expanding()
        .std(ddof=0)
        .reindex(x.index)
        .ffill()
        .fillna(0)
        .clip(lower=0.0001)
    )
    dev = x - mu
    blocks = []
    for span in (5, 20, 60):
        sm = dev.ewm(span=span, adjust=False).mean()
        spread = x.rolling(span, min_periods=1).std(ddof=0)
        blocks.extend([sm, sm.abs(), (sm / sd).clip(-50, 50), spread, spread / sd])
    return (np.concatenate(blocks, axis=1), df.anomaly.to_numpy(dtype=int))


def dataset(ids):
    pairs = [recording(i) for i in ids]
    return tuple((np.concatenate(a) for a in zip(*pairs)))


def measures(y, p):
    tp = int(np.sum((y == 1) & p))
    fp = int(np.sum((y == 0) & p))
    fn = int(sum(y) - tp)
    tn = int(len(y) - sum(y) - fp)
    return dict(
        tp=tp,
        fp=fp,
        fn=fn,
        tn=tn,
        accuracy=(tp + tn) / len(y),
        fpr=fp / (fp + tn),
        recall=tp / (tp + fn),
    )


def main():
    x, y = dataset(range(1, 9))
    v, z = dataset([9, 10])
    best = None
    for name, model in [
        (
            "extra_trees",
            ExtraTreesClassifier(
                n_estimators=200,
                min_samples_leaf=5,
                max_features=0.6,
                n_jobs=1,
                random_state=42,
            ),
        ),
        (
            "histogram_boosting",
            HistGradientBoostingClassifier(
                max_iter=120, max_leaf_nodes=15, l2_regularization=2, random_state=42
            ),
        ),
    ]:
        model.fit(x, y)
        probs = model.predict_proba(v)[:, 1]
        options = []
        for th in np.unique(probs):
            m = measures(z, probs >= th)
            if m["fpr"] <= 0.015:
                options.append((m["accuracy"], -m["fp"], float(th), m))
        if options:
            acc, neg_fp, th, m = max(options, key=lambda item: item[:3])
            print(name, th, m, flush=True)
            if best is None or acc > best[0]:
                best = (acc, th, name, model, m)
    scaler = RobustScaler(quantile_range=(10, 90)).fit(x[y == 0])
    nn = NearestNeighbors(n_neighbors=20).fit(scaler.transform(x[y == 0]).clip(-20, 20))

    def distances(rows):
        return nn.kneighbors(scaler.transform(rows).clip(-20, 20))[0].mean(axis=1)

    scores = distances(v)
    for th in np.unique(scores):
        m = measures(z, scores >= th)
        if m["fpr"] <= 0.015 and m["accuracy"] > best[0]:
            best = (m["accuracy"], th, "nearest_nominal", nn, m)
    acc, th, name, model, m = best
    print("Validation winner", name, m)
    xt, yt = dataset(range(11, 15))
    scores = distances(xt) if model is nn else model.predict_proba(xt)[:, 1]
    print("Frozen held-out replay", measures(yt, scores >= th))


if __name__ == "__main__":
    main()
