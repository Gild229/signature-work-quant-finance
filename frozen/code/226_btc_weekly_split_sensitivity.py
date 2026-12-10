# Evaluate weekly statistical forecasts across alternative development splits.
import argparse
import csv
from datetime import date, datetime, timedelta
from hashlib import sha256
from io import StringIO
import json
from math import isclose
from pathlib import Path
from runpy import run_path
import sys


CODE = Path(__file__).resolve().parent
PROJECT = CODE.parent
sys.path.insert(0, str(CODE))

from btc_weekly_baselines import FEATURE_NAMES, forecast
from btc_weekly_scoring import paired_metrics


SPEC = PROJECT / "configs/btc_weekly_split_sensitivity_v1.json"
BASE_PROTOCOL = PROJECT / "configs/btc_weekly_development_v1.json"
ARCHIVED_RECEIPT = PROJECT / "evidence/restart_20261009/btc_weekly_development_20261208/completion.json"
AUDIT = CODE / "219_audit_btc_weekly_benchmark.py"
KERNEL = PROJECT / "src/user_kalman_kernel.py"
METHODS = ("zero", "training_mean", "expanding_mean", "fixed_ols", "expanding_ols", "online_kalman")
WEEK = timedelta(days=7)


def digest(raw):
    return sha256(raw).hexdigest()


