# Fit and update a Kalman regression for return forecasting.
from hashlib import sha256
from pathlib import Path

import numpy as np
import pandas as pd


KERNEL_SHA256 = "0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf"
PROCESS_TO_OBSERVATION_RATIO = 0.0125
ROBUST_Z_THRESHOLD = 2.75
MIN_ROBUST_WEIGHT = 0.20
ONE_DAY = pd.Timedelta(days=1)


def load_kernel(explicit_path):
    sibling = Path(__file__).resolve().parent.parent / "src/user_kalman_kernel.py"
    project = Path.home() / "Documents/ChatGPT/SW/src/user_kalman_kernel.py"
    path = Path(explicit_path) if explicit_path is not None else sibling
    if explicit_path is None and not path.is_file():
        path = project
    source = path.read_bytes()
    if sha256(source).hexdigest() != KERNEL_SHA256:
        raise ValueError("Kalman source differs from the pinned numerical kernel")
    exported = {"__name__": "btc_pinned_kalman_kernel", "__file__": str(path)}
    exec(compile(source, str(path), "exec"), exported)
    return exported["kalman_predict_state"], exported["kalman_measurement_update"]


def checked_design(predictors, target, split):
    x = np.asarray(predictors, dtype=np.float64)
    y = np.asarray(target, dtype=np.float64)
    if x.ndim != 2 or not x.size or y.shape != (len(x),):
        raise ValueError(f"Invalid predictor/target shape in {split}")
    if not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError(f"Nonfinite predictor or target in {split}")
    return np.column_stack((np.ones(len(x)), x)), y


def checked_times(values, count, name):
    stamps = pd.DatetimeIndex(values)
    if (
        len(stamps) != count or stamps.tz is None or stamps.hasnans
        or stamps.has_duplicates or not stamps.is_monotonic_increasing
    ):
        raise ValueError(f"{name} must be strictly increasing timezone-aware timestamps")
    utc = stamps.tz_convert("UTC")
    if not (utc == utc.normalize()).all():
        raise ValueError(f"{name} must lie on UTC day boundaries")
    return utc


def training_state(design, y, expected_beta):
    n, p = design.shape
    if n <= p:
        raise ValueError("Training requires more observations than coefficients")
    beta, _, rank, _ = np.linalg.lstsq(design, y, rcond=None)
    if rank != p:
        raise ValueError("Training design is rank deficient")
    if expected_beta is not None:
        expected = np.asarray(expected_beta, dtype=np.float64)
        if expected.shape != beta.shape or not np.allclose(beta, expected, rtol=1e-11, atol=1e-13):
            raise ValueError("Kalman initialization does not match the fixed TRAIN OLS coefficients")
        beta = expected.copy()

    residuals = y - design @ beta
    observation_variance = float(residuals @ residuals / (n - p))
    if not np.isfinite(observation_variance) or observation_variance <= 0:
        raise ValueError("Training must establish positive finite observation variance")

    _, singular, axes = np.linalg.svd(design, full_matrices=False)
    covariance = (axes.T * (observation_variance / singular**2)) @ axes
    covariance = (covariance + covariance.T) / 2
    if not np.isfinite(covariance).all():
        raise ValueError("Training coefficient covariance is nonfinite")
    return beta, covariance, observation_variance


