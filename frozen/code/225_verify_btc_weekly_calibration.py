# Reconstruct and verify weekly forecast calibration from pinned development inputs.
import argparse
import csv
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import io
import json
from pathlib import Path
import platform

import numpy as np


STUDENT = Path(__file__).resolve().parent
PROJECT = STUDENT.parent
DEVELOPMENT = PROJECT.parent / "work/btc_weekly_development_20261208"
SOURCE_PINS = {
    "base": (DEVELOPMENT / "base.json", "2cd11ea0b28cf495044f87cf06fe0ba8ff7e1c825e6975c6161c70eddb7f5b78"),
    "weekly": (DEVELOPMENT / "weekly.csv", "115d045bd83169878b0fcaa32700452c2cb9fc43584a26f9bd2db471ab5ea7be"),
    "baseline": (STUDENT / "btc_weekly_baselines.py", "23868c35f6fc3787de91dc6a88e0da9400a3c34f9140dcbd6d368b55f860dbed"),
    "helper": (STUDENT / "btc_validation_kalman.py", "3f0431dc0cc43cc435d992251295fb3ea5c1e822da0a100369ed19e6d628c168"),
    "kernel": (PROJECT / "src/user_kalman_kernel.py", "0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf"),
}
FEATURES = ("momentum_7d", "volatility_7d", "volume_surprise_7d")
WEEK = timedelta(days=7)
FIRST_VALIDATION = datetime(2023, 1, 2, tzinfo=UTC)
FIRST_CUTOFF = FIRST_VALIDATION - timedelta(minutes=5)
CHECKPOINT_CUTOFF = datetime(2025, 1, 5, 23, 55, tzinfo=UTC)
FIRST_TARGET = date(2018, 1, 22)
LAST_TARGET = date(2024, 12, 23)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii") + b"\n"


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def read_sources():
    result = {}
    receipts = {}
    for name, (path, expected) in SOURCE_PINS.items():
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Source must be the explicit local development path: {name}")
        raw = path.read_bytes()
        if path.suffix == ".py" and raw.startswith(b"# "):
            raw = raw.partition(b"\n")[2]
        actual = sha256(raw).hexdigest()
        if actual != expected:
            raise ValueError(f"Pinned development source changed before interpretation: {name}")
        result[name] = raw
        receipts[name] = {"path": str(path), "sha256": actual, "bytes": len(raw)}
    return result, receipts


def parse_stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must be timezone aware")
    return parsed.astimezone(UTC)


def same_numbers(actual, expected, label):
    left = np.asarray(actual, dtype=np.float64)
    right = np.asarray(expected, dtype=np.float64)
    if left.shape != right.shape or not np.isfinite(left).all() or not np.isfinite(right).all():
        raise ValueError(f"Invalid numeric shape or value: {label}")
    if not np.allclose(left, right, rtol=1e-11, atol=1e-13):
        raise ValueError(f"Numeric reconstruction differs: {label}")
    return float(np.max(np.abs(left - right))) if left.size else 0.0


