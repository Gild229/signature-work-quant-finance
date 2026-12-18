# Predict and update Kalman coefficient states and solve covariance systems.
"""Verbatim numerical functions from the user model; see local_sources.json."""
from __future__ import annotations
import numpy as np

def kalman_predict_state(
    beta: np.ndarray,
    covariance: np.ndarray,
    process_var: float,
    state_transition: np.ndarray | None = None,
    control_matrix: np.ndarray | None = None,
    control_vector: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    if state_transition is None:
        beta_prior = beta.copy()
        covariance_prior = covariance + np.eye(covariance.shape[0]) * process_var
    else:
        beta_prior = state_transition @ beta
        covariance_prior = (
            state_transition @ covariance @ state_transition.T
            + np.eye(covariance.shape[0]) * process_var
        )

    if control_matrix is not None and control_vector is not None:
        beta_prior = beta_prior + control_matrix @ control_vector

    return beta_prior, covariance_prior

def stable_matrix_solve(matrix: np.ndarray, rhs: np.ndarray, *, ridge: float = 1e-8) -> np.ndarray:
    """Solve a positive semi-definite system without defaulting to SVD."""
    matrix = np.asarray(matrix, dtype=np.float64)
    rhs = np.asarray(rhs, dtype=np.float64)
    dim = matrix.shape[0]
    identity = np.eye(dim, dtype=np.float64)
    scale = max(float(np.nanmean(np.diag(matrix))), 1.0)
    for multiplier in (1.0, 10.0, 100.0, 1000.0):
        try:
            return np.linalg.solve(matrix + identity * ridge * scale * multiplier, rhs)
        except np.linalg.LinAlgError:
            continue
    return np.linalg.pinv(matrix) @ rhs

def kalman_measurement_update(
    beta_prior: np.ndarray,
    covariance_prior: np.ndarray,
    x: np.ndarray,
    y: np.ndarray,
    obs_var: float,
    sample_weight: np.ndarray | None = None,
    robust_update: bool = True,
    robust_z_threshold: float = 2.75,
    min_robust_weight: float = 0.20,
) -> tuple[np.ndarray, np.ndarray]:
    valid = np.isfinite(y) & np.isfinite(x).all(axis=1)
    if sample_weight is not None:
        valid &= np.isfinite(sample_weight) & (sample_weight > 0)
    if not valid.any():
        return beta_prior, covariance_prior

    x_valid = x[valid]
    y_valid = y[valid]
    if sample_weight is None:
        weights = np.ones(len(y_valid), dtype=np.float64)
    else:
        weights = np.clip(sample_weight[valid].astype(np.float64), 0.05, 20.0)
    if robust_update:
        threshold = float(robust_z_threshold)
        min_weight = float(min_robust_weight)
        if np.isfinite(threshold) and threshold > 0.0 and np.isfinite(min_weight):
            min_weight = float(np.clip(min_weight, 0.01, 1.0))
            prior_pred = x_valid @ beta_prior
            effective_obs_var = obs_var / np.clip(weights, 0.05, 20.0)
            pred_var = np.einsum("ij,jk,ik->i", x_valid, covariance_prior, x_valid) + effective_obs_var
            innovation_z = (y_valid - prior_pred) / np.sqrt(np.maximum(pred_var, 1e-12))
            robust_weights = np.minimum(1.0, threshold / np.maximum(np.abs(innovation_z), threshold))
            robust_weights = np.clip(robust_weights, min_weight, 1.0)
            weights = weights * robust_weights
    identity = np.eye(covariance_prior.shape[0], dtype=np.float64)
    prior_precision = stable_matrix_solve(covariance_prior, identity)
    weighted_x = x_valid * weights[:, None]
    precision = prior_precision + (x_valid.T @ weighted_x) / obs_var
    rhs = prior_precision @ beta_prior + (x_valid.T @ (weights * y_valid)) / obs_var
    beta_new = np.linalg.solve(precision, rhs)
    covariance_new = stable_matrix_solve(precision, identity)
    covariance_new = (covariance_new + covariance_new.T) / 2.0
    return beta_new, covariance_new
