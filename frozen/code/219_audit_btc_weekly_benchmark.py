# Audit development forecasts and compare them with an expanding OLS baseline.
import argparse
import csv
from datetime import date, datetime, timedelta
from hashlib import file_digest
import json
from math import fsum, isclose, sqrt
from pathlib import Path
import sys

import numpy as np


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from btc_weekly_scoring import paired_metrics


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def audit_boundaries(base, weekly_csv):
    if digest(weekly_csv) != base["weekly_input_sha256"]:
        raise ValueError("Weekly input does not match the benchmark receipt")
    with weekly_csv.open(newline="", encoding="utf-8") as stream:
        inputs = {row["target_week_start_utc"]: row for row in csv.DictReader(stream)}
    training = base["training_rows"]
    validation = base["validation_rows"]
    first_cutoff = datetime.fromisoformat(validation[0]["issued_at_utc"])
    for row in training + validation:
        week = row["target_week_start_utc"]
        raw = inputs[week]
        if float(raw["realized_return"]) != row["realized_return"]:
            raise ValueError(f"The source label changed on {week}")
        labels = datetime.fromisoformat(row["label_available_after_utc"])
        cutoff = datetime.fromisoformat(row["issued_at_utc"])
        if cutoff >= labels or labels.date() - date.fromisoformat(week) != timedelta(days=7):
            raise ValueError(f"Incorrect label horizon on {week}")
    if any(datetime.fromisoformat(row["label_available_after_utc"]) >= first_cutoff for row in training):
        raise ValueError("An initial training label was not mature at the first cutoff")
    for row in validation:
        week = row["target_week_start_utc"]
        cutoff = datetime.fromisoformat(row["issued_at_utc"])
        eligible_label_end = max(datetime.fromisoformat(raw["label_available_after_utc"]) for raw in inputs.values()
                                 if datetime.fromisoformat(raw["label_available_after_utc"]) < cutoff)
        observed = row["kalman_availability_audit"]["max_assimilated_label_available_after_utc"]
        if datetime.fromisoformat(observed) != eligible_label_end:
            raise ValueError(f"Kalman label availability audit differs from the input calendar on {week}")
    return inputs


def audit_metrics(directory, base, summary):
    rows = base["validation_rows"]
    observed = {row["target_week_start_utc"]: row["realized_return"] for row in rows}
    estimates = {key: {row["target_week_start_utc"]: row["predictions"][key] for row in rows}
                 for key in rows[0]["predictions"]}
    for model in base["protocol"]["model_ids"]:
        path = directory / model / "predictions.json"
        if path.is_file():
            predicted = json.loads(path.read_bytes())
            estimates[model] = {week: item["prediction"] for week, item in predicted.items() if item["status"] == "ok"}
    common = set.intersection(*(set(values) for values in estimates.values()))
    if len(common) != summary["common_weeks"]:
        raise ValueError("Common dates differ from the recorded summary")
    for field, common_only in (("coverage_and_available_metrics", False), ("common_support_metrics", True)):
        for key, values in estimates.items():
            errors = [10000 * (prediction - observed[week]) for week, prediction in values.items()
                      if not common_only or week in common]
            cell = summary[field][key]
            if cell["n"] != len(errors):
                raise ValueError(f"{key}: scored count differs")
            if errors:
                rmse = sqrt(fsum(value**2 for value in errors) / len(errors))
                mae = fsum(abs(value) for value in errors) / len(errors)
                if not isclose(cell["rmse_bp"], rmse, abs_tol=1e-10) or not isclose(cell["mae_bp"], mae, abs_tol=1e-10):
                    raise ValueError(f"{key}: independently recomputed error differs from the run")
    return estimates


def additional_expanding_ols(base, inputs):
    rows = base["validation_rows"]
    meta = base["metadata"]
    features = meta["feature_names"]
    mean = np.array(meta["scaler_mean"])
    scale = np.array(meta["scaler_scale"])
    source = list(inputs.values())
    x = np.array([[float(row[name]) for name in features] for row in source])
    design = np.column_stack((np.ones(len(x)), np.round((x - mean) / scale, 8)))
    target = np.array([float(row["realized_return"]) for row in source])
    end = [datetime.fromisoformat(row["label_available_after_utc"]) for row in source]
    results = {}
    for row in rows:
        cutoff = datetime.fromisoformat(row["issued_at_utc"])
        masks = np.array([timestamp < cutoff for timestamp in end])
        beta, _, rank, _ = np.linalg.lstsq(design[masks], target[masks], rcond=None)
        if rank != design.shape[1]:
            raise ValueError("Expanding OLS validation design must have full rank")
        results[row["target_week_start_utc"]] = float(np.r_[1, row["features"]] @ beta)
    return results


def annual_sensitivity(rows, forecasts):
    truth = {row["target_week_start_utc"]: row["realized_return"] for row in rows}
    years = sorted({day[:4] for day in truth})
    common = set.intersection(*(set(values) for values in forecasts.values()))
    annual = {}
    for year in years:
        year_weeks = sorted(day for day in common if day.startswith(year))
        cells = {}
        for method, values in forecasts.items():
            errors = [10000 * (values[day] - truth[day]) for day in year_weeks]
            cells[method] = {
                "n": len(errors),
                "rmse_bp": sqrt(fsum(value**2 for value in errors) / len(errors)) if errors else None,
                "mae_bp": fsum(abs(value) for value in errors) / len(errors) if errors else None,
            }
        annual[year] = cells
    return annual


def main():
    parser = argparse.ArgumentParser(description="Independent weekly development audit and expanding-OLS sensitivity")
    parser.add_argument("--run-dir", type=Path, required=True)
    arguments = parser.parse_args()
    run = arguments.run_dir
    base = json.loads((run / "base.json").read_bytes())
    summary = json.loads((run / "summary.json").read_bytes())
    if digest(run / "base.json") != summary["base_sha256"]:
        raise ValueError("Summary does not bind the benchmark base file")
    inputs = audit_boundaries(base, run / "weekly.csv")
    forecasts = audit_metrics(run, base, summary)
    estimates = additional_expanding_ols(base, inputs)
    rows = base["validation_rows"]
    settings = base["protocol"]["development_interval"]
    audit = {
        "weekly_input_sha256": base["weekly_input_sha256"],
        "benchmark_summary_sha256": digest(run / "summary.json"),
        "independently_verified_rmse_and_mae": len(forecasts),
        "independently_verified_availability_rows": len(rows),
        "common_support_by_year": annual_sensitivity(rows, forecasts | {"expanding_ols": estimates}),
        "development_sensitivity": {
            "scope": "Expanding OLS refits using the same newly matured labels and frozen feature scaler as Kalman.",
            "expanding_ols_vs_training_mean": paired_metrics(rows, estimates, forecasts["training_mean"], settings),
            "online_kalman_vs_expanding_ols": paired_metrics(rows, forecasts["online_kalman"], estimates, settings),
        },
    }
    with (run / "independent_audit.json").open("x", encoding="utf-8") as file:
        json.dump(audit, file, allow_nan=False, indent=2)
        file.write("\n")
    print(f"Independently verified {len(rows)} weekly cutoffs and {len(forecasts)} scorecards", flush=True)


if __name__ == "__main__":
    main()