def roster(first, last):
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    if any(value.weekday() != 0 for value in (start, end)) or end < start:
        raise ValueError("Expected a chronological range of Monday target weeks")
    return [(start + step * WEEK).isoformat() for step in range((end - start) // WEEK + 1)]


def predictions_for(base, inputs, expanding_ols):
    rows = base["validation_rows"]
    predictions = {method: {row["target_week_start_utc"]: row["predictions"][method] for row in rows}
                   for method in rows[0]["predictions"]}
    predictions["expanding_ols"] = expanding_ols(base, inputs)
    return predictions


def aggregate_metrics(rows, estimates, reference, interval):
    result = paired_metrics(rows, estimates, reference, interval)
    if result["n"] != len(rows) or result["paired_block_95_interval_bp_squared"] is None:
        raise ValueError("A comparison lacks the declared consecutive weekly support")
    result.pop("sample_dates")
    return result


def score(rows, predictions, interval):
    weeks = [row["target_week_start_utc"] for row in rows]
    matched = {method: {week: forecasts[week] for week in weeks} for method, forecasts in predictions.items()}
    metrics = {method: aggregate_metrics(rows, matched[method], matched["training_mean"], interval)
               for method in METHODS}
    paired = {method: aggregate_metrics(rows, matched["online_kalman"], matched[method], interval)
              for method in ("fixed_ols", "expanding_ols")}
    for method, cell in paired.items():
        from_rmse = metrics["online_kalman"]["rmse_bp"]**2 - metrics[method]["rmse_bp"]**2
        if not isclose(cell["mean_paired_mse_difference_bp_squared"], from_rmse, abs_tol=1e-8):
            raise ValueError(f"Paired loss differs from matched-support MSE subtraction for {method}")
    return {"weeks": len(rows), "metrics_vs_training_mean": metrics, "kalman_vs_ols": paired}


def check_causality(inputs, base, predictions, first, last, ratio, expanding_ols):
    changed = dict(inputs)
    original = inputs[first]
    changed[first] = {**original, "realized_return": repr(float(original["realized_return"]) + 0.5)}
    alternative = forecast(list(changed.values()), first, last, KERNEL, ratio)
    recomputed = predictions_for(alternative, changed, expanding_ols)
    available = datetime.fromisoformat(original["label_available_after_utc"])
    rows = base["validation_rows"]
    blocked = [row["target_week_start_utc"] for row in rows if datetime.fromisoformat(row["issued_at_utc"]) <= available]
    next_mature = rows[len(blocked)]["target_week_start_utc"]
    if len(blocked) != 2 or any(predictions[method][week] != recomputed[method][week] for method in METHODS for week in blocked):
        raise ValueError("A development-label perturbation changed a forecast before label maturity")
    if any(predictions[method][next_mature] == recomputed[method][next_mature]
           for method in ("expanding_mean", "expanding_ols", "online_kalman")):
        raise ValueError("A mature perturbed label did not reach all three online estimators")
    if any(predictions[method] != recomputed[method] for method in ("zero", "training_mean", "fixed_ols")):
        raise ValueError("A development-label perturbation changed a fixed estimator")
    return {"pre_maturity_forecast_origins_unchanged": len(blocked), "first_mature_update_detected": True,
            "fixed_forecasts_unchanged": True}


def run(weekly_csv):
    spec_raw = SPEC.read_bytes()
    protocol_raw = BASE_PROTOCOL.read_bytes()
    spec, protocol = json.loads(spec_raw), json.loads(protocol_raw)
    archive = json.loads(ARCHIVED_RECEIPT.read_bytes())
    starts = spec["split_first_target_weeks_utc"]
    last = spec["last_target_week_utc"]
    common_first = spec["common_first_target_week_utc"]
    common = roster(common_first, last)
    if (spec["source_protocol"] != BASE_PROTOCOL.name or starts != sorted(set(starts))
            or starts[0] != protocol["first_validation_week"] or starts[-1] != common_first
            or last != protocol["last_validation_week"] or len(common) != spec["expected_common_weeks"]
            or spec["statistical_methods"] != list(METHODS)):
        raise ValueError("The sensitivity configuration conflicts with the original benchmark or common roster")
    ratio = protocol["kalman_process_to_observation_ratio_per_week"]
    interval = protocol["development_interval"]
    if ratio != archive["scope"]["kalman_process_to_observation_ratio_per_week"] or interval != archive["scope"]["development_interval"]:
        raise ValueError("Kalman or interval settings differ from the original benchmark")
    input_raw = weekly_csv.read_bytes()
    source_sha = digest(input_raw)
    if source_sha != spec["source_weekly_sha256"] or source_sha != archive["local_artifact_sha256"]["weekly.csv"]:
        raise ValueError("Use only the SHA-256-pinned development weekly input")
    source = list(csv.DictReader(StringIO(input_raw.decode("utf-8"))))
    actual_roster = [row["target_week_start_utc"] for row in source]
    if (actual_roster != roster(archive["data"]["first_target_week_start_utc"], last)
            or len(source) != archive["data"]["weekly_rows"]
            or max(row["label_available_after_utc"][:10] for row in source) >= protocol["reserved_start_utc"]):
        raise ValueError("Weekly input does not match the permitted archived development roster")

    audit = run_path(str(AUDIT))
    splits = {}
    for first in starts:
        base = forecast(source, first, last, KERNEL, ratio)
        base["weekly_input_sha256"] = source_sha
        inputs = audit["audit_boundaries"](base, weekly_csv)
        rows = base["validation_rows"]
        native_weeks = [row["target_week_start_utc"] for row in rows]
        rows_by_week = {row["target_week_start_utc"]: row for row in rows}
        if native_weeks != roster(first, last) or not set(common) <= rows_by_week.keys():
            raise ValueError("A sensitivity split does not include the declared native and common weeks")
        predictions = predictions_for(base, inputs, audit["additional_expanding_ols"])
        native = score(rows, predictions, interval)
        shared = score([rows_by_week[week] for week in common], predictions, interval)
        metadata = base["metadata"]
        causal = check_causality(inputs, base, predictions, first, last, ratio, audit["additional_expanding_ols"])
        splits[first] = {
            "training_weeks": metadata["training_row_count"],
            "native_validation_weeks": len(rows),
            "availability_rows_verified": len(rows),
            "observation_variance": metadata["observation_variance"],
            "process_variance_per_utc_week": metadata["process_variance_per_utc_week"],
            "native_support": native,
            "common_support": shared,
            "artificial_label_perturbation": causal,
        }
    original = splits[starts[0]]["native_support"]["metrics_vs_training_mean"]
    for method in ("fixed_ols", "online_kalman"):
        for measure in ("rmse_bp", "mae_bp", "mean_paired_mse_difference_bp_squared"):
            if not isclose(original[method][measure], archive["metrics_common"][method][measure], rel_tol=1e-12, abs_tol=1e-8):
                raise ValueError(f"Original benchmark replay disagrees for {method} {measure}")

    return {
        "scope": "retrospective weekly development split sensitivity",
        "primary_loss": protocol["primary_loss"],
        "paired_difference": "Kalman squared prediction error minus comparator squared prediction error in squared basis points",
        "split_first_target_weeks_utc": starts,
        "common_first_target_week_utc": common_first,
        "last_target_week_utc": last,
        "common_weeks": len(common),
        "methods": list(METHODS),
        "features": list(FEATURE_NAMES),
        "kalman_process_to_observation_ratio_per_week": ratio,
        "development_interval": interval,
        "interval_scope": spec["interval_scope"],
        "splits": splits,
        "provenance": {
            "weekly_input_rows": len(source),
            "weekly_input_sha256": source_sha,
            "sensitivity_config_sha256": digest(spec_raw),
            "source_protocol_sha256": digest(protocol_raw),
            "code_sha256": {path.name: digest(path.read_bytes()) for path in
                            (Path(__file__), AUDIT, CODE / "btc_weekly_baselines.py", CODE / "btc_weekly_scoring.py", KERNEL)},
        },
        "original_fixed_ols_and_kalman_metrics_matched": True,
        "reserved_data_opened": False,
        "llm_calls": 0,
        "orders_sent": 0,
    }


def main():
    parser = argparse.ArgumentParser(description="Evaluate archived BTC weekly statistical forecasts across development splits")
    parser.add_argument("--weekly-csv", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.output.exists():
            raise ValueError("Use a new output file")
        result = run(args.weekly_csv)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write("\n")
        print(f"Verified {len(result['splits'])} development splits on {result['common_weeks']} common target weeks")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
