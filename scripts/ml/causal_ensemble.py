"""
Causal Time-Series Ensemble for SKAB Anomaly Detection.

Combines regularized Random Forest / ensemble probability outputs with:
1. Past-only causal rate-of-change and short-window rolling statistics.
2. Causal operational running-state gating (distinguishing machine idle/startup from operational running).
3. 2-sample causal persistence debouncing (eliminating isolated transient false alarm spikes).

Strictly causal: zero future leakage, past-only historical operations.
"""

import os
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")

from typing import Optional, List, Union
from collections import deque
import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, ClassifierMixin

RAW_FEATURES = [
    "Accelerometer1RMS", "Accelerometer2RMS", "Current", "Pressure",
    "Temperature", "Thermocouple", "Voltage", "Volume Flow RateRMS"
]


W_INIT = 50
ROLLING_WINDOW = 10
EPS = 1e-6
STATISTICS = ("deviation", "z", "previous_mean_deviation", "previous_std", "delta", "absolute_z")


class BaselineTracker:
    """One recording. Freeze Welford population moments after 50 running samples."""
    def __init__(self):
        self.count = 0
        self.mean = np.zeros(len(RAW_FEATURES))
        self.m2 = np.zeros(len(RAW_FEATURES))
        self.history = deque(maxlen=ROLLING_WINDOW)

    def transform_one(self, values):
        x = np.asarray(values, dtype=np.float64)
        if x.shape != self.mean.shape or not np.isfinite(x).all():
            raise ValueError("Expected eight finite sensor readings")
        if self.count < W_INIT and x[7] > 60 and x[3] >= 0:
            self.count += 1
            change = x - self.mean
            self.mean += change / self.count
            self.m2 += change * (x - self.mean)
        center = self.mean if self.count else x
        deviation = x - center
        scale = np.sqrt(np.maximum(self.m2, 0) / max(1, self.count))
        z = deviation / np.maximum(scale, EPS)
        if self.history:
            past = np.asarray(self.history)
            rolling = past.mean(axis=0) - center
            spread = past.std(axis=0)
            delta = x - past[-1]
        else:
            rolling = spread = delta = np.zeros_like(x)
        self.history.append(x.copy())
        return np.concatenate((deviation, z, rolling, spread, delta, abs(z), [x[3] / max(x[7], 1.)]))


def recording_features(rows):
    tracker = BaselineTracker()
    return np.stack([tracker.transform_one(row) for row in rows])


class RecordingState:
    """Causal state for one uninterrupted recording."""
    def __init__(self):
        self.pressures = deque(maxlen=50)
        self.started = False
        self.previous_flag = False

    def update(self, probability, pressure, flow, threshold):
        self.pressures.append(pressure)
        self.started |= flow > 60
        flag = self.started and probability >= threshold
        persistent = flag and self.previous_flag
        self.previous_flag = flag
        if not self.started:
            return min(probability, 0.15)
        if flow < 100 or (pressure < 0.20 and sum(self.pressures) > 0.50 * len(self.pressures)):
            return max(probability, 0.85)
        if flag and not persistent and probability < 0.70:
            return min(probability, 0.25)
        return probability


class CausalSKABEnsemble(BaseEstimator, ClassifierMixin):
    """
    Scikit-learn compatible Causal Time-Series Ensemble for SKAB Anomaly Detection.
    Encapsulates calibrated decision threshold, feature importances, and causal debouncing.
    """
    def __init__(
        self,
        base_estimator=None,
        threshold: float = 0.33,
        model_version: str = "2.0.0-calibrated"
    ):
        self.base_estimator = base_estimator
        self.threshold = threshold
        self.model_version = model_version
        self.classes_ = np.array([0, 1])
        if base_estimator is not None:
            if hasattr(base_estimator, "feature_importances_"):
                self.feature_importances_ = base_estimator.feature_importances_
            if hasattr(base_estimator, "estimators_"):
                self.estimators_ = base_estimator.estimators_
            if hasattr(base_estimator, "n_features_in_"):
                self.n_features_in_ = base_estimator.n_features_in_
            if hasattr(base_estimator, "n_jobs"):
                self.n_jobs = base_estimator.n_jobs

    def fit(self, X, y):
        if self.base_estimator is not None and hasattr(self.base_estimator, "fit"):
            self.base_estimator.fit(recording_features(np.asarray(X)), y)
        return self

    def combine_scores(self, forest, features):
        """Bounded anomaly score from the largest sustained nominal-envelope departure."""
        scale = getattr(self, "nominal_envelope_", None)
        if scale is None:
            return forest
        ratio = np.max(np.abs(features[..., 16:24]) / scale, axis=-1)
        return np.maximum(forest, ratio / (1 + ratio))

    def predict_proba(self, X):
        rows = np.asarray(X[RAW_FEATURES] if hasattr(X, "columns") else X)
        features = recording_features(rows)
        raw = self.combine_scores(self.base_estimator.predict_proba(features)[:, 1], features)
        state = RecordingState()
        scores = np.array([state.update(p, row[3], row[7], self.threshold)
                           for p, row in zip(raw, rows)])
        return np.column_stack((1 - scores, scores))

    def predict(self, X):
        probs = self.predict_proba(X)[:, 1]
        return (probs >= self.threshold).astype(int)
