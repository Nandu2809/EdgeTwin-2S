"""
Machine Learning Inference Engine for Factory Edge Anomaly Detection & Prognostics.

Preserves the existing trained Random Forest model, calibrated threshold, and strict contracts:
1. Strict 8-feature SKAB contract:
   - Accelerometer1RMS, Accelerometer2RMS, Current, Pressure,
     Temperature, Thermocouple, Voltage, Volume Flow RateRMS
2. Critical Integrity Rule:
   - If all 8 features are present, executes optimized Cython inference.
   - If incomplete (e.g. 5-sensor compressor telemetry), gracefully returns
     'ML INFERENCE NOT AVAILABLE – REQUIRED FEATURES MISSING' without fabricating values.
3. Per-Alert Sensor Attribution:
   - Direction (HIGH/LOW), sigma-deviation from baseline, and percentage attribution share.
4. Drift Detection & Regime-Shift Flagging:
   - Streaming window monitoring with a Weighted Page-Hinkley Change-Point Detector.
   - Surfaces REGIME_SHIFT_DETECTED and a recalibration advisory when sustained distribution
     drift occurs without acute fault spikes.
5. Pre-Warming & Tail-Latency Elimination:
   - Primed on module load to curb cold-start latency spikes.
"""

import os
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")

import sys
from pathlib import Path
from datetime import datetime, timezone
import json
import time
import warnings
import math
import joblib
import numpy as np
from collections import deque
from typing import Dict, Any, List, Optional, Tuple, Union

# Canonical Model Path & Project Root
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
MODEL_PATH = ROOT_DIR / "models" / "random_forest.joblib"
THRESHOLD_PATH = ROOT_DIR / "reports" / "threshold_validation.json"

if not MODEL_PATH.exists():
    raise FileNotFoundError(f"Canonical model bundle not found: {MODEL_PATH}")

bundle = joblib.load(MODEL_PATH)

if isinstance(bundle, dict) and "model" in bundle:
    model = bundle["model"]
    REQUIRED_FEATURES = list(bundle.get("features", []))
    threshold = float(bundle.get("threshold", 0.33))
    feature_importances = bundle.get("feature_importances", {})
    model_version = bundle.get("model_version", "2.0.0-calibrated")
else:
    model = bundle
    REQUIRED_FEATURES = [
        "Accelerometer1RMS", "Accelerometer2RMS", "Current", "Pressure",
        "Temperature", "Thermocouple", "Voltage", "Volume Flow RateRMS"
    ]
    threshold = 0.33
    feature_importances = {}
    model_version = "1.0.0"

classes = list(model.classes_)
ANOMALY_INDEX = classes.index(1) if 1 in classes else 1

# Optimize thread dispatch for deterministic sub-10ms edge inference
for _m in (model, getattr(model, "base_estimator", None)):
    if _m is not None and hasattr(_m, "n_jobs"):
        try:
            _m.n_jobs = 1
        except Exception:
            pass

# Cache Cython tree pointers and normalized leaf probabilities to eliminate per-call allocations
_trees = [e.tree_ for e in model.estimators_] if hasattr(model, "estimators_") else None
_n_trees = len(_trees) if _trees else 1
_tree_leaf_probs = (
    [
        t.value[:, 0, :].tolist()
        for t in _trees
    ]
    if _trees is not None
    else None
)

# Standard field alias map for snake_case sensor input normalization
FIELD_ALIAS_MAP = {
    "accelerometer1_rms": "Accelerometer1RMS",
    "accelerometer2_rms": "Accelerometer2RMS",
    "current": "Current",
    "pressure": "Pressure",
    "temperature": "Temperature",
    "thermocouple": "Thermocouple",
    "voltage": "Voltage",
    "volume_flow_rate_rms": "Volume Flow RateRMS"
}

# Nominal baseline reference statistics derived from training partition
BASELINE_STATS = {
    "Accelerometer1RMS": {"mean": 0.165, "std": 0.082},
    "Accelerometer2RMS": {"mean": 0.210, "std": 0.115},
    "Current": {"mean": 2.120, "std": 1.250},
    "Pressure": {"mean": 0.075, "std": 0.065},
    "Temperature": {"mean": 85.00, "std": 14.50},
    "Thermocouple": {"mean": 25.50, "std": 2.800},
    "Voltage": {"mean": 230.5, "std": 12.00},
    "Volume Flow RateRMS": {"mean": 98.50, "std": 38.00}
}

