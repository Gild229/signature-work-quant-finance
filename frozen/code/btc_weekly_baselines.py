# Generate weekly BTC return forecasts from statistical baselines.
from datetime import date
from math import isfinite

import numpy as np
import pandas as pd

from btc_validation_kalman import KERNEL_SHA256, checked_design, load_kernel, training_state


FEATURE_NAMES = ("momentum_7d", "volatility_7d", "volume_surprise_7d")
WEEK = pd.Timedelta(days=7)
ISSUANCE_LEAD = pd.Timedelta(minutes=5)
LAST_ALLOWED_TARGET_END = pd.Timestamp("2024-12-30T00:00:00Z")


def weekly_date(value, name):
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a YYYY-MM-DD string")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value or parsed.weekday() != 0:
        raise ValueError(f"{name} must be an exact UTC Monday date")
    return pd.Timestamp(value, tz="UTC")


def utc_timestamp(value, name):
    parsed = pd.Timestamp(value)
    if pd.isna(parsed) or parsed.tzinfo is None:
        raise ValueError(f"{name} must be a timezone-aware timestamp")
    return parsed.tz_convert("UTC")


def finite_number(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} cannot be a boolean")
    number = float(value)
    if not isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def checked_rows(rows):
    if not rows:
        raise ValueError("Weekly rows cannot be empty")
    result = []
    for source in rows:
        week = weekly_date(source["target_week_start_utc"], "target_week_start_utc")
        issuance = utc_timestamp(source["issued_at_utc"], "issued_at_utc")
        available = utc_timestamp(source["label_available_after_utc"], "label_available_after_utc")
        if issuance != week - ISSUANCE_LEAD:
            raise ValueError("Weekly issuance must be Sunday 23:55 UTC before the target week")
        if available < week + WEEK:
            raise ValueError("A weekly label cannot be available before the target week ends")
        if week + WEEK > LAST_ALLOWED_TARGET_END:
            raise ValueError("Labeled input coverage extends beyond 2024-12-29")
        raw = [finite_number(source[name], name) for name in FEATURE_NAMES]
        target = finite_number(source["realized_return"], "realized_return")
        if target < -1:
            raise ValueError("A simple spot return cannot be below -1")
        if result:
            if week - result[-1]["week"] != WEEK:
                raise ValueError("Input target weeks must be ordered, unique, and consecutive")
            if available < result[-1]["available"]:
                raise ValueError("Label availability must be nondecreasing for forward-only updating")
        result.append({
            "week": week, "issuance": issuance, "available": available,
            "raw_features": raw, "target": target,
        })
    return result


