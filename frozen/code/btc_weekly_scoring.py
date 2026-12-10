# Compute paired weekly forecast errors and block-bootstrap confidence intervals.
from collections import Counter
from datetime import date, timedelta
from math import isfinite

import numpy as np


def paired_interval(dates, differences, block, draws, seed):
    n = len(differences)
    if n < 2 * block or any(date.fromisoformat(right) - date.fromisoformat(left) != timedelta(days=7)
                           for left, right in zip(dates, dates[1:])):
        return None
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n, size=(draws, (n + block - 1) // block))
    positions = (starts[:, :, None] + np.arange(block)) % n
    stats = np.asarray(differences)[positions.reshape(draws, -1)[:, :n]].mean(axis=1)
    return [float(value) for value in np.quantile(stats, [0.025, 0.975])]


def paired_metrics(rows, values, reference, interval_config):
    dates = [row["target_week_start_utc"] for row in rows if row["target_week_start_utc"] in values]
    if not dates:
        return {"n": 0}
    target = {row["target_week_start_utc"]: row["realized_return"] for row in rows}
    errors = np.array([10000 * (values[day] - target[day]) for day in dates])
    ref_errors = np.array([10000 * (reference[day] - target[day]) for day in dates])
    squared_diff = errors**2 - ref_errors**2
    ref_mse = float(np.mean(ref_errors**2))
    mse = float(np.mean(errors**2))
    return {
        "n": len(dates), "rmse_bp": mse**0.5, "mae_bp": float(np.mean(np.abs(errors))),
        "r2_vs_matched_reference": 1 - mse / ref_mse if ref_mse else None,
        "mean_paired_mse_difference_bp_squared": float(np.mean(squared_diff)),
        "paired_block_95_interval_bp_squared": paired_interval(
            dates, squared_diff, interval_config["block_weeks"], interval_config["draws"], interval_config["seed"]
        ),
        "sample_dates": dates,
    }


def summarize(rows, model_results, interval_config):
    reference = {row["target_week_start_utc"]: row["predictions"]["training_mean"] for row in rows}
    dates = set(reference)
    forecasts = {
        name: {row["target_week_start_utc"]: row["predictions"][name] for row in rows}
        for name in rows[0]["predictions"]
    }
    model_diagnostics = {}
    for name, (results, demonstrations) in model_results.items():
        if set(results) != dates:
            raise ValueError(f"{name} lacks an explicit output or failure status for each validation week")
        forecasts[name] = {}
        for week, item in results.items():
            status = item["status"]
            if status not in ("ok", "abstained", "invalid_response", "runtime_failure"):
                raise ValueError(f"{name}: unrecognized model status {status!r}")
            if status == "ok":
                bps = item["prediction_bps"]
                if type(bps) is not int or bps < -10000 or not isfinite(item["prediction"]) or item["prediction"] != bps / 10000:
                    raise ValueError(f"{name}: inconsistent basis-point forecast")
                forecasts[name][week] = item["prediction"]
            elif item["prediction"] is not None:
                raise ValueError(f"{name}: a missing forecast cannot be scored")
        outputs = [results[week]["prediction_bps"] for week in forecasts[name]]
        model_diagnostics[name] = {
            "status_counts": dict(Counter(item["status"] for item in results.values())),
            "unique_numeric_outputs": len(set(outputs)),
            "mode": Counter(outputs).most_common(1)[0] if outputs else None,
            "count_equal_to_any_demonstration": sum(output in demonstrations for output in outputs),
            "count_equal_to_last_demonstration": outputs.count(demonstrations[-1]),
        }
    common = set.intersection(*(set(values) for values in forecasts.values()))
    return {
        "evaluated_weeks": len(rows),
        "common_weeks": len(common),
        "coverage_and_available_metrics": {
            name: {"coverage": len(values) / len(rows), **paired_metrics(rows, values, reference, interval_config)}
            for name, values in forecasts.items()
        },
        "common_support_metrics": {
            name: paired_metrics(rows, {week: value for week, value in values.items() if week in common},
                                 reference, interval_config)
            for name, values in forecasts.items()
        },
        "kalman_vs_static_ols": paired_metrics(rows, forecasts["online_kalman"], forecasts["fixed_ols"], interval_config),
        "model_diagnostics": model_diagnostics,
    }
