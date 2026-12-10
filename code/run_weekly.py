# Replay weekly statistical forecasts and score them alongside archived language-model forecasts.
import argparse
from collections import Counter, deque
import csv
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import mkdtemp

import numpy as np


WEEK = timedelta(days=7)
LEAD = timedelta(minutes=5)
EXCLUDED_BRIDGE = "2024-12-30"
PROTOCOL_PATH = Path("configs/btc_weekly_holdout_protocol_v1.json")
PROTOCOL_SHA256 = "d557c12e052ddf99f28a5e8f1e504a709ecf691cb2dbbc71b509c87e7d2ff70b"
STAT_FIELDS = ("zero", "training_mean", "expanding_mean", "fixed_ols", "online_kalman", "expanding_ols")
STATUSES = ("ok", "abstained", "invalid_response", "runtime_failure", "missing_input")


def at_utc(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta():
        raise ValueError(f"Expected UTC timestamp: {value}")
    return parsed


def utc_now():
    return datetime.now(UTC).isoformat()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def binding(path):
    return sha256(path.read_bytes()).hexdigest()


def verified_json(path, expected=None):
    contents = path.read_bytes()
    if expected is not None and sha256(contents).hexdigest() != expected:
        raise ValueError(f"Digest mismatch: {path}")
    return json.loads(contents)


def emit(stream, value):
    stream.write(json_bytes(value))
    stream.flush()
    os.fsync(stream.fileno())


def week_distance(left, right):
    elapsed, remainder = divmod(right - left, WEEK)
    if elapsed < 0 or remainder:
        raise ValueError("Feature origins must advance in whole UTC weeks")
    return elapsed


def expected_dates(calendar):
    start = date.fromisoformat(calendar["first_target_week_utc"])
    return [(start + i * WEEK).isoformat() for i in range(calendar["expected_full_weeks"])]


def verify_features(rows, calendar):
    if [row["target_week_start_utc"] for row in rows] != expected_dates(calendar):
        raise ValueError("Feature inputs do not match the frozen calendar")
    for row in rows:
        week = at_utc(row["target_week_start_utc"] + "T00:00:00+00:00")
        if at_utc(row["issued_at_utc"]) != week - LEAD:
            raise ValueError("Unexpected nominal issuance timestamp")
        if any(key in row for key in ("realized_return", "outcome", "target_return")):
            raise ValueError("Sealed feature packet contains an outcome field")
        features = row["features"]
        if features is not None and (len(features) != 3 or
                not all(type(x) in (float, int) and isfinite(x) and round(x, 8) == x for x in features)):
            raise ValueError("Expected three finite eight-place features or null")


def locked_preflight(bundle):
    frozen = bundle / "frozen"
    protocol_file = frozen / PROTOCOL_PATH
    protocol = verified_json(protocol_file, PROTOCOL_SHA256)
    for relative, expected in protocol["frozen_artifacts"].items():
        if binding(frozen / relative) != expected:
            raise ValueError(f"Frozen artifact digest differs: {relative}")
    if tuple(protocol["method_roster"]["statistical_models"]) != STAT_FIELDS:
        raise ValueError("Unexpected statistical roster")
    return frozen, protocol_file, protocol


def development_rows(data, protocol):
    config = protocol["calibration"]
    cal = data / "calibration"
    base = verified_json(cal / "base.json", config["development_base_sha256"])
    checkpoint = verified_json(cal / "checkpoint.json", config["bound_online_checkpoint_sha256"])
    original = cal / "weekly.csv"
    if binding(original) != config["development_weekly_fixture_sha256"]:
        raise ValueError("Original weekly calibration bytes do not match the protocol")
    fixed = checkpoint["fixed_calibration"]
    mean = np.asarray(fixed["scaler_mean"])
    scale = np.asarray(fixed["scaler_scale"])
    names = config["features"]
    rows = []
    with original.open(newline="") as stream:
        for record in csv.DictReader(stream):
            raw_features = np.asarray([float(record[name]) for name in names])
            rows.append({
                "week": record["target_week_start_utc"],
                "origin": at_utc(record["issued_at_utc"]),
                "available": at_utc(record["label_available_after_utc"]),
                "features": [round(float(value), 8) for value in (raw_features - mean) / scale],
                "target": float(record["realized_return"]),
            })
    calendar = [(date(2018, 1, 22) + i * WEEK).isoformat() for i in range(362)]
    if [row["week"] for row in rows] != calendar:
        raise ValueError("Unexpected development calibration chronology")
    for row in rows:
        monday = at_utc(row["week"] + "T00:00:00+00:00")
        if row["origin"] != monday - LEAD or row["available"] != monday + WEEK:
            raise ValueError("Development calibration has an inconsistent internal clock")
        if not isfinite(row["target"]) or row["target"] < -1:
            raise ValueError("Development calibration has an invalid outcome")
    by_week = {row["week"]: row for row in rows}
    for record in base["training_rows"] + base["validation_rows"]:
        row = by_week[record["target_week_start_utc"]]
        if row["features"] != record["features"] or row["target"] != record["realized_return"]:
            raise ValueError("Rebuilt calibration row differs from the frozen base")
    return rows, checkpoint


class OnlineMethods:
    def __init__(self, training_rows, fixed, predict_state, measurement_update):
        self.model_predict = predict_state
        self.model_update = measurement_update
        self.fixed_beta = np.asarray(fixed["fixed_ols_coefficients"])
        self.fixed_mean = fixed["training_mean"]
        self.q = fixed["process_variance_per_utc_week"]
        self.r = fixed["observation_variance"]
        if fixed["robust_update"] is not False or self.q != self.r * 0.0125:
            raise ValueError("Frozen weekly Kalman parameters differ")
        self.beta = self.fixed_beta.copy()
        self.covariance = np.asarray(fixed["initial_covariance"])
        self.origin = at_utc(fixed["initial_state_feature_origin_utc"])
        self.latest_available = training_rows[-1]["available"]
        self.design = [[1.0, *row["features"]] for row in training_rows]
        self.targets = [row["target"] for row in training_rows]
        self.running_sum = float(np.asarray(self.targets).sum())
        self.assimilated = [row["week"] for row in training_rows]

    def state(self):
        return {
            "posterior_feature_origin_utc": self.origin.isoformat(),
            "coefficients": self.beta.tolist(),
            "covariance": self.covariance.tolist(),
            "expanding_observation_count": len(self.targets),
            "expanding_return_sum": self.running_sum,
            "max_assimilated_label_available_after_utc": self.latest_available.isoformat(),
        }

    def assimilate(self, row, cutoff):
        day = row["week"]
        if row["available"] >= cutoff or day in self.assimilated or day == EXCLUDED_BRIDGE:
            raise ValueError("An immature, duplicate or excluded outcome reached an adaptive method")
        previous_state = self.state()
        elapsed = week_distance(self.origin, row["origin"])
        beta, covariance = self.model_predict(self.beta, self.covariance, self.q * elapsed)
        vector = [1.0, *row["features"]]
        self.beta, self.covariance = self.model_update(
            beta, covariance, np.asarray([vector]), np.asarray([row["target"]]), self.r, robust_update=False,
        )
        if not np.isfinite(self.beta).all() or not np.isfinite(self.covariance).all():
            raise ValueError("Nonfinite posterior from the pinned Kalman kernel")
        self.origin = row["origin"]
        self.latest_available = row["available"]
        self.design.append(vector)
        self.targets.append(row["target"])
        self.running_sum += row["target"]
        self.assimilated.append(day)
        return {
            "label_target_week_start_utc": day, "label_available_after_utc": row["available"].isoformat(),
            "admitted_at_simulated_cutoff_utc": cutoff.isoformat(), "decimal_outcome": row["target"],
            "label_feature_vector": row["features"], "update_elapsed_utc_weeks": elapsed,
            "previous": previous_state, "posterior": self.state(),
        }

    def forecast(self, cutoff, features):
        elapsed = week_distance(self.origin, cutoff)
        unconditional = {"zero": 0.0, "training_mean": self.fixed_mean,
                         "expanding_mean": self.running_sum / len(self.targets)}
        if features is None:
            return unconditional, elapsed, None
        projected_beta, projected_covariance = self.model_predict(self.beta, self.covariance, self.q * elapsed)
        x = np.asarray([1.0, *features])
        expanding_beta = np.linalg.lstsq(np.asarray(self.design), np.asarray(self.targets), rcond=None)[0]
        return {
            **unconditional,
            "fixed_ols": float(x @ self.fixed_beta),
            "online_kalman": float(x @ projected_beta),
            "expanding_ols": float(x @ expanding_beta),
        }, elapsed, projected_covariance.tolist()


def checkpoint_handoff(frozen, rows, checkpoint, first_cutoff):
    sys.path.insert(0, str(frozen / "code"))
    from btc_validation_kalman import load_kernel
    predict, update = load_kernel(frozen / "src/user_kalman_kernel.py")
    tracker = OnlineMethods(rows[:257], checkpoint["fixed_calibration"], predict, update)
    first_updates = [tracker.assimilate(row, first_cutoff) for row in rows[257:]]
    expected = checkpoint["online_posterior"]
    state = tracker.state()
    checks = {
        "mature_observations": len(tracker.targets) == expected["total_mature_observations"] == 362,
        "additions": len(first_updates) == expected["online_assimilated_rows"] == 105,
        "all_updates_in_order": sha256(json_bytes(tracker.assimilated[257:])).hexdigest() ==
                                expected["assimilated_target_weeks_sha256"],
        "same_origin": state["posterior_feature_origin_utc"] == expected["state_feature_origin_utc"],
        "same_maturity": tracker.latest_available.isoformat() == expected["last_assimilated_label_available_after_utc"],
        "same_sum": abs(tracker.running_sum - expected["expanding_return_sum"]) <= 1e-13,
        "same_coefficients": bool(np.allclose(tracker.beta, expected["coefficients"], atol=1e-13, rtol=1e-11)),
        "same_covariance": bool(np.allclose(tracker.covariance, expected["covariance"], atol=1e-13, rtol=1e-11)),
        "first_projection_weeks": week_distance(tracker.origin, first_cutoff) == 2,
        "excluded_bridge_never_in_handoff": EXCLUDED_BRIDGE not in tracker.assimilated,
        "included_development_bridge": tracker.assimilated[257] == "2022-12-26",
    }
    if not all(checks.values()):
        raise ValueError(f"Checkpoint reconstruction failed: {checks}")
    tracker.beta = np.asarray(expected["coefficients"])
    tracker.covariance = np.asarray(expected["covariance"])
    tracker.running_sum = expected["expanding_return_sum"]
    return tracker, {"checkpoint_checks": checks, "checkpoint_state": tracker.state(),
                     "mature_target_weeks": tracker.assimilated.copy(), "handoff_updates": first_updates,
                     "excluded_bridge_week": EXCLUDED_BRIDGE, "replay_timestamp_utc": utc_now()}


def llm_index(records, weeks, models):
    result = {}
    for entry in records:
        key = (entry["target_week_start_utc"], entry["method_id"])
        state = entry["status"]
        value = entry["prediction_bps"]
        if key in result or state not in STATUSES or type(entry.get("attempted")) is not bool:
            raise ValueError(f"Malformed or duplicate LLM status: {key}")
        if (state == "ok" and (type(value) is not int or value < -10000)) or (state != "ok" and value is not None):
            raise ValueError(f"Invalid LLM status/prediction pairing: {key}")
        if not entry["attempted"] and state not in ("missing_input", "runtime_failure"):
            raise ValueError(f"An unattempted call cannot have status {state}: {key}")
        result[key] = entry
    if set(result) != {(week, name) for week in weeks for name in models}:
        raise ValueError("LLM execution ledger must cover every scheduled method-week position")
    return result


def statistical_entry(week, name, predictions, started, ended):
    value = predictions.get(name)
    if value is None:
        status, reason = "missing_input", "required_query_features_missing"
    elif not isfinite(value) or value < -1:
        status, reason = "invalid_response", "nonfinite_or_below_simple_return_floor"
    else:
        status, reason = "ok", None
    return {
        "target_week_start_utc": week, "method_id": name, "status": status,
        "prediction_decimal": value if status == "ok" else None, "reason": reason,
        "attempted": value is not None, "forecast_batch_started_utc": started, "forecast_batch_finished_utc": ended,
    }


def queued_observation(feature, outcome):
    return {
        "week": feature["target_week_start_utc"], "origin": at_utc(feature["issued_at_utc"]),
        "available": at_utc(outcome["label_available_after_utc"]), "features": feature["features"],
        "target": outcome["realized_return"],
    }


def run_weeks(features, outcomes, tracker, llm_pos, models, path):
    pending = deque()
    rows = []
    with ((path / "forecast_seals.jsonl").open("xb") as seals,
          (path / "update_audit.jsonl").open("xb") as updates,
          (path / "outcome_audit.jsonl").open("xb") as realized_log,
          (path / "execution.jsonl").open("xb") as log):
        for feature in features:
            week = feature["target_week_start_utc"]
            cutoff = at_utc(feature["issued_at_utc"])
            newly_assimilated, excluded = [], []
            starting_state = tracker.state()
            while pending and pending[0]["available"] < cutoff:
                record = pending.popleft()
                if record["target"] is None or record["features"] is None:
                    excluded.append({"target_week_start_utc": record["week"],
                                     "reason": "missing_outcome_or_required_model_features"})
                else:
                    newly_assimilated.append(tracker.assimilate(record, cutoff))
            causal_weeks = tracker.assimilated.copy()
            if tracker.latest_available >= cutoff or causal_weeks[-1] >= week:
                raise ValueError(f"Look-ahead check failed for {week}")
            started = utc_now()
            guesses, projected_weeks, projected_covariance = tracker.forecast(cutoff, feature["features"])
            ended = utc_now()
            forecasts, provenance = {}, []
            for name in STAT_FIELDS:
                state = statistical_entry(week, name, guesses, started, ended)
                forecasts[name] = {key: state[key] for key in ("status", "prediction_decimal")}
                provenance.append(state)
            for name in models:
                state = llm_pos[week, name]
                forecasts[name] = {key: state[key] for key in ("status", "prediction_bps")}
                provenance.append(state)
            seal = {
                "target_week_start_utc": week, "simulated_cutoff_utc": cutoff.isoformat(),
                "sealed_at_actual_utc": utc_now(), "forecast_states": forecasts,
                "feature_record_sha256": sha256(json_bytes(feature)).hexdigest(),
            }
            emit(seals, seal)
            for state in provenance:
                emit(log, {**state, "simulated_cutoff_utc": cutoff.isoformat(),
                           "forecast_seal_sha256": sha256(json_bytes(seal)).hexdigest()})
            emit(updates, {
                "target_week_start_utc": week, "simulated_cutoff_utc": cutoff.isoformat(),
                "starting_posterior": starting_state, "newly_assimilated": newly_assimilated,
                "excluded_after_maturity": excluded, "posterior_for_projection": tracker.state(),
                "projection_elapsed_utc_weeks": projected_weeks, "projected_covariance": projected_covariance,
                "mature_target_weeks_for_all_three_adaptive_methods": causal_weeks,
                "queued_but_not_yet_mature_target_weeks": [record["week"] for record in pending],
                "projection_replaced_posterior": False,
            })
            observation = outcomes.observe(week)
            actual = observation["realized_return"]
            if actual is not None and (not isfinite(actual) or actual < -1):
                raise ValueError("Outcome accessor returned an inadmissible number")
            if (at_utc(observation["label_available_after_utc"]) != cutoff + LEAD + WEEK
                    or observation["target_week_start_utc"] != week):
                raise ValueError("Outcome accessor violated its target or maturity clock")
            emit(realized_log, {**observation, "outcome_read_after_forecast_seal": True,
                               "actual_read_completed_at_utc": utc_now(),
                               "forecast_seal_sha256": sha256(json_bytes(seal)).hexdigest()})
            rows.append({"target_week_start_utc": week, "issued_at_utc": cutoff.isoformat(),
                         "realized_return": actual, "forecasts": forecasts})
            pending.append(queued_observation(feature, observation))
    return rows


def run(bundle, output):
    started = utc_now()
    frozen, protocol_file, protocol = locked_preflight(bundle)
    data = bundle / "data"
    feature_file = data / "features.json"
    source_manifest = data / "data_manifest.json"
    manifest = verified_json(source_manifest)
    if manifest["protocol_sha256"] != PROTOCOL_SHA256:
        raise ValueError("Market-data manifest does not bind the frozen protocol")
    for name, field in (("features.json", "features_sha256"),
                        ("bar_index.json", "bar_index_sha256"),
                        ("normalized_daily.jsonl", "normalized_daily_sha256")):
        if binding(data / name) != manifest[field]:
            raise ValueError(f"Prepared market-data artifact differs from its manifest: {name}")
    llm_file = bundle / "llm/positions.json"
    features = verified_json(feature_file)
    verify_features(features, protocol["reserved_calendar"])
    models = protocol["method_roster"]["llm_models"]
    weeks = expected_dates(protocol["reserved_calendar"])
    llm = llm_index(verified_json(llm_file), weeks, models)
    rows, checkpoint = development_rows(data, protocol)
    tracker, handoff = checkpoint_handoff(frozen, rows, checkpoint, at_utc(features[0]["issued_at_utc"]))
    from prepare_inputs import HistoricalOutcomes
    output.mkdir(parents=True, exist_ok=True)
    files = ("ledger.json", "score.json", "run_receipt.json", "forecast_seals.jsonl", "update_audit.jsonl",
             "outcome_audit.jsonl", "execution.jsonl", "checkpoint_handoff.json", "deviations.json")
    if any((output / name).exists() for name in files):
        raise FileExistsError("Output exists. Rebuild into a separate directory.")
    staging = Path(mkdtemp(prefix=".weekly_run_", dir=output))
    print(f"Replay journal: {staging}", flush=True)
    (staging / "checkpoint_handoff.json").write_bytes(json_bytes(handoff))
    outcomes = HistoricalOutcomes(data)
    final_rows = run_weeks(features, outcomes, tracker, llm, models, staging)
    ledger = staging / "ledger.json"
    ledger.write_bytes(json_bytes({"protocol_sha256": PROTOCOL_SHA256, "rows": final_rows}))
    score_file = staging / "score.json"
    command = [sys.executable, "-I", "-B", str(frozen / "code/224_score_btc_weekly_holdout.py"),
               "--protocol", str(protocol_file), "--ledger", str(ledger), "--output", str(score_file)]
    scored = subprocess.run(command, check=True, capture_output=True, text=True)
    state = Counter((entry["method_id"], entry["status"]) for entry in llm.values())
    (staging / "deviations.json").write_bytes(json_bytes([
        {"method_id": method, "status": status,
         "n": value, "type": "observed_non_ok_status_within_frozen_protocol"}
        for (method, status), value in sorted(state.items()) if status != "ok"
    ]))
    scored_value = verified_json(score_file)
    (staging / "run_receipt.json").write_bytes(json_bytes({
        "run_id": "btc_weekly_historical_holdout_v1_2026_12_10",
        "scope": "protocol-locked historical replay on real archived Binance BTCUSDT spot data",
        "started_at_utc": started, "completed_at_utc": utc_now(),
        "protocol_sha256": PROTOCOL_SHA256, "verified_frozen_artifacts": protocol["frozen_artifacts"],
        "all_models_set": list(STAT_FIELDS) + models, "scheduled_weeks": len(final_rows),
        "planned_method_week_positions": len(final_rows) * (len(STAT_FIELDS) + len(models)),
        "llm_actual_http_attempts": sum(entry["attempted"] for entry in llm.values()),
        "weeks_with_realized_returns": scored_value["weeks_with_realized_return"],
        "statistical_outcomes_visibility": "The current target outcome is read after this week's forecast states are durably written. Prior outcomes stay queued until strictly mature.",
        "llm_outcomes_visibility": "LLM arms read only the sealed forecast feature timeline and original labeled training demonstrations.",
        "data_features_sha256": binding(feature_file), "llm_positions_sha256": binding(llm_file),
        "data_manifest_sha256": binding(source_manifest),
        "data_normalized_daily_sha256": manifest["normalized_daily_sha256"],
        "data_bar_index_sha256": manifest["bar_index_sha256"],
        "runner_sha256": binding(Path(__file__)), "source_environment": {
            "python": sys.version, "numpy": np.__version__, "platform": platform.platform(),
        },
        "scorer_command": command, "scorer_exit_code": scored.returncode,
        "scorer_stdout": scored.stdout, "scorer_stderr": scored.stderr,
        "file_sha256": {name: binding(staging / name) for name in files if name != "run_receipt.json"},
        "paid_api_calls": 0, "orders_sent": 0,
    }))
    for name in files:
        (staging / name).replace(output / name)
    staging.rmdir()
    return {"weeks": len(final_rows), "ledgers": str(output),
            "planned_positions": len(final_rows) * (len(STAT_FIELDS) + len(models)),
            "actual_llm_attempts": sum(entry["attempted"] for entry in llm.values())}


def main():
    parser = argparse.ArgumentParser(description="Run the frozen historical weekly statistical and scoring replay")
    parser.add_argument("--bundle", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    print(json.dumps(run(args.bundle.resolve(), args.run_dir.resolve())))


if __name__ == "__main__":
    main()