# Precomputed arrays/tuples for lock-free zero-allocation hot-path computation
_BASE_MEANS_ARR = np.array([BASELINE_STATS[f]["mean"] for f in REQUIRED_FEATURES], dtype=np.float64)
_BASE_STDS_ARR = np.array([BASELINE_STATS[f]["std"] for f in REQUIRED_FEATURES], dtype=np.float64)
_FEAT_IMPS = tuple(float(feature_importances.get(f, 0.125)) for f in REQUIRED_FEATURES)

# Physical plausibility limits (lower_bound, upper_bound or None)
PHYSICAL_BOUNDS: Dict[str, Tuple[Optional[float], Optional[float]]] = {
    "Temperature": (-40.0, 300.0),
    "Thermocouple": (-40.0, 300.0),
    "Pressure": (0.0, 50.0),
    "Current": (0.0, None),
    "Voltage": (0.0, None),
    "Accelerometer1RMS": (0.0, None),
    "Accelerometer2RMS": (0.0, None),
    "Volume Flow RateRMS": (0.0, None),
}

# Accepted normalized unit strings per channel
ACCEPTED_UNITS: Dict[str, set] = {
    "Temperature": {"c", "°c", "degc", "deg_c", "celsius"},
    "Thermocouple": {"c", "°c", "degc", "deg_c", "celsius"},
    "Pressure": {"bar", "bars"},
    "Current": {"a", "amp", "amps", "ampere", "amperes"},
    "Voltage": {"v", "volt", "volts"},
    "Accelerometer1RMS": {"g", "m/s2", "m/s^2", "m/s²", "rms"},
    "Accelerometer2RMS": {"g", "m/s2", "m/s^2", "m/s²", "rms"},
    "Volume Flow RateRMS": {"l/min", "lpm", "kg/h", "m3/h", "m^3/h", "rms"},
}

MAX_TIMESTAMP_AGE_SECONDS = 60.0
MAX_FUTURE_SKEW_SECONDS = 10.0
MIN_VALID_YEAR = 2020


class StreamingDriftDetector:
    """
    Weighted Page-Hinkley Change-Point Detector.
    Accumulates departures of weighted standardized sensor shifts from their running mean.
    """

    def __init__(self, window_size: int = 100, change_threshold: float = 0.25):
        self.window_size = window_size
        self.change_threshold = change_threshold
        self.history: deque = deque(maxlen=window_size)
        self.count = window_size  # nominal prior with zero standardized shift
        self.mean = 0.0
        self.cumulative_diff = 0.0
        self.min_cumulative = 0.0

    def update(self, feature_values: List[float]) -> Tuple[bool, float, str]:
        """
        Update detector with latest feature observation.
        Returns: (drift_detected, page_hinkley_score, advisory_message)
        """
        self.history.append(feature_values)
        # Snapshot safely without coarse global lock (concurrent deque iteration guard)
        snapshot = list(self.history)
        if len(snapshot) < 20:
            return False, 0.0, "Window accumulating"

        # Calculate standardized departures over the causal rolling window
        recent_arr = np.asarray(snapshot, dtype=np.float64)
        recent_means = np.mean(recent_arr, axis=0)

        # Standardized z-score drift against precomputed training baseline stats
        z_shifts = np.abs(recent_means - _BASE_MEANS_ARR) / _BASE_STDS_ARR
        max_shift = float(np.max(z_shifts))
        mean_shift = float(np.mean(z_shifts))

        shift = 0.30 * mean_shift + 0.08 * max_shift
        self.count += 1
        self.cumulative_diff += shift - self.mean - 0.05
        self.min_cumulative = min(self.min_cumulative, self.cumulative_diff)
        page_hinkley_score = self.cumulative_diff - self.min_cumulative
        self.mean += (shift - self.mean) / self.count
        drift_detected = page_hinkley_score >= self.change_threshold

        if drift_detected:
            advisory = (
                f"Sustained operating-regime drift detected (Page-Hinkley={page_hinkley_score:.3f} >= {self.change_threshold:.2f}, "
                f"Max Dev={max_shift:.2f} sigma). Recommend baseline recalibration / centering rather than "
                "treating as an acute mechanical trip fault."
            )
        else:
            advisory = "Distribution aligned with nominal baseline."

        return drift_detected, page_hinkley_score, advisory


