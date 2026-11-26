"""Reusable static prediction baselines for the BTC research experiment.

The caller supplies already prepared predictors and decides which observations
belong to training and evaluation. These functions neither select dates nor fit
normalization parameters. Prediction accepts no outcome labels. Evaluation
compares forecasts on identical observations and does not simulate trading.

Implementation assistance: AI-assisted code. The module does not establish
student authorship of the supplied factors or a finalized research protocol.
"""

from collections.abc import Mapping

import numpy as np


MODEL_NAMES = ("zero_return", "training_mean", "static_ols")


def _feature_names(feature_names):
    """Validate the declared ordering without silently renaming predictors."""
    if isinstance(feature_names, (str, bytes)):
        raise ValueError("feature_names must be an ordered sequence of names")
    names = list(feature_names)
    if (not names or any(not isinstance(name, str) or not name.strip() for name in names)
            or len(set(names)) != len(names) or "intercept" in names):
        raise ValueError("Feature names must be unique nonempty strings; intercept is reserved")
    return names


def _predictor_matrix(x, names):
    matrix = np.asarray(x, dtype=float)
    if matrix.ndim != 2 or matrix.shape[1] != len(names) or matrix.shape[0] == 0:
        raise ValueError("X must be a nonempty two-dimensional matrix matching feature_names")
    if not np.isfinite(matrix).all():
        raise ValueError("Predictors contain missing or infinite values")
    return matrix


def _target_vector(y):
    target = np.asarray(y, dtype=float)
    if target.ndim != 1 or target.size == 0 or not np.isfinite(target).all():
        raise ValueError("y must be a nonempty finite one-dimensional vector")
    return target


def _evaluation_inputs(y, predictions):
    """Reject different samples, implicit broadcasting or missing baselines."""
    target = _target_vector(y)
    if not isinstance(predictions, Mapping) or list(predictions) != list(MODEL_NAMES):
        raise ValueError(f"Predictions must contain these models in order: {MODEL_NAMES}")
    forecasts = {}
    for name in MODEL_NAMES:
        values = np.asarray(predictions[name], dtype=float)
        if values.shape != target.shape or not np.isfinite(values).all():
            raise ValueError(f"Forecasts for {name} must match the finite target vector")
        forecasts[name] = values
    return target, forecasts


def fit_static_baselines(x_train, y_train, feature_names):
    """Estimate a fixed training-mean forecast and an OLS model with intercept.

    Parameters are estimated once from the supplied training observations. X
    must already have any required training-only transformation applied. There
    is no penalty, hyperparameter search, observation weighting or validation
    access. Rank-deficient designs are rejected, not silently repaired by
    dropping factors or interpreting a minimum-norm solution as unique.

    The returned dictionary contains only JSON-serializable values. Coefficients
    are expressed in the units of the supplied X; for standardized X they are
    changes in predicted decimal return per training standard deviation.
    """
    names = _feature_names(feature_names)
    x = _predictor_matrix(x_train, names)
    y = _target_vector(y_train)
    if len(y) != len(x):
        raise ValueError("Training X and y must contain the same number of observations")
    if len(y) <= len(names) + 1:
        raise ValueError("Require more training observations than intercept-plus-feature coefficients")
    design = np.column_stack([np.ones(len(x)), x])
    coefficients, _, rank, singular_values = np.linalg.lstsq(design, y, rcond=None)
    if rank != design.shape[1]:
        raise ValueError("Training design is rank deficient; review the declared factor set")
    if (not np.isfinite(coefficients).all() or not np.isfinite(singular_values).all()
            or singular_values[-1] <= 0):
        raise ValueError("OLS returned nonfinite or invalid numerical results")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        mean = float(np.mean(y))
        condition_number = float(singular_values[0] / singular_values[-1])
    if not np.isfinite([mean, condition_number]).all():
        raise ValueError("Training summary exceeds numerical range")
    return {
        "model_family": "static_prediction_baselines_v1",
        "feature_names": names,
        "training_mean": mean,
        "coefficient_order": ["intercept"] + names,
        "coefficients": coefficients.tolist(),
        "rank": int(rank),
        "singular_values": singular_values.tolist(),
        "condition_number": condition_number,
        "fit_rows": len(y),
    }


