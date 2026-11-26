"""Independent feature checks; AI-assisted code, student review pending.

Real historical Binance Vision bars are checked separately from artificial,
in-memory future-data perturbations. Neither check measures strategy performance.
"""

import argparse
import calendar
import csv
import hashlib
import importlib.util
import json
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FEATURES = ["return_oc", "range_pct", "close_location", "momentum_3d",
            "volatility_5d", "volume_surprise_5d"]
LABEL = "label_next_oc"
DAY = timedelta(days=1)
ATOL, RTOL = 1e-12, 1e-10


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def utc(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() != timedelta(0):
        raise ValueError(f"Expected a UTC timestamp: {value}")
    return stamp


def day_key(value):
    return date.fromisoformat(value) if len(value) == 10 else utc(value).date()


def number(value):
    return float(value) if value not in ("", None) else math.nan


def close_enough(actual, expected):
    # NumPy isclose's asymmetric tolerance, with equal_nan=True.
    if math.isnan(actual) or math.isnan(expected):
        return math.isnan(actual) and math.isnan(expected)
    return math.isfinite(actual) and math.isfinite(expected) and abs(actual - expected) <= ATOL + RTOL * abs(expected)


def flag(value):
    if value not in {"True", "False"}:
        raise ValueError(f"Expected a boolean flag, received {value!r}")
    return value == "True"


def reference(by_date, current):
    """Recompute by explicit calendar keys and Decimal arithmetic; no shifts."""
    def item(day, column):
        row = by_date.get(day)
        return Decimal(row[column]) if row is not None else None

    def ratio(numerator, denominator):
        return float(numerator / denominator - 1) if numerator is not None and denominator else math.nan

    with localcontext() as context:
        context.prec = 40
        o, h, low, c, v = [item(current, name) for name in ("open", "high", "low", "close", "volume_btc")]
        result = {name: math.nan for name in FEATURES + [LABEL]}
        if o is not None:
            result["return_oc"] = ratio(c, o)
            result["range_pct"] = float((h - low) / o)
            result["close_location"] = 0.0 if h == low else float((2 * c - h - low) / (h - low))
        result["momentum_3d"] = ratio(c, item(current - 3 * DAY, "close"))
        closes = [item(current - offset * DAY, "close") for offset in range(5, -1, -1)]
        if all(value is not None for value in closes):
            returns = [closes[i] / closes[i - 1] - 1 for i in range(1, 6)]
            mean = sum(returns) / Decimal(5)
            result["volatility_5d"] = float((sum((value - mean) ** 2 for value in returns) / Decimal(4)).sqrt())
        volumes = [item(current - offset * DAY, "volume_btc") for offset in range(1, 6)]
        if all(value is not None for value in volumes):
            result["volume_surprise_5d"] = ratio(v, sum(volumes) / Decimal(5))
        result[LABEL] = ratio(item(current + DAY, "close"), item(current + DAY, "open"))
        return result


def causality_checks(clean, calendar_days):
    """Only this separate check calls the producer's feature engine."""
    import numpy as np
    import pandas as pd

    spec = importlib.util.spec_from_file_location("btc_feature_engine_check", ROOT / "02_make_features.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    source = pd.read_csv(clean)
    cut = date(2024, 12, 31)
    if not calendar_days[0] < cut < calendar_days[-1]:
        cut = calendar_days[len(calendar_days) // 2]
    mask = pd.to_datetime(source["date"]).dt.date <= cut
    full = engine.build_table(source)
    truncated = engine.build_table(source.loc[mask].copy())
    perturbed = source.copy()
    perturbed.loc[~mask, ["open", "high", "low", "close"]] *= 1.37
    perturbed.loc[~mask, "volume_btc"] *= 2.3
    changed = engine.build_table(perturbed)
    prefix = full.index.date <= cut
    earlier = full.index.date < cut
    for alternative in (truncated, changed):
        np.testing.assert_allclose(full.loc[prefix, FEATURES], alternative.reindex(full.index[prefix])[FEATURES],
                                   rtol=RTOL, atol=ATOL, equal_nan=True)
        np.testing.assert_allclose(full.loc[earlier, LABEL], alternative.reindex(full.index[earlier])[LABEL],
                                   rtol=RTOL, atol=ATOL, equal_nan=True)
    if not pd.isna(truncated.iloc[-1][LABEL]):
        raise ValueError("The truncated final row must have an unobserved next-day label")
    return {"cut_date": cut.isoformat(), "prefix_days": int(prefix.sum()),
            "feature_comparisons": int(prefix.sum()) * 6 * 2,
            "prior_cut_label_comparisons": int(earlier.sum()) * 2,
            "truncation_passed": True, "future_perturbation_passed": True,
            "type": "artificial in-memory causality checks; original files unchanged"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-month", default="2018-01")
    parser.add_argument("--end-month", default="2026-10")
    args = parser.parse_args(argv)
    try:
        start = datetime.strptime(args.start_month, "%Y-%m").date()
        last = datetime.strptime(args.end_month, "%Y-%m").date()
        if start.strftime("%Y-%m") != args.start_month or last.strftime("%Y-%m") != args.end_month or start > last:
            raise ValueError("Use an ordered YYYY-MM month range")
        end = last.replace(day=calendar.monthrange(last.year, last.month)[1])
    except ValueError as error:
        parser.error(str(error))
    days = [start + offset * DAY for offset in range((end - start).days + 1)]
    stem = f"BTCUSDT-1d-{args.start_month}_{args.end_month}"
    folder = ROOT / "reports" / "features"
    folder.mkdir(parents=True, exist_ok=True)
    receipt_path = folder / f"{stem}-feature-checks.json"
    boundary_path = folder / f"{stem}-boundary-checks.csv"
    receipt_path.unlink(missing_ok=True)  # No old PASS remains while checks run.
    boundary_path.unlink(missing_ok=True)
    paths = {
        "clean": ROOT / "data" / "clean" / f"{stem}.csv",
        "quality_report": ROOT / "reports" / "quality" / f"{stem}-quality.json",
        "feature_engine": ROOT / "02_make_features.py", "producer": ROOT / "05_make_btc_history_features.py",
        "full": ROOT / "data" / "features" / f"{stem}-features.csv",
        "paired": ROOT / "data" / "features" / f"{stem}-complete-pairs.csv",
        "feature_report": folder / f"{stem}-features.json",
    }
    result = {"status": "FAILED", "start_month": args.start_month, "end_month": args.end_month,
              "checked_rows": 0, "numeric_comparisons": 0, "month_boundaries": 0,
              "tolerance": {"atol": ATOL, "rtol": RTOL, "equal_nan": True},
              "evidence": "Saved real historical data and outputs; causality perturbations are artificial and in memory only.",
              "use": "Data-processing checks only; no model, backtest, strategy-return or prospective result.",
              "code_assistance": "AI-assisted; student review pending"}
    try:
        hashes = {name + "_sha256": sha(path) for name, path in paths.items()}
        result.update(hashes, checker_sha256=sha(Path(__file__)))
        report = json.loads(paths["feature_report"].read_text())
        quality = json.loads(paths["quality_report"].read_text())
        if report.get("status") != "COMPLETE" or quality.get("status") not in {"PASS", "PASS_WITH_FLAGS"}:
            raise ValueError("Feature production or source quality check has not completed successfully")
        for key, expected in (("start_month", args.start_month), ("end_month", args.end_month),
                              ("feature_columns", FEATURES), ("label_column", LABEL)):
            if report.get(key) != expected:
                raise ValueError(f"Feature report disagrees: {key}")
        for name in ("clean", "quality_report", "feature_engine", "producer", "full", "paired"):
            if report.get(name + "_sha256") != hashes[name + "_sha256"]:
                raise ValueError(f"File changed since feature production: {name}")
        if quality.get("clean_sha256") != hashes["clean_sha256"]:
            raise ValueError("Clean data changed since the quality check")
        source, full, paired = [read_csv(paths[name]) for name in ("clean", "full", "paired")]
        if [day_key(row["date"]) for row in source] != days or [day_key(row["date"]) for row in full] != days:
            raise ValueError("Source and full-feature dates must each equal the complete ordered UTC calendar")
        by_date = {day_key(row["date"]): row for row in source}
        actual_by_date = {day_key(row["date"]): row for row in full}
        expected_pairs, reference_values = [], {}
        counts = {name: 0 for name in ("bar_present", "features_complete", "label_observed", "paired_complete")}
        time_offsets = {"feature_period_end_utc": 1, "label_date": 1, "label_period_end_utc": 2}
        for day, row in zip(days, full):
            if row["symbol"] != "BTCUSDT" or row["exchange"] != "Binance":
                raise ValueError(f"Unexpected market identifiers on {day}")
            midnight = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
            if utc(row["date"]) != midnight:
                raise ValueError(f"Feature date is not UTC midnight: {day}")
            for field, offset in time_offsets.items():
                if utc(row[field]) != midnight + offset * DAY:
                    raise ValueError(f"Incorrect {field} on {day}")
            expected = reference(by_date, day)
            reference_values[day] = expected
            for name in FEATURES + [LABEL]:
                if not close_enough(number(row[name]), expected[name]):
                    raise ValueError(f"Independent calculation differs on {day}: {name}")
                result["numeric_comparisons"] += 1
            complete = all(math.isfinite(expected[name]) for name in FEATURES)
            observed = math.isfinite(expected[LABEL])
            flags = {"bar_present": day in by_date, "features_complete": complete,
                     "label_observed": observed, "paired_complete": complete and observed}
            for name, expected_flag in flags.items():
                if flag(row[name]) != expected_flag:
                    raise ValueError(f"Incorrect flag on {day}: {name}")
                counts[name] += int(expected_flag)
            if flags["paired_complete"]:
                expected_pairs.append(row)
            result["checked_rows"] += 1
        if len(paired) != len(expected_pairs):
            raise ValueError("Paired-table count does not match the full-table flag filter")
        for actual, expected in zip(paired, expected_pairs):
            if set(actual) != set(expected):
                raise ValueError("Full and paired table schemas differ")
            for field in expected:
                matches = close_enough(number(actual[field]), number(expected[field])) if field in FEATURES + [LABEL] else actual[field] == expected[field]
                if not matches:
                    raise ValueError(f"Paired table differs from its full-table filter: {expected['date']} / {field}")
        result.update(flag_counts=counts, paired_rows=len(paired), paired_table_matches_filter=True)
        report_counts = {
            "calendar_rows": len(days), "missing_source_days": len(days) - counts["bar_present"],
            "rows_with_complete_features": counts["features_complete"],
            "rows_with_observed_label": counts["label_observed"], "complete_pairs": len(paired),
        }
        for name, expected in report_counts.items():
            if report.get(name) != expected:
                raise ValueError(f"Feature report count disagrees with the saved rows: {name}")
        boundaries = []
        for day in days[:-1]:
            following = day + DAY
            if day.month == following.month:
                continue
            next_row = by_date[following]
            label_expected = reference_values[day][LABEL]
            volume_expected = reference_values[following]["volume_surprise_5d"]
            label_actual = number(actual_by_date[day][LABEL])
            volume_actual = number(actual_by_date[following]["volume_surprise_5d"])
            boundaries.append({"feature_date": day.isoformat(), "label_date": following.isoformat(),
                               "next_open": next_row["open"], "next_close": next_row["close"],
                               "label_expected": label_expected, "label_actual": label_actual,
                               "label_matches": close_enough(label_actual, label_expected),
                               "next_day_features_complete": flag(actual_by_date[following]["features_complete"]),
                               "volume_window_start": (following - 5 * DAY).isoformat(),
                               "volume_window_end": day.isoformat(),
                               "next_day_volume_surprise_expected": volume_expected,
                               "next_day_volume_surprise_actual": volume_actual,
                               "volume_matches": close_enough(volume_actual, volume_expected)})
        result["causality"] = causality_checks(paths["clean"], days)
        if any(sha(path) != hashes[name + "_sha256"] for name, path in paths.items()):
            raise ValueError("An input, producer or saved output changed while checks were running")
        fields = list(boundaries[0]) if boundaries else ["feature_date", "label_date", "next_open", "next_close", "label_expected", "label_actual", "label_matches", "next_day_features_complete", "volume_window_start", "volume_window_end", "next_day_volume_surprise_expected", "next_day_volume_surprise_actual", "volume_matches"]
        with boundary_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(boundaries)
        result.update(status="PASS", month_boundaries=len(boundaries), boundary_checks_sha256=sha(boundary_path))
    except Exception as error:
        result["error"] = f"{type(error).__name__}: {error}"
    result["checked_at_utc"] = datetime.now(timezone.utc).isoformat()
    receipt_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if result["status"] == "PASS":
        print(f"ALL CHECKS PASSED: {result['checked_rows']} daily rows; {result['month_boundaries']} month boundaries.")
        print("Independent six-feature and next-day-label checks; artificial causality checks passed. No strategy result.")
        return 0
    print(f"FEATURE CHECKS FAILED: {result.get('error')}\nInspect: {receipt_path}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