from threading import RLock
from scripts.ml.causal_ensemble import RecordingState


class StreamingAssetMonitor:
    def __init__(self):
        self.states = {}
        self.lock = RLock()

    def reset_asset_state(self, asset_id):
        with self.lock:
            self.states.pop(asset_id, None)

    def update(self, asset_id, values, probability, detector):
        with self.lock:
            if asset_id not in self.states:
                self.states[asset_id] = RecordingState(), StreamingDriftDetector()
            state, local_detector = self.states[asset_id]
            score = state.update(probability, values[3], values[7], threshold)
            return score, (detector or local_detector).update(values)


_monitor = StreamingAssetMonitor()
_anonymous_detector = StreamingDriftDetector()
reset_asset_state = _monitor.reset_asset_state




def compute_sensor_attribution(normalized_input: Dict[str, float]) -> List[Dict[str, Any]]:
    """
    Compute fast per-alert sensor attribution.
    Calculates direction, sigma deviation, and relative contribution share.
    """
    raw_shares = []
    attributions = []

    for f in REQUIRED_FEATURES:
        val = float(normalized_input[f])
        base_mean = BASELINE_STATS[f]["mean"]
        base_std = BASELINE_STATS[f]["std"]
        sigma_dev = (val - base_mean) / base_std
        imp = feature_importances.get(f, 0.125)

        # Contribution weight = feature_importance * bounded sigma divergence
        share_weight = imp * min(6.0, abs(sigma_dev))
        raw_shares.append(share_weight)

        attributions.append({
            "sensor": f,
            "feature": f,
            "value": round(val, 4),
            "deviation_sigma": round(sigma_dev, 2),
            "direction": "HIGH" if sigma_dev > 0 else "LOW",
            "importance": round(imp, 4),
            "_share_weight": share_weight
        })

    tot_weight = sum(raw_shares) or 1.0
    for attr in attributions:
        share_pct = round((attr["_share_weight"] / tot_weight) * 100.0, 1)
        attr["attribution_share_pct"] = share_pct
        direction_word = "ELEVATED" if attr["direction"] == "HIGH" else "DEPRESSED"
        attr["summary"] = (
            f"{attr['sensor']} is {direction_word} ({attr['deviation_sigma']:+.2f} sigma), "
            f"driving {share_pct}% of alert signature."
        )
        del attr["_share_weight"]

    attributions.sort(key=lambda x: x["attribution_share_pct"], reverse=True)
    return attributions


def _parse_timestamp_utc(raw_ts: Any) -> Tuple[Optional[datetime], Optional[str]]:
    """Parse numeric epoch or ISO-8601 timestamp into timezone-aware UTC datetime."""
    if isinstance(raw_ts, datetime):
        dt = raw_ts if raw_ts.tzinfo is not None else raw_ts.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc), None

    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        val = float(raw_ts)
        if not np.isfinite(val):
            return None, f"Timestamp contains non-finite numeric value: {raw_ts!r}"
        # Handle millisecond epochs cleanly
        if abs(val) > 1e12:
            val /= 1000.0
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc), None
        except (OverflowError, OSError, ValueError) as err:
            return None, f"Invalid numeric epoch timestamp '{raw_ts}': {err}"

    if isinstance(raw_ts, str):
        txt = raw_ts.strip()
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(txt)
        except ValueError as err:
            return None, f"Invalid ISO-8601 timestamp '{raw_ts}': {err}"
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt, None

    return None, f"Unsupported timestamp type: {type(raw_ts).__name__}"


