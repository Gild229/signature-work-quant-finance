# Score a recorded weekly forecast ledger using the frozen evaluation protocol.
import argparse
from collections import Counter
from datetime import date, timedelta
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from btc_weekly_scoring import paired_metrics


STATUS = ("ok", "abstained", "invalid_response", "runtime_failure", "missing_input")


def unique_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"Duplicate JSON field: {name}")
        result[name] = value
    return result


def parse(data):
    return json.loads(data, object_pairs_hook=unique_fields)


def finite(value, description):
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError(f"{description} must be a finite number")
    return float(value)


def expected_weeks(calendar):
    start = date.fromisoformat(calendar["first_target_week_utc"])
    end = date.fromisoformat(calendar["last_target_week_utc"])
    weeks = [(start + timedelta(weeks=index)).isoformat() for index in range(calendar["expected_full_weeks"])]
    if start.weekday() != 0 or end.weekday() != 0 or not weeks or weeks[-1] != end.isoformat():
        raise ValueError("Protocol week calendar is inconsistent")
    return weeks


def valid_prediction(record, llm):
    field = "prediction_bps" if llm else "prediction_decimal"
    if set(record) != {"status", field} or record["status"] not in STATUS:
        raise ValueError(f"Expected one recognized status and a {field} field")
    value = record[field]
    if record["status"] != "ok":
        if value is not None:
            raise ValueError("An unscorable forecast must have a null prediction field")
        return None
    if llm and type(value) is not int:
        raise ValueError("An accepted LLM forecast must be an integer number of basis points")
    scalar = finite(value, field) / (10000 if llm else 1)
    if scalar < -1:
        raise ValueError("An accepted prediction cannot be below the simple-return floor")
    return scalar


def collect(protocol, rows):
    weeks = expected_weeks(protocol["reserved_calendar"])
    if [row["target_week_start_utc"] for row in rows] != weeks:
        raise ValueError("Ledger must have one row per scheduled week in chronological order")
    roster = protocol["method_roster"]
    llms = set(roster["llm_models"])
    methods = roster["statistical_models"] + roster["llm_models"]
    if len(set(methods)) != len(methods):
        raise ValueError("The frozen method roster contains duplicate names")
    outcomes = []
    available = {name: {} for name in methods}
    statuses = {name: Counter() for name in methods}
    for row in rows:
        week = row["target_week_start_utc"]
        result = row["realized_return"]
        if result is not None:
            y = finite(result, "Realized return")
            if y < -1:
                raise ValueError("A realized simple return cannot be below -1")
            outcomes.append({"target_week_start_utc": week, "realized_return": y})
        if set(row["forecasts"]) != set(methods):
            raise ValueError(f"{week} lacks a recorded status for every frozen method")
        for name, forecast in row["forecasts"].items():
            prediction = valid_prediction(forecast, name in llms)
            statuses[name][forecast["status"]] += 1
            if result is not None and prediction is not None:
                available[name][week] = prediction
    return weeks, outcomes, available, statuses


def score(protocol, rows):
    weeks, outcomes, forecasts, counts = collect(protocol, rows)
    primary = protocol["primary_comparison"]
    settings = protocol["paired_interval"]
    names = [primary["candidate"], primary["reference"]]
    primary_days = set(forecasts[names[0]]) & set(forecasts[names[1]])
    common_days = set.intersection(*(set(values) for values in forecasts.values()))
    train_mean = forecasts[protocol["secondary_comparison"]["historical_reference"]]

    def compare(a, b, days):
        left = {day: a[day] for day in sorted(days)}
        right = {day: b[day] for day in sorted(days)}
        return paired_metrics(outcomes, left, right, settings)

    result = compare(forecasts[names[0]], forecasts[names[1]], primary_days)
    comparison_result = compare(forecasts[names[1]], forecasts[names[0]], primary_days)
    interval = result.get("paired_block_95_interval_bp_squared")
    direction = "paired_interval_unavailable"
    if interval is not None:
        low, high = interval
        direction = "favors_online_kalman" if high < 0 else "favors_fixed_ols" if low > 0 else "inconclusive"
    method_rows = {}
    for name, predictions in forecasts.items():
        method_rows[name] = {
            "forecast_status_counts": {state: counts[name][state] for state in STATUS},
            "valid_forecast_coverage": counts[name]["ok"] / len(weeks),
            "scoreable_with_outcome_weeks": len(predictions),
            "paired_vs_frozen_training_mean": compare(predictions, train_mean, predictions.keys() & train_mean.keys()),
            "all_model_common_metrics_vs_training_mean": compare(predictions, train_mean, common_days),
        }
    expanding_ols = forecasts[protocol["secondary_comparison"]["updating_control"]]
    candidate = forecasts[names[0]]
    return {
        "scheduled_weeks": len(weeks),
        "weeks_with_realized_return": len(outcomes),
        "all_model_common_weeks": len(common_days),
        "primary_comparison": {
            "candidate": names[0], "reference": names[1], "interpretation": direction,
            "reference_rmse_bp": comparison_result.get("rmse_bp"),
            "reference_mae_bp": comparison_result.get("mae_bp"), **result,
        },
        "online_kalman_vs_expanding_ols": compare(candidate, expanding_ols, candidate.keys() & expanding_ols.keys()),
        "methods": method_rows,
    }


def main():
    parser = argparse.ArgumentParser(description="Score a recorded weekly forecast ledger under a frozen protocol")
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = args.protocol.read_bytes()
    protocol = parse(data)
    protocol_hash = sha256(data).hexdigest()
    ledger_bytes = args.ledger.read_bytes()
    ledger = parse(ledger_bytes)
    if ledger["protocol_sha256"] != protocol_hash:
        raise ValueError("Forecast ledger does not bind the protocol checksum")
    summary = score(protocol, ledger["rows"])
    summary["protocol_sha256"] = protocol_hash
    summary["ledger_sha256"] = sha256(ledger_bytes).hexdigest()
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, allow_nan=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