def forecast(train_x, train_y, train_label_end, validation_x, validation_y,
             validation_origins, validation_label_end, settings):
    train_design, train_target = checked_design(train_x, train_y, "training")
    design, target = checked_design(validation_x, validation_y, "validation")
    if design.shape[1] != train_design.shape[1]:
        raise ValueError("Training and validation must have the same predictors")
    train_ends = checked_times(train_label_end, len(train_target), "Training label ends")
    origins = checked_times(validation_origins, len(target), "Validation origins")
    ends = checked_times(validation_label_end, len(target), "Validation label ends")
    if train_ends[-1] >= origins[0]:
        raise ValueError("All training labels must end strictly before the first validation origin")
    if not (ends == origins + ONE_DAY).all():
        raise ValueError("The target must end one UTC day after its prediction origin")

    ratio = float(settings.get("process_to_obs_ratio", PROCESS_TO_OBSERVATION_RATIO))
    robust_z = float(settings.get("robust_z_threshold", ROBUST_Z_THRESHOLD))
    minimum_weight = float(settings.get("min_robust_weight", MIN_ROBUST_WEIGHT))
    if not np.isfinite([ratio, robust_z, minimum_weight]).all() or ratio <= 0 or robust_z <= 0:
        raise ValueError("Process-to-observation ratio and robust threshold must be positive and finite")
    if not 0.01 <= minimum_weight <= 1.0:
        raise ValueError("Minimum robust weight must be within the pinned kernel's range")

    predict_state, measurement_update = load_kernel(settings.get("kernel_path"))
    beta, covariance, observation_variance = training_state(
        train_design, train_target, settings.get("initial_coefficients"),
    )
    initial_beta = beta.tolist()
    initial_covariance = covariance.tolist()
    process_variance = observation_variance * ratio
    if not np.isfinite(process_variance) or process_variance <= 0:
        raise ValueError("Process variance must be positive and finite")

    posterior_origin = origins[0]
    forecasts = np.empty(len(origins))
    cursor = 0
    update_counts = []
    max_assimilated_label_end_utc = []
    for row, origin in enumerate(origins):
        while cursor < row and ends[cursor] < origin:
            measurement_origin = origins[cursor]
            elapsed_days = (measurement_origin - posterior_origin).days
            prior_beta, prior_covariance = predict_state(beta, covariance, process_variance * elapsed_days)
            beta, covariance = measurement_update(
                prior_beta, prior_covariance, design[cursor:cursor + 1], target[cursor:cursor + 1],
                observation_variance, robust_update=True, robust_z_threshold=robust_z,
                min_robust_weight=minimum_weight,
            )
            if not np.isfinite(beta).all() or not np.isfinite(covariance).all():
                raise ValueError("Kalman measurement update produced a nonfinite state")
            posterior_origin = measurement_origin
            cursor += 1

        elapsed_days = (origin - posterior_origin).days
        projected_beta, _ = predict_state(beta, covariance, process_variance * elapsed_days)
        forecasts[row] = design[row] @ projected_beta
        update_counts.append(cursor)
        max_assimilated_label_end_utc.append(ends[cursor - 1].isoformat() if cursor else None)

    if not np.isfinite(forecasts).all():
        raise ValueError("Kalman forecasts contain nonfinite values")
    metadata = {
        "method": "train_ols_initialized_online_robust_kalman",
        "kernel_sha256": KERNEL_SHA256,
        "target_unit": "decimal_return",
        "initial_coefficients": initial_beta,
        "initial_covariance": initial_covariance,
        "initial_covariance_rule": "TRAIN residual variance times inverse TRAIN design Gram matrix",
        "initial_state_origin_utc": origins[0].isoformat(),
        "observation_variance": observation_variance,
        "observation_variance_rule": "TRAIN OLS residual sum of squares divided by n minus p",
        "process_variance_per_utc_day": process_variance,
        "process_to_observation_ratio": ratio,
        "robust_z_threshold": robust_z,
        "min_robust_weight": minimum_weight,
        "admission_rule": "validation label end strictly earlier than prediction origin",
        "elapsed_time_rule": (
            "state indexed by feature origin; assimilate completed earlier labels in origin order; "
            "forecast propagation does not replace the posterior"
        ),
        "time_basis": "UTC bar boundaries; empirical receipt timestamps are unavailable",
        "validation_update_counts": update_counts,
        "max_assimilated_label_end_utc": max_assimilated_label_end_utc,
    }
    return forecasts, metadata