def _validate_telemetry_pre_inference(
    sensor_reading: Dict[str, Any],
    vals: List[float],
    reference_timestamp: Optional[Union[datetime, int, float, str]] = None,
) -> List[str]:
    """
    Validate physical plausibility bounds, engineering units, and timestamp freshness
    before running ML inference.
    """
    errors: List[str] = []

    # 1. Physical plausibility bounds check
    for feat, val in zip(REQUIRED_FEATURES, vals):
        low, high = PHYSICAL_BOUNDS.get(feat, (None, None))
        if low is not None and val < low:
            if high is not None:
                errors.append(f"{feat}={val} outside physical bounds [{low}, {high}].")
            else:
                errors.append(f"{feat}={val} outside physical bounds (>= {low}).")
        elif high is not None and val > high:
            errors.append(f"{feat}={val} outside physical bounds [{low}, {high}].")

    # 2. Engineering unit validation (when unit metadata is provided)
    unit_entries: List[Tuple[str, Any]] = []
    for meta_key in ("units", "unit"):
        if meta_key in sensor_reading and sensor_reading[meta_key] is not None:
            meta_val = sensor_reading[meta_key]
            if isinstance(meta_val, dict):
                for uk, uv in meta_val.items():
                    std_uk = FIELD_ALIAS_MAP.get(uk, uk)
                    unit_entries.append((std_uk, uv))
            elif isinstance(meta_val, str):
                # Scalar unit tag (e.g., unit="Kelvin") checked against thermal/all accepted units
                norm_u = meta_val.strip().lower()
                if norm_u in {"kelvin", "k", "fahrenheit", "f", "°f", "degf"}:
                    errors.append(f"Unsupported/unconverted temperature unit '{meta_val}' (expected °C / Celsius).")
                else:
                    all_valid_units = set().union(*ACCEPTED_UNITS.values())
                    if norm_u not in all_valid_units:
                        errors.append(f"Unsupported unit tag '{meta_val}'.")
            else:
                errors.append(f"Invalid metadata type for '{meta_key}': {type(meta_val).__name__}.")

    for k, v in sensor_reading.items():
        if isinstance(k, str) and k.lower().endswith("_unit") and v is not None:
            raw_feat = k[:-5]
            std_feat = FIELD_ALIAS_MAP.get(raw_feat, raw_feat)
            if std_feat not in ACCEPTED_UNITS:
                for req_f in REQUIRED_FEATURES:
                    if req_f.lower() == raw_feat.lower():
                        std_feat = req_f
                        break
            unit_entries.append((std_feat, v))

    for feat_key, raw_unit in unit_entries:
        if not isinstance(raw_unit, str) or not raw_unit.strip():
            errors.append(f"Invalid unit specification for '{feat_key}': {raw_unit!r}.")
            continue
        norm_unit = raw_unit.strip().lower()
        allowed = ACCEPTED_UNITS.get(feat_key)
        if allowed is not None and norm_unit not in allowed:
            errors.append(
                f"Unit mismatch for '{feat_key}': got '{raw_unit}', expected one of {sorted(allowed)}."
            )

    # 3. Timestamp freshness validation (when timestamp metadata is provided)
    raw_ts = sensor_reading.get("timestamp", sensor_reading.get("sample_timestamp"))
    if raw_ts is not None:
        sample_dt, ts_err = _parse_timestamp_utc(raw_ts)
        if ts_err is not None or sample_dt is None:
            errors.append(ts_err or "Invalid timestamp.")
        else:
            if sample_dt.year < MIN_VALID_YEAR:
                errors.append(
                    f"Stale pre-{MIN_VALID_YEAR} timestamp '{sample_dt.isoformat()}' rejected."
                )
            else:
                ref_raw = reference_timestamp if reference_timestamp is not None else sensor_reading.get("reference_timestamp")
                if ref_raw is not None:
                    ref_dt, ref_err = _parse_timestamp_utc(ref_raw)
                    if ref_err is not None or ref_dt is None:
                        ref_dt = datetime.now(timezone.utc)
                else:
                    ref_dt = datetime.now(timezone.utc)

                age_sec = (ref_dt - sample_dt).total_seconds()
                if age_sec > MAX_TIMESTAMP_AGE_SECONDS:
                    errors.append(
                        f"Stale telemetry timestamp ({age_sec:.1f}s old > {MAX_TIMESTAMP_AGE_SECONDS:.0f}s limit)."
                    )
                elif age_sec < -MAX_FUTURE_SKEW_SECONDS:
                    errors.append(
                        f"Future-skewed telemetry timestamp ({-age_sec:.1f}s ahead > {MAX_FUTURE_SKEW_SECONDS:.0f}s limit)."
                    )

    return errors