def build():
    raw, sources = read_sources()
    base = json.loads(raw["base"], object_pairs_hook=unique_fields)
    if base["weekly_input_sha256"] != SOURCE_PINS["weekly"][1]:
        raise ValueError("Base does not bind the pinned development CSV")
    if base["code_sha256"]["btc_weekly_baselines.py"] != SOURCE_PINS["baseline"][1]:
        raise ValueError("Base does not bind the original baseline implementation")
    exported = {"__name__": "btc_calibration_pinned_helper", "__file__": str(SOURCE_PINS["helper"][0])}
    exec(compile(raw["helper"], str(SOURCE_PINS["helper"][0]), "exec"), exported)
    checked_design = exported["checked_design"]
    training_state = exported["training_state"]
    predict_state, measurement_update = exported["load_kernel"](SOURCE_PINS["kernel"][0])
    parsed = list(csv.DictReader(io.StringIO(raw["weekly"].decode("utf-8")), strict=True))
    if len(parsed) != 362:
        raise ValueError("Expected exactly 362 development-only weekly rows")
    rows = []
    for index, record in enumerate(parsed):
        target_day = date.fromisoformat(record["target_week_start_utc"])
        if target_day != FIRST_TARGET + index * WEEK or target_day > LAST_TARGET:
            raise ValueError("Input does not match the pinned consecutive pre-2025 target calendar")
        origin = datetime.combine(target_day, datetime.min.time(), UTC)
        issuance = parse_stamp(record["issued_at_utc"])
        available = parse_stamp(record["label_available_after_utc"])
        if issuance != origin - timedelta(minutes=5) or available != origin + WEEK:
            raise ValueError("Development issuance or label clock differs from the original weekly rule")
        vector = [float(record[name]) for name in FEATURES]
        target = float(record["realized_return"])
        if not np.isfinite([*vector, target]).all() or target < -1:
            raise ValueError("Development input contains invalid numeric data")
        rows.append({"week": target_day.isoformat(), "issuance": issuance,
                     "available": available, "raw_features": vector, "target": target})
    calibration = [row for row in rows if row["available"] < FIRST_CUTOFF]
    if len(calibration) != 257 or calibration[-1]["week"] != "2022-12-19":
        raise ValueError("The initial 257-week calibration boundary changed")
    meta = base["metadata"]
    if (meta["feature_names"] != list(FEATURES) or meta["feature_precision_decimal_places"] != 8
            or meta["scaler_variance_ddof"] != 0 or meta["robust_update"] is not False
            or meta["process_to_observation_ratio_per_week"] != 0.0125):
        raise ValueError("The pinned development method specification changed")
    train_raw = np.asarray([row["raw_features"] for row in calibration], dtype=np.float64)
    mean, scale = train_raw.mean(axis=0), train_raw.std(axis=0, ddof=0)
    same_numbers(mean, meta["scaler_mean"], "initial scaler mean")
    same_numbers(scale, meta["scaler_scale"], "initial scaler scale")
    if (scale <= 0).any():
        raise ValueError("Invalid initial feature scale")
    for row in rows:
        row["features"] = [round(float(value), 8) for value in
                           (np.asarray(row["raw_features"], dtype=np.float64) - mean) / scale]
    source_by_week = {row["week"]: row for row in rows}
    train_design, train_y = checked_design([row["features"] for row in calibration],
                                         [row["target"] for row in calibration], "initial weekly calibration")
    fixed_beta, _, _, _ = np.linalg.lstsq(train_design, train_y, rcond=None)
    same_numbers(fixed_beta, meta["initial_coefficients"], "initial fixed coefficients")
    beta, covariance, observation_variance = training_state(train_design, train_y, fixed_beta)
    same_numbers(covariance, meta["initial_covariance"], "initial covariance")
    same_numbers(observation_variance, meta["observation_variance"], "initial observation variance")
    process_variance = observation_variance * 0.0125
    same_numbers(process_variance, meta["process_variance_per_utc_week"], "weekly process variance")
    fixed_mean = float(train_y.mean())
    same_numbers(fixed_mean, meta["training_mean"], "fixed training mean")
    if len(base["training_rows"]) != 257 or len(base["validation_rows"]) != 104:
        raise ValueError("Original train/validation row counts differ")
    for recorded in base["training_rows"] + base["validation_rows"]:
        source = source_by_week[recorded["target_week_start_utc"]]
        if (recorded["features"] != source["features"] or recorded["realized_return"] != source["target"]
                or parse_stamp(recorded["issued_at_utc"]) != source["issuance"]
                or parse_stamp(recorded["label_available_after_utc"]) != source["available"]):
            raise ValueError("Original common input row differs from reconstructed development source")
    pending = rows[257:]
    cursor = 0
    state_origin = calibration[-1]["issuance"]
    running_sum = float(train_y.sum())
    running_count = 257
    applied = []

    def assimilate(cutoff):
        nonlocal beta, covariance, cursor, state_origin, running_sum, running_count
        newly = []
        while cursor < len(pending) and pending[cursor]["available"] < cutoff:
            observation = pending[cursor]
            elapsed = (observation["issuance"] - state_origin) / WEEK
            if elapsed < 0 or elapsed != int(elapsed):
                raise ValueError("State origin did not advance by whole UTC weeks")
            prior_beta, prior_covariance = predict_state(beta, covariance, process_variance * elapsed)
            design, y = checked_design([observation["features"]], [observation["target"]], "mature weekly update")
            beta, covariance = measurement_update(prior_beta, prior_covariance, design, y,
                                                   observation_variance, robust_update=False)
            if not np.isfinite(beta).all() or not np.isfinite(covariance).all():
                raise ValueError("Nonfinite checkpoint state")
            state_origin = observation["issuance"]
            running_sum += observation["target"]
            running_count += 1
            cursor += 1
            newly.append(observation["week"])
            applied.append(observation["week"])
        return newly

    differences = {name: 0.0 for name in ("zero", "training_mean", "expanding_mean", "fixed_ols", "online_kalman")}
    for index, recorded in enumerate(base["validation_rows"]):
        expected_week = (FIRST_VALIDATION + index * WEEK).date().isoformat()
        if recorded["target_week_start_utc"] != expected_week:
            raise ValueError("Original validation calendar is not the exact 104-week sequence")
        row = source_by_week[expected_week]
        newly = assimilate(row["issuance"])
        elapsed = (row["issuance"] - state_origin) / WEEK
        projected_beta, _ = predict_state(beta, covariance, process_variance * elapsed)
        design = np.asarray([1.0, *row["features"]], dtype=np.float64)
        predictions = {"zero": 0.0, "training_mean": fixed_mean,
                       "expanding_mean": float(running_sum / running_count),
                       "fixed_ols": float(design @ fixed_beta), "online_kalman": float(design @ projected_beta)}
        for method, prediction in predictions.items():
            differences[method] = max(differences[method], same_numbers(prediction, recorded["predictions"][method],
                                                                       f"{method} at {expected_week}"))
        maximum_label = pending[cursor - 1]["available"] if cursor else calibration[-1]["available"]
        audit = {"online_assimilated_rows": cursor, "newly_assimilated_target_weeks": newly,
                 "max_assimilated_label_available_after_utc": maximum_label.isoformat(),
                 "posterior_feature_origin_utc": state_origin.isoformat(),
                 "forecast_elapsed_utc_weeks": float(elapsed), "expanding_mean_rows": running_count}
        if audit != recorded["kalman_availability_audit"]:
            raise ValueError(f"Availability audit reconstruction differs at {expected_week}")
    validation_terminal_audit = dict(audit)
    newly = assimilate(CHECKPOINT_CUTOFF)
    if newly != ["2024-12-16", "2024-12-23"] or cursor != 105 or running_count != 362:
        raise ValueError("Unexpected development-only checkpoint handoff")
    if state_origin != datetime(2024, 12, 22, 23, 55, tzinfo=UTC):
        raise ValueError("Unexpected terminal posterior feature origin")
    if not np.allclose(covariance, covariance.T, rtol=0, atol=1e-12) or np.linalg.eigvalsh(covariance).min() <= 0:
        raise ValueError("Posterior covariance must remain symmetric positive definite")
    checkpoint = {
        "schema": "btc_weekly_original_calibration_checkpoint_v1",
        "purpose": "Reproduce development state and preserve original calibration; no holdout forecast or score",
        "availability_cutoff_utc": CHECKPOINT_CUTOFF.isoformat(),
        "feature_names": list(FEATURES), "feature_rounding_decimal_places": 8,
        "fixed_calibration": {
            "training_rows": 257, "first_target_week_start_utc": calibration[0]["week"],
            "last_target_week_start_utc": calibration[-1]["week"],
            "scaler_mean": meta["scaler_mean"], "scaler_scale": meta["scaler_scale"], "scaler_variance_ddof": 0,
            "fixed_ols_coefficients": meta["initial_coefficients"],
            "training_mean": meta["training_mean"], "initial_covariance": meta["initial_covariance"],
            "initial_state_feature_origin_utc": meta["initial_state_feature_origin_utc"],
            "observation_variance": meta["observation_variance"],
            "process_variance_per_utc_week": meta["process_variance_per_utc_week"],
            "process_to_observation_ratio_per_week": 0.0125, "robust_update": False,
        },
        "online_posterior": {
            "coefficients": beta.tolist(), "covariance": covariance.tolist(),
            "state_feature_origin_utc": state_origin.isoformat(),
            "last_assimilated_target_week_start_utc": pending[cursor - 1]["week"],
            "last_assimilated_label_available_after_utc": pending[cursor - 1]["available"].isoformat(),
            "online_assimilated_rows": cursor, "total_mature_observations": running_count,
            "expanding_return_sum": running_sum, "expanding_observation_count": running_count,
            "assimilated_target_weeks_sha256": sha256(canonical(applied)).hexdigest(),
            "covariance_time_basis": "Posterior at the last assimilated feature origin; not propagated to checkpoint cutoff",
        },
        "next_calendar_target": {
            "target_week_start_utc": "2024-12-30", "label_available_after_utc": "2025-01-06T00:00:00+00:00",
            "present_in_sources": False, "admissible_at_checkpoint_cutoff": False,
        },
        "source_receipts": sources,
        "limits": ["Historical bar boundaries are availability proxies, not receipt-time evidence",
                   "No reserved outcome file or 2024-12-30 straddling weekly target was read",
                   "No evaluation cohort, LLM condition, or newly generated holdout forecast is selected by this checkpoint",
                   "Future updates require strictly mature labels and the same frozen original feature scale"],
    }
    verification = {
        "schema": "btc_weekly_calibration_replay_verification_v1",
        "development_training_rows": 257, "development_validation_rows": 104,
        "verified_common_input_rows": 361, "verified_method_forecasts": 520,
        "availability_audits_matched": 104,
        "maximum_absolute_prediction_difference": differences,
        "numerical_comparison_tolerance": {"relative": 1e-11, "absolute": 1e-13},
        "last_original_validation_audit": validation_terminal_audit,
        "additional_development_labels_assimilated": newly,
        "checkpoint_online_assimilated_rows": cursor,
        "checkpoint_total_mature_rows": running_count,
        "source_reads": [entry["path"] for entry in sources.values()],
        "reserved_market_rows_read": 0, "holdout_predictions_generated": 0,
        "new_error_metrics_or_strategy_results": 0,
    }
    return checkpoint, verification