def forecast(rows, first_validation_week, last_validation_week, kernel_path,
             process_to_obs_ratio):
    prepared = checked_rows(rows)
    first = weekly_date(first_validation_week, "first_validation_week")
    last = weekly_date(last_validation_week, "last_validation_week")
    if last < first or last + WEEK > LAST_ALLOWED_TARGET_END:
        raise ValueError("Invalid development validation bounds")
    ratio = finite_number(process_to_obs_ratio, "process_to_obs_ratio")
    if ratio <= 0:
        raise ValueError("process_to_obs_ratio must be positive")
    validation = [row for row in prepared if first <= row["week"] <= last]
    expected_count = int((last - first) / WEEK) + 1
    if len(validation) != expected_count:
        raise ValueError("Input does not contain every requested validation week")
    first_cutoff = first - ISSUANCE_LEAD
    calibration = [row for row in prepared
                   if row["week"] < first and row["available"] < first_cutoff]
    if len(calibration) <= len(FEATURE_NAMES) + 1:
        raise ValueError("Initial calibration needs more mature rows than coefficients")
    raw_training = np.asarray([row["raw_features"] for row in calibration], dtype=np.float64)
    mean = raw_training.mean(axis=0)
    scale = raw_training.std(axis=0, ddof=0)
    if not np.isfinite(mean).all() or not np.isfinite(scale).all() or (scale <= 0).any():
        raise ValueError("Initial mature training features must have finite nonzero variation")
    for row in prepared:
        row["features"] = [round(float(value), 8) for value in
                           (np.asarray(row["raw_features"], dtype=np.float64) - mean) / scale]
    train_design, train_target = checked_design(
        [row["features"] for row in calibration], [row["target"] for row in calibration],
        "mature weekly training",
    )
    fixed_beta, _, _, _ = np.linalg.lstsq(train_design, train_target, rcond=None)
    beta, covariance, observation_variance = training_state(train_design, train_target, fixed_beta)
    predict_state, measurement_update = load_kernel(kernel_path)
    process_variance = observation_variance * ratio
    if not isfinite(process_variance) or process_variance <= 0:
        raise ValueError("Weekly process variance must be positive and finite")
    initial_beta = beta.tolist()
    initial_covariance = covariance.tolist()
    state_origin = calibration[-1]["issuance"]
    initial_state_origin = state_origin
    initial_weeks = {row["week"] for row in calibration}
    pending = [row for row in prepared if row["week"] not in initial_weeks]
    training_mean = float(train_target.mean())
    running_sum = float(train_target.sum())
    running_count = len(calibration)
    cursor = 0
    validation_rows = []

    def public_row(row):
        return {
            "date": row["week"].date().isoformat(),
            "target_week_start_utc": row["week"].date().isoformat(),
            "issued_at_utc": row["issuance"].isoformat(),
            "label_available_after_utc": row["available"].isoformat(),
            "features": list(row["features"]),
            "realized_return": float(row["target"]),
        }

    for row in validation:
        newly_assimilated = []
        cutoff = row["issuance"]
        while cursor < len(pending) and pending[cursor]["available"] < cutoff:
            measurement = pending[cursor]
            if measurement["week"] >= row["week"]:
                raise ValueError("Attempted to assimilate a current or future target week")
            elapsed_weeks = (measurement["issuance"] - state_origin) / WEEK
            if elapsed_weeks < 0 or elapsed_weeks != int(elapsed_weeks):
                raise ValueError("Kalman state origins must advance in whole UTC weeks")
            prior_beta, prior_covariance = predict_state(
                beta, covariance, process_variance * elapsed_weeks,
            )
            design, target = checked_design(
                [measurement["features"]], [measurement["target"]], "mature weekly update",
            )
            beta, covariance = measurement_update(
                prior_beta, prior_covariance, design, target, observation_variance,
                robust_update=False,
            )
            if not np.isfinite(beta).all() or not np.isfinite(covariance).all():
                raise ValueError("Kalman measurement update produced a nonfinite state")
            state_origin = measurement["issuance"]
            running_sum += measurement["target"]
            running_count += 1
            newly_assimilated.append(public_row(measurement)["date"])
            cursor += 1
        elapsed_weeks = (cutoff - state_origin) / WEEK
        if elapsed_weeks < 0 or elapsed_weeks != int(elapsed_weeks):
            raise ValueError("Forecast time must follow the state origin in whole UTC weeks")
        projected_beta, _ = predict_state(beta, covariance, process_variance * elapsed_weeks)
        design = np.asarray([1.0, *row["features"]], dtype=np.float64)
        predictions = {
            "zero": 0.0,
            "training_mean": training_mean,
            "expanding_mean": float(running_sum / running_count),
            "fixed_ols": float(design @ fixed_beta),
            "online_kalman": float(design @ projected_beta),
        }
        if not all(isfinite(number) for number in predictions.values()):
            raise ValueError("Weekly forecast is nonfinite")
        latest_label = pending[cursor - 1]["available"] if cursor else calibration[-1]["available"]
        validation_rows.append({
            **public_row(row), "cutoff": cutoff.isoformat(), "predictions": predictions,
            "kalman_availability_audit": {
                "online_assimilated_rows": cursor,
                "newly_assimilated_target_weeks": newly_assimilated,
                "max_assimilated_label_available_after_utc": latest_label.isoformat(),
                "posterior_feature_origin_utc": state_origin.isoformat(),
                "forecast_elapsed_utc_weeks": float(elapsed_weeks),
                "expanding_mean_rows": running_count,
            },
        })
    boundary = [row for row in pending if row["week"] < first]
    return {
        "training_rows": [public_row(row) for row in calibration],
        "validation_rows": validation_rows,
        "metadata": {
            "scope": "weekly development-only point forecasts; no fills, strategy returns, or reserved data",
            "feature_names": list(FEATURE_NAMES),
            "feature_precision_decimal_places": 8,
            "scaler_mean": mean.tolist(),
            "scaler_scale": scale.tolist(),
            "scaler_variance_ddof": 0,
            "scaler_fit_rule": "Only pre-validation rows with label availability strictly before first cutoff",
            "common_feature_rule": "All methods receive the same frozen TRAIN-scaled eight-place feature vectors",
            "first_validation_week": first_validation_week,
            "last_validation_week": last_validation_week,
            "training_row_count": len(calibration),
            "validation_row_count": len(validation_rows),
            "initial_training_last_target_week": calibration[-1]["week"].date().isoformat(),
            "initial_training_max_label_available_after_utc": calibration[-1]["available"].isoformat(),
            "pending_pre_validation_target_weeks": [row["week"].date().isoformat() for row in boundary],
            "pending_boundary_rule": "Excluded from initial scaler and OLS; assimilated online once strictly mature",
            "kernel_sha256": KERNEL_SHA256,
            "robust_update": False,
            "initial_coefficients": initial_beta,
            "initial_covariance": initial_covariance,
            "initial_state_feature_origin_utc": initial_state_origin.isoformat(),
            "initial_state_rule": "TRAIN OLS posterior anchored to the last mature training feature origin",
            "observation_variance": observation_variance,
            "process_variance_per_utc_week": process_variance,
            "process_to_observation_ratio_per_week": ratio,
            "elapsed_time_rule": "UTC feature-origin weeks; propagate to each matured measurement, update once; forecast projection does not replace posterior",
            "admission_rule": "label_available_after_utc strictly earlier than issued_at_utc",
            "training_mean": training_mean,
            "target_unit": "decimal weekly simple return",
            "latest_allowed_raw_target_day_utc": "2024-12-29",
            "availability_limitation": "Supplied historical bar-availability timestamps are proxies unless independently supported by receipt evidence",
            "input_validation_limitation": "This module checks weekly chronology; upstream preparation must establish feature bar provenance and availability",
        },
    }