def predict_reading(
    sensor_reading: Dict[str, Any],
    check_drift: bool = False,
    drift_detector: Optional[StreamingDriftDetector] = None,
    reference_timestamp: Optional[Union[datetime, int, float, str]] = None,
    asset_id: Optional[str] = None,
    monitor: StreamingAssetMonitor = _monitor,
) -> Dict[str, Any]:
    """
    Perform Random Forest inference ONLY when all 8 required features are present.
    If features are missing, gracefully report UNAVAILABLE without failing.
    Enforces physical plausibility bounds, engineering units, and timestamp freshness
    before inference; returns SENSOR_FAULT with degraded=True on violations.
    Optimized for sub-10ms edge latency and concurrent workers using single-threaded NumPy/Cython inference.
    """
    if not isinstance(sensor_reading, dict):
        raise ValueError("sensor_reading must be a dictionary")

    # Map snake_case variants to standard PascalCase names if needed
    normalized_input = {}
    for k, v in sensor_reading.items():
        standard_key = FIELD_ALIAS_MAP.get(k, k)
        normalized_input[standard_key] = v

    missing = [f for f in REQUIRED_FEATURES if f not in normalized_input or normalized_input[f] is None]

    if missing:
        return {
            "status": "UNAVAILABLE",
            "ml_available": False,
            "message": "ML INFERENCE NOT AVAILABLE – REQUIRED FEATURES MISSING",
            "missing_features": missing,
            "provided_features": list(normalized_input.keys()),
            "anomaly_probability": None,
            "threshold": round(threshold, 4),
            "model_version": model_version
        }

    # Strict numeric validation in exact 8-feature order
    vals = []
    for f in REQUIRED_FEATURES:
        raw_val = normalized_input[f]
        try:
            val = float(raw_val)
        except (TypeError, ValueError) as err:
            raise ValueError(f"Feature '{f}' value '{raw_val}' must be numeric: {err}") from err
        if not np.isfinite(val):
            raise ValueError(f"Feature '{f}' contains non-finite value ({val}).")
        vals.append(val)

    # Pre-inference physical plausibility, unit, and timestamp freshness validation
    validation_errors = _validate_telemetry_pre_inference(
        sensor_reading, vals, reference_timestamp=reference_timestamp
    )
    if validation_errors:
        return {
            "status": "SENSOR_FAULT",
            "ml_available": False,
            "degraded": True,
            "message": f"Telemetry failed pre-inference validation: {'; '.join(validation_errors)}",
            "validation_errors": validation_errors,
            "anomaly_probability": None,
            "threshold": round(threshold, 4),
            "model_version": model_version,
            "regime_shift_detected": False,
        }

    # Direct float32 NumPy array shape (1, 8) avoiding float64->float32 copy and DataFrame overhead
    row_arr32 = np.array([vals], dtype=np.float32)

    # Sub-10ms optimized Cython tree evaluation (bit-for-bit identical to model.predict_proba)
    if _trees is not None and _tree_leaf_probs is not None:
        tot0 = 0.0
        tot1 = 0.0
        for t, leaf_table in zip(_trees, _tree_leaf_probs):
            nid = int(t.apply(row_arr32)[0])
            row_p = leaf_table[nid]
            tot0 += row_p[0]
            tot1 += row_p[1]
        probabilities = (tot0 / _n_trees, tot1 / _n_trees)
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            probabilities = model.predict_proba(row_arr32)[0]

    anomaly_probability = float(probabilities[ANOMALY_INDEX])
    key = asset_id if asset_id is not None else sensor_reading.get("asset_id")
    if key is None:
        # Existing anonymous callers request an independent point observation.
        drift = (drift_detector or _anonymous_detector).update(vals)
    else:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("asset_id must be a non-empty string")
        anomaly_probability, drift = monitor.update(key, vals, anomaly_probability, drift_detector)
    is_anomaly = anomaly_probability >= threshold

    # Compute detailed per-alert sensor attribution
    attributions = compute_sensor_attribution(normalized_input)
    top_feature = attributions[0]["sensor"] if attributions else "N/A"
    top_contributors = [
        {"feature": a["sensor"], "importance": a["importance"], "value": a["value"]}
        for a in attributions[:3]
    ]

    # Drift and regime-shift monitoring
    drift_detected, page_hinkley_score, drift_advisory = drift

    # Regime-drift / operating-regime diagnostic note
    regime_shift_active = drift_detected and (anomaly_probability < 0.85)

    if anomaly_probability >= 0.75:
        regime_note = (
            f"Elevated anomaly probability (P={anomaly_probability:.4f} >= 0.75): "
            "Strong anomalous signature detected; mechanical or electrical fault active."
        )
    elif is_anomaly:
        regime_note = (
            f"Elevated anomaly probability (P={anomaly_probability:.4f} >= {threshold:.4f}): "
            "Incipient fault signature or transient operating-regime shift detected."
        )
    elif anomaly_probability > 0.20:
        regime_note = (
            f"Nominal regime with elevated baseline variance (P={anomaly_probability:.4f} < {threshold:.4f}): "
            "Potential startup surge or hydraulic transition within acceptable limits."
        )
    else:
        regime_note = (
            f"Steady-state nominal regime (P={anomaly_probability:.4f}): "
            "All 8 features aligned with baseline operating envelope."
        )

    # When check_drift is requested or regime shift mode is flagged without acute fault:
    if check_drift and regime_shift_active:
        status_str = "REGIME_SHIFT_DETECTED"
    else:
        status_str = "ANOMALY" if is_anomaly else "NORMAL"

    primary_attr = attributions[0]
    sec_attr = attributions[1] if len(attributions) > 1 else None
    attr_summary = (
        f"Primary driver: {primary_attr['sensor']} ({primary_attr['direction']}, {primary_attr['deviation_sigma']:+.2f} sigma, {primary_attr['attribution_share_pct']}% share)"
    )
    if sec_attr:
        attr_summary += f"; Secondary: {sec_attr['sensor']} ({sec_attr['direction']}, {sec_attr['deviation_sigma']:+.2f} sigma, {sec_attr['attribution_share_pct']}% share)"

    return {
        "status": status_str,
        "ml_available": True,
        "degraded": False,
        "validation_errors": [],
        "message": "Inference completed successfully using 8-feature Random Forest",
        "anomaly_probability": anomaly_probability,
        "threshold": round(threshold, 4),
        "model_version": model_version,
        "top_contributor": top_feature,
        "top_contributors": top_contributors,
        "contributing_features": top_contributors,
        "sensor_attribution": attributions[:4],
        "attribution_summary": attr_summary,
        "regime_note": regime_note,
        "regime_shift_detected": regime_shift_active,
        "page_hinkley_score": page_hinkley_score,
        "recalibration_advisory": drift_advisory if regime_shift_active else None
    }


def warmup(iterations: int = 25) -> None:
    """Pre-warm inference trees and allocate memory buffers to eliminate cold-start tail latency."""
    dummy_input = {
        "Accelerometer1RMS": 0.15,
        "Accelerometer2RMS": 0.20,
        "Current": 2.0,
        "Pressure": 0.07,
        "Temperature": 85.0,
        "Thermocouple": 25.5,
        "Voltage": 230.0,
        "Volume Flow RateRMS": 100.0
    }
    warm_monitor = StreamingAssetMonitor()
    for _ in range(iterations):
        predict_reading(dummy_input, asset_id="warmup", monitor=warm_monitor)


# Warm up at load time
warmup(iterations=25)


if __name__ == "__main__":
    eight_feature_sample = {
        "Accelerometer1RMS": 0.15,
        "Accelerometer2RMS": 0.20,
        "Current": 2.0,
        "Pressure": 0.18,  # elevated
        "Temperature": 105.0,
        "Thermocouple": 26.0,
        "Voltage": 230.0,
        "Volume Flow RateRMS": 105.0,
    }
    res = predict_reading(eight_feature_sample)
    print(json.dumps(res, indent=2))