def main():
    parser = argparse.ArgumentParser(description="Verify original BTC weekly calibration from pinned development files only")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    checkpoint, verification = build()
    products = {"checkpoint.json": canonical(checkpoint), "replay_verification.json": canonical(verification)}
    code_hash = sha256(Path(__file__).read_bytes()).hexdigest()
    if args.verify:
        completion = json.loads((args.output / "completion.json").read_bytes(), object_pairs_hook=unique_fields)
        if completion["runner_sha256"] != code_hash:
            raise ValueError("Verification runner no longer matches the receipt")
        for name, expected in products.items():
            actual = (args.output / name).read_bytes()
            if actual != expected or sha256(actual).hexdigest() != completion["files_sha256"][name]:
                raise ValueError(f"Checkpoint replay differs: {name}")
        print(json.dumps({"verified": True, "development_validation_rows": 104,
                          "holdout_predictions_generated": 0, "output": str(args.output)}))
        return
    args.output.mkdir(parents=True, exist_ok=False)
    for name, payload in products.items():
        with (args.output / name).open("xb") as stream:
            stream.write(payload)
    completion = {
        "completed_at_utc": datetime.now(UTC).isoformat(),
        "stage": "Development-only original calibration replay and pre-holdout checkpoint",
        "runner": str(Path(__file__).resolve()), "runner_sha256": code_hash,
        "files_sha256": {name: sha256(payload).hexdigest() for name, payload in products.items()},
        "source_receipts": checkpoint["source_receipts"],
        "runtime": {"python": platform.python_version(), "numpy": np.__version__},
        "development_forecasts_reproduced": 520, "development_availability_audits_verified": 104,
        "additional_mature_development_labels": ["2024-12-16", "2024-12-23"],
        "checkpoint_total_mature_observations": 362,
        "reserved_market_rows_read": 0, "new_holdout_forecasts": 0,
        "formal_scores": 0, "paid_apis": 0, "brokerage_orders": 0,
    }
    with (args.output / "completion.json").open("xb") as stream:
        stream.write(canonical(completion))
    print(json.dumps({"created": str(args.output), "reproduced_forecasts": 520,
                      "maximum_absolute_prediction_difference": verification["maximum_absolute_prediction_difference"]}))


if __name__ == "__main__":
    main()
