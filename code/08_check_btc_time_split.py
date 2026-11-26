"""Check chronological splits and TRAIN-only standardization independently.

AI-assisted code; student review pending. Uses existing local development data.
No prediction model, backtest, validation/test distribution or return evaluation.
"""

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import statistics
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FEATURES = ["return_oc", "range_pct", "close_location", "momentum_3d",
            "volatility_5d", "volume_surprise_5d"]
LABEL = "label_next_oc"
TIMES = ["feature_period_end_utc", "label_date", "label_period_end_utc"]
NAMES = ["train", "validation", "test"]
ATOL, RTOL = 1e-12, 1e-10
DAY = timedelta(days=1)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        return reader.fieldnames, list(reader)


def utc(value):
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() != timedelta(0):
        raise ValueError(f"Expected UTC timestamp, received {value!r}")
    return stamp


def midnight(value):
    return datetime.combine(date.fromisoformat(value), datetime.min.time(), timezone.utc)


def number(value):
    return float(value) if value not in (None, "") else math.nan


def matches(actual, expected):
    return math.isfinite(actual) and math.isfinite(expected) and abs(actual - expected) <= ATOL + RTOL * abs(expected)


def independent_membership(source, config):
    """Use calendar/time comparisons and raw finite values, not saved flags."""
    blocks = [(block["name"], midnight(block["start"]), midnight(block["end_exclusive"]))
              for block in config["blocks"]]
    if [name for name, _, _ in blocks] != NAMES:
        raise ValueError("Blocks must be train, validation, test in chronological order")
    if any(start >= end for _, start, end in blocks) or any(blocks[i][2] > blocks[i + 1][1] for i in range(2)):
        raise ValueError("Empty or overlapping time blocks")
    dev_start = midnight(config["development_only_start"])
    dev_end = midnight(config["development_only_end_exclusive"])
    if dev_start >= dev_end:
        raise ValueError("Empty development-only interval")
    selected = {name: [] for name in NAMES}
    ledger, previous = [], None
    for row in source:
        stamp = utc(row["date"])
        if stamp != stamp.replace(hour=0, minute=0, second=0, microsecond=0):
            raise ValueError("Feature date must be UTC midnight")
        if previous is not None and stamp != previous + DAY:
            raise ValueError("Source must have consecutive, unique, ordered daily rows")
        previous = stamp
        for field, offset in zip(TIMES, (1, 1, 2)):
            if utc(row[field]) != stamp + offset * DAY:
                raise ValueError(f"Incorrect source time bound on {stamp.date()}: {field}")
        values = [number(row[name]) for name in FEATURES + [LABEL]]
        if any(math.isinf(value) for value in values):
            raise ValueError("Infinite source feature/label; repair upstream rather than excluding it")
        candidate, boundary = "outside_blocks", None
        for name, start, end in blocks:
            if start <= stamp < end:
                candidate, boundary = name, end
                break
        if dev_start <= stamp < dev_end:
            candidate, reason = "development_only", "development_only_period"
        elif candidate == "outside_blocks":
            reason = "outside_blocks"
        elif not all(math.isfinite(value) for value in values[:6]):
            reason = "missing_features"
        elif not math.isfinite(values[6]):
            reason = "missing_label"
        elif utc(row["label_period_end_utc"]) > boundary:
            reason = "label_crosses_boundary"
        else:
            reason = ""
            selected[candidate].append(row)
        ledger.append({"date": stamp, "candidate_split": candidate,
                       "assigned_split": "excluded" if reason else candidate,
                       "exclusion_reason": reason, "label_date": utc(row["label_date"]),
                       "label_period_end_utc": utc(row["label_period_end_utc"])})
    return selected, ledger