def predict_static_baselines(x, fitted, feature_names):
    """Generate all three fixed forecasts without accepting evaluation labels.

    Feature order must match the fitted coefficient order. The returned mapping
    always orders zero_return, training_mean and static_ols. No parameter or
    feature transformation is updated by this function.
    """
    names = _feature_names(feature_names)
    matrix = _predictor_matrix(x, names)
    if fitted.get("coefficient_order") != ["intercept"] + names:
        raise ValueError("Prediction feature order differs from fitted coefficients")
    if "feature_names" in fitted and fitted["feature_names"] != names:
        raise ValueError("Prediction feature names differ from fitted feature metadata")
    coefficients = np.asarray(fitted["coefficients"], dtype=float)
    mean = float(fitted["training_mean"])
    if (coefficients.shape != (len(names) + 1,) or not np.isfinite(coefficients).all()
            or not np.isfinite(mean)):
        raise ValueError("Fitted coefficients or training mean are invalid")
    design = np.column_stack([np.ones(len(matrix)), matrix])
    with np.errstate(over="ignore", invalid="ignore"):
        ols = design @ coefficients
    if not np.isfinite(ols).all():
        raise ValueError("OLS predictions exceed numerical range")
    return {
        "zero_return": np.zeros(len(matrix)),
        "training_mean": np.full(len(matrix), mean),
        "static_ols": ols,
    }


def paired_losses(y, predictions):
    """Return observation-level errors and paired loss differences.

    Error is observed minus predicted decimal return. Squared-error differences
    subtract the comparator's loss from OLS loss on the same observation:
    a negative difference favors OLS. These arrays support later paired analysis;
    they do not provide confidence intervals, p-values, profits or trade counts.
    """
    target, forecasts = _evaluation_inputs(y, predictions)
    losses = {}
    with np.errstate(over="ignore", invalid="ignore"):
        for name in MODEL_NAMES:
            error = target - forecasts[name]
            losses[f"error_{name}"] = error
            losses[f"squared_error_{name}"] = error ** 2
            losses[f"absolute_error_{name}"] = np.abs(error)
        ols_loss = losses["squared_error_static_ols"]
        losses["loss_difference_ols_minus_training_mean"] = ols_loss - losses["squared_error_training_mean"]
        losses["loss_difference_ols_minus_zero_return"] = ols_loss - losses["squared_error_zero_return"]
    if not all(np.isfinite(values).all() for values in losses.values()):
        raise ValueError("Prediction losses exceed numerical range")
    return losses


def prediction_metrics(y, predictions):
    """Summarize prediction errors on the same evaluation observations.

    MSE uses squared decimal-return units; MAE and RMSE are supplied both as
    decimal returns and basis points (100 bps = 1 percentage point). MSE skill is
    1 - MSE(model)/MSE(training_mean). The training-mean forecast must have been
    fixed by training; it is not the evaluation-sample mean. Skill is None when
    the reference MSE is zero. No statistical-significance claim is computed.
    """
    target, _ = _evaluation_inputs(y, predictions)
    losses = paired_losses(target, predictions)
    rows = []
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        for name in MODEL_NAMES:
            mse = float(np.mean(losses[f"squared_error_{name}"]))
            mae = float(np.mean(losses[f"absolute_error_{name}"]))
            rmse = float(np.sqrt(mse))
            mae_bps, rmse_bps = mae * 10000, rmse * 10000
            if not np.isfinite([mse, mae, rmse, mae_bps, rmse_bps]).all():
                raise ValueError("Prediction metrics exceed numerical range")
            rows.append({"model": name, "n": len(target), "mse": mse,
                         "mae": mae, "rmse": rmse,
                         "mae_bps": mae_bps, "rmse_bps": rmse_bps})
        reference_mse = rows[1]["mse"]
        for row in rows:
            skill = 1 - row["mse"] / reference_mse if reference_mse > 0 else None
            if skill is not None and not np.isfinite(skill):
                raise ValueError("Relative MSE skill exceeds numerical range")
            row["mse_skill_vs_training_mean"] = skill
    return rows
