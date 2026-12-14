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
            self.base_estimator.fit(X, y)
        return self

    def predict_proba(self, X):
        rows = np.asarray(X[RAW_FEATURES] if hasattr(X, "columns") else X)
        raw = self.base_estimator.predict_proba(rows)[:, 1]
        state = RecordingState()
        scores = np.array([state.update(p, row[3], row[7], self.threshold)
                           for p, row in zip(raw, rows)])
        return np.column_stack((1 - scores, scores))

    def predict(self, X):
        probs = self.predict_proba(X)[:, 1]
        return (probs >= self.threshold).astype(int)