def artificial_checks(source_path, config):
    """Perturb copies only, using producer helpers to test information isolation."""
    import numpy as np
    import pandas as pd

    spec = importlib.util.spec_from_file_location("btc_split_engine_check", ROOT / "07_split_scale_btc.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    source = pd.read_csv(source_path)
    baseline_splits, _ = engine.split_frame(source.copy(), config)
    train = baseline_splits["train"]
    baseline = engine.fit_scaler(train)
    transformed = engine.transform(train, baseline)
    stamps = pd.to_datetime(source["date"], utc=True)
    future = pd.Series(False, index=source.index)
    for block in config["blocks"][1:]:
        future |= stamps.ge(pd.Timestamp(block["start"], tz="UTC")) & stamps.lt(pd.Timestamp(block["end_exclusive"], tz="UTC"))
    future |= stamps.ge(pd.Timestamp(config["development_only_start"], tz="UTC")) & stamps.lt(pd.Timestamp(config["development_only_end_exclusive"], tz="UTC"))
    changed = source.copy()
    for column in FEATURES + [LABEL]:
        mask = future & changed[column].notna()
        changed.loc[mask, column] = changed.loc[mask, column] * 1e6 + 12345.0
    changed_splits, _ = engine.split_frame(changed, config)
    after = engine.fit_scaler(changed_splits["train"])
    if after != baseline:
        raise ValueError("Non-training changes affected the fitted scaler")
    np.testing.assert_allclose(transformed[FEATURES], engine.transform(changed_splits["train"], after)[FEATURES],
                               rtol=RTOL, atol=ATOL)
    changed_y = train.copy()
    changed_y[LABEL] += 100000.0
    if engine.fit_scaler(changed_y) != baseline:
        raise ValueError("Training targets affected the feature scaler")
    np.testing.assert_allclose(transformed[FEATURES], engine.transform(changed_y, baseline)[FEATURES],
                               rtol=RTOL, atol=ATOL)
    constant_train = train.copy()
    constant_train[FEATURES[0]] = 7.0
    constant_scaler = engine.fit_scaler(constant_train)
    constant_output = engine.transform(constant_train, constant_scaler)
    if (constant_scaler["std"][FEATURES[0]] != 0 or constant_scaler["scale"][FEATURES[0]] != 1
            or FEATURES[0] not in constant_scaler["constant_features"]
            or not np.isfinite(constant_output[FEATURES].to_numpy()).all()
            or not constant_output[FEATURES[0]].eq(0).all()):
        raise ValueError("Constant training feature did not use scale=1 with finite zero outputs")
    return {"nontraining_perturbation_passed": True, "training_target_perturbation_passed": True,
            "constant_feature_fallback_passed": True,
            "type": "Artificial in-memory perturbations; no saved data modified"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="configs/btc_time_split_v1.json")
    args = parser.parse_args(argv)
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = ROOT / config_path
    config = json.loads(config_path.read_text(encoding="utf-8"))
    split_id, stem = config["split_id"], config["source_stem"]
    if any(not value or Path(value).name != value or value in {".", ".."} for value in (split_id, stem)):
        raise ValueError("split_id and source_stem must be simple file names")
    report_folder = ROOT / "reports" / "splits"
    report_folder.mkdir(parents=True, exist_ok=True)
    receipt_path = report_folder / f"{split_id}-checks.json"
    receipt_path.unlink(missing_ok=True)
    source_path = ROOT / "data" / "features" / f"{stem}-features.csv"
    summary_path = report_folder / f"{split_id}-summary.json"
    producer_path = ROOT / "07_split_scale_btc.py"
    output_folder = ROOT / "data" / "splits" / split_id
    result = {"status": "FAILED", "split_id": split_id, "checked_source_rows": 0,
              "scaled_value_comparisons": 0, "unchanged_target_comparisons": 0,
              "tolerance": {"atol": ATOL, "rtol": RTOL},
              "evidence": "Saved historical outputs checked independently; separate artificial perturbations use memory copies.",
              "use": "Implementation checks only; no model, backtest, validation/test distribution or return evaluation.",
              "code_assistance": "AI-assisted; student review pending"}
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        hashes = {"config_sha256": sha(config_path), "source_sha256": sha(source_path),
                  "producer_sha256": sha(producer_path)}
        result.update(hashes, summary_sha256=sha(summary_path), checker_sha256=sha(Path(__file__)))
        if summary.get("status") != "COMPLETE":
            raise ValueError("Split production has not completed successfully")
        for key, value in hashes.items():
            if summary.get(key) != value:
                raise ValueError(f"Current input/code disagrees with split summary: {key}")
        if config.get("feature_columns") != FEATURES or config.get("label_column") != LABEL:
            raise ValueError("This checker expects the six reviewed features and label_next_oc")
        artifacts = summary["artifacts_sha256"]
        expected_paths = [output_folder / f"{name}.csv" for name in NAMES]
        expected_paths += [output_folder / "scaler.json", output_folder / "split_membership.csv"]
        required_keys = {path.relative_to(ROOT).as_posix() for path in expected_paths}
        if not required_keys.issubset(artifacts):
            raise ValueError("Summary does not bind every expected split/scaler/membership artifact")
        for relative, expected_hash in artifacts.items():
            path = ROOT / relative
            if Path(relative).is_absolute() or not path.resolve().is_relative_to(ROOT.resolve()) or sha(path) != expected_hash:
                raise ValueError(f"Artifact hash/path disagreement: {relative}")
        result["artifacts_sha256"] = artifacts
        _, source = read_csv(source_path)
        selected, expected_ledger = independent_membership(source, config)
        ledger_columns, actual_ledger = read_csv(output_folder / "split_membership.csv")
        if ledger_columns != ["date", "candidate_split", "assigned_split", "exclusion_reason", "label_date", "label_period_end_utc"] or len(actual_ledger) != len(expected_ledger):
            raise ValueError("Membership ledger schema or row count differs")
        for actual, expected in zip(actual_ledger, expected_ledger):
            for field, value in expected.items():
                observed = utc(actual[field]) if isinstance(value, datetime) else actual[field]
                if observed != value:
                    raise ValueError(f"Membership differs on {expected['date'].date()}: {field}")
        counts = {name: len(rows) for name, rows in selected.items()}
        if summary.get("counts") != counts or counts["train"] < 2:
            raise ValueError("Reported split counts differ or training has fewer than two rows")
        scaler = json.loads((output_folder / "scaler.json").read_text())
        if (scaler.get("feature_columns") != FEATURES or scaler.get("fit_split") != "train"
                or scaler.get("ddof") != 0 or scaler.get("fit_rows") != counts["train"]):
            raise ValueError("Scaler fit metadata disagrees with training rows")
        means, stds, scales = {}, {}, {}
        for feature in FEATURES:
            values = [number(row[feature]) for row in selected["train"]]
            means[feature] = math.fsum(values) / len(values)
            stds[feature] = statistics.pstdev(values)
            scales[feature] = stds[feature] if stds[feature] > 0 else 1.0
            for field, expected in (("mean", means[feature]), ("std", stds[feature]), ("scale", scales[feature])):
                if not matches(float(scaler[field][feature]), expected):
                    raise ValueError(f"Independent TRAIN-only scaler differs: {feature} / {field}")
        constants = [feature for feature in FEATURES if stds[feature] == 0]
        if scaler.get("constant_features") != constants:
            raise ValueError("Constant-feature list disagrees with training data")
        for key, row in (("train_first_date", selected["train"][0]), ("train_last_date", selected["train"][-1])):
            if str(scaler.get(key))[:10] != utc(row["date"]).date().isoformat():
                raise ValueError(f"Scaler fit interval disagrees: {key}")
        diagnostics = {}
        expected_columns = ["date"] + FEATURES + [LABEL] + TIMES
        for name in NAMES:
            columns, rows = read_csv(output_folder / f"{name}.csv")
            if columns != expected_columns or len(rows) != counts[name]:
                raise ValueError(f"Unexpected split schema or row count: {name}")
            for actual, original in zip(rows, selected[name]):
                for field in ["date"] + TIMES:
                    if utc(actual[field]) != utc(original[field]):
                        raise ValueError(f"Date order or label metadata changed in {name}: {field}")
                if not matches(number(actual[LABEL]), number(original[LABEL])):
                    raise ValueError(f"Target changed in {name}")
                result["unchanged_target_comparisons"] += 1
                for feature in FEATURES:
                    expected = (number(original[feature]) - means[feature]) / scales[feature]
                    if not matches(number(actual[feature]), expected):
                        raise ValueError(f"Standardized value differs in {name}: {original['date']} / {feature}")
                    result["scaled_value_comparisons"] += 1
            if name == "train":
                for feature in FEATURES:
                    values = [number(row[feature]) for row in rows]
                    mean, std = math.fsum(values) / len(values), statistics.pstdev(values)
                    expected_std = 0.0 if feature in constants else 1.0
                    if abs(mean) > 1e-10 or abs(std - expected_std) > 1e-10:
                        raise ValueError(f"TRAIN standardized moments fail: {feature}")
                    diagnostics[feature] = {"mean": mean, "population_std": std}
        result.update(checked_source_rows=len(source), counts=counts,
                      exclusion_counts=dict(Counter(row["exclusion_reason"] for row in expected_ledger if row["exclusion_reason"])),
                      train_diagnostics=diagnostics, constant_features=constants,
                      membership_and_label_boundaries_passed=True, targets_and_metadata_unchanged=True,
                      artificial_checks=artificial_checks(source_path, config))
        if (sha(config_path) != hashes["config_sha256"] or sha(source_path) != hashes["source_sha256"]
                or sha(producer_path) != hashes["producer_sha256"] or sha(summary_path) != result["summary_sha256"]
                or any(sha(ROOT / path) != expected for path, expected in artifacts.items())):
            raise ValueError("An input/code/output changed during the checks")
        result["status"] = "PASS"
    except Exception as error:
        result["error"] = f"{type(error).__name__}: {error}"
    result["checked_at_utc"] = datetime.now(timezone.utc).isoformat()
    receipt_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if result["status"] == "PASS":
        print("ALL SPLIT CHECKS PASSED")
        print("Rows: " + ", ".join(f"{name}={result['counts'][name]}" for name in NAMES))
        print("TRAIN moments, TRAIN-only fit, boundary exclusion and artificial isolation checks passed.")
        print("No validation/test distribution, prediction model or strategy-return evaluation.")
        return 0
    print(f"SPLIT CHECKS FAILED: {result.get('error')}\nInspect: {receipt_path}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
