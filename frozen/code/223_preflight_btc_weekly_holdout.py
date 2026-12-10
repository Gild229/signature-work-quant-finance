# Validate the historical evaluation calendar and verify frozen artifact hashes.
import argparse
from datetime import UTC, date, datetime, time, timedelta
from hashlib import file_digest, sha256
import json
from pathlib import Path, PurePosixPath
import re


DAY = timedelta(days=1)
WEEK = timedelta(days=7)
ISSUANCE_LEAD = timedelta(minutes=5)
DISALLOWED_PARTS = {"data", "raw", "work", "output", "outputs", "results", "test", "tests", "secrets"}
AGGREGATE_FILENAMES = {"completion.json", "verification.json", "scope_and_labels.json"}


def unique_object(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate JSON field: {key}")
        fields[key] = value
    return fields


def calendar_date(value):
    if not isinstance(value, str):
        raise ValueError("Expected a date in YYYY-MM-DD format")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"Expected a date in YYYY-MM-DD format: {value}")
    return parsed


def utc_midnight(day):
    return datetime.combine(day, time.min, tzinfo=UTC)


def label_is_mature(available_after, issued_at):
    return available_after < issued_at


def week_row(monday):
    target_start = utc_midnight(monday)
    issued = target_start - ISSUANCE_LEAD
    first_feature = monday - 15 * DAY
    last_feature = monday - 2 * DAY
    return {
        "target_week_start_utc": monday.isoformat(),
        "target_week_end_utc": (monday + 6 * DAY).isoformat(),
        "issued_at_utc": issued.isoformat(),
        "first_feature_bar_date_utc": first_feature.isoformat(),
        "last_feature_bar_date_utc": last_feature.isoformat(),
        "last_feature_bar_end_exclusive_utc": utc_midnight(last_feature + DAY).isoformat(),
        "label_available_after_utc": (target_start + WEEK).isoformat(),
        "immediately_preceding_label_available_after_utc": target_start.isoformat(),
        "immediately_preceding_label_is_mature": label_is_mature(target_start, issued),
    }


def schedule(bounds):
    start = calendar_date(bounds["start_utc"])
    end = calendar_date(bounds["end_utc"])
    first_monday = start + timedelta(days=(-start.weekday()) % 7)
    complete = (end - first_monday + DAY) // WEEK
    if end < start or complete < 1:
        raise ValueError("The reserved interval has no complete UTC Monday-Sunday weeks")
    last_monday = first_monday + (complete - 1) * WEEK
    expected_weeks = bounds["expected_full_weeks"]
    if (type(expected_weeks) is not int or expected_weeks != complete
            or calendar_date(bounds["first_target_week_utc"]) != first_monday
            or calendar_date(bounds["last_target_week_utc"]) != last_monday):
        raise ValueError("Declared week count or first/last target Mondays do not match the complete reserved weeks")
    rows = [week_row(first_monday + index * WEEK) for index in range(complete)]
    first_feature = calendar_date(rows[0]["first_feature_bar_date_utc"])
    return {
        "start_utc": start.isoformat(),
        "end_utc": end.isoformat(),
        "first_target_week_utc": first_monday.isoformat(),
        "last_target_week_utc": last_monday.isoformat(),
        "expected_full_weeks": complete,
        "initial_partial_week_days_excluded_from_labels": (first_monday - start).days,
        "final_partial_week_days_excluded_from_labels": (end - last_monday).days - 6,
        "first_target_feature_days_before_reserved_interval": max(0, (start - first_feature).days),
        "preceding_label_admission_rule": "label_available_after_utc < issued_at_utc",
        "availability_time_note": "UTC bar boundaries are theoretical availability timestamps without receipt evidence",
        "weeks": rows,
    }


def permitted_relative_path(value):
    path = PurePosixPath(value)
    if (path.is_absolute() or value != path.as_posix() or not path.parts or ".." in path.parts
            or "\\" in value or any(part.casefold() in DISALLOWED_PARTS for part in path.parts)):
        raise ValueError(f"Invalid curated artifact path: {value}")
    if ((path.parts[0] in {"code", "src"} and path.suffix == ".py")
            or (path.parts[0] == "configs" and path.suffix in {".json", ".jinja"})
            or (len(path.parts) == 4 and path.parts[:2] == ("evidence", "restart_20261009")
                and path.name in AGGREGATE_FILENAMES)):
        return path
    raise ValueError(f"Can only verify curated code, configs and archived aggregate receipts: {value}")


def verify_pins(project_root, pins):
    if not isinstance(pins, dict) or not pins:
        raise ValueError("The protocol must pin at least one curated artifact")
    checks = []
    for name, expected in sorted(pins.items()):
        path = project_root / permitted_relative_path(name)
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValueError(f"Expected a canonical SHA-256 pin for {name}")
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"Curated artifact must be a regular non-symlink file: {name}")
        checks.append((name, path, expected))

    for name, path, expected in checks:
        with path.open("rb") as stream:
            actual = file_digest(stream, "sha256").hexdigest()
        if actual != expected:
            raise ValueError(f"Curated artifact SHA-256 mismatch: {name}")
    return len(checks)


def preflight(protocol_path, project_root):
    protocol_path = protocol_path.resolve(strict=True)
    project_root = project_root.resolve(strict=True)
    if (protocol_path.suffix != ".json" or not protocol_path.is_file() or not project_root.is_dir()
            or any(part.casefold() in DISALLOWED_PARTS for part in protocol_path.parts[:-1])):
        raise ValueError("Protocol must be a JSON file outside market data and output directories")
    raw = protocol_path.read_bytes()
    protocol = json.loads(raw, object_pairs_hook=unique_object)
    calendar = schedule(protocol["reserved_calendar"])
    checked = verify_pins(project_root, protocol["frozen_artifacts"])
    return {
        "status": "preflight_passed",
        "mode": "calendar_and_curated_artifact_pins_only",
        "protocol_sha256": sha256(raw).hexdigest(),
        "frozen_artifacts_verified": checked,
        "calendar": calendar,
        "holdout_opened": False,
        "raw_market_data_opened": False,
        "model_fit_performed": False,
        "model_calls": 0,
        "formal_evaluation_performed": False,
        "trading_orders_sent": 0,
    }


def main():
    parser = argparse.ArgumentParser(description="Calendar and curated-artifact preflight for BTC weekly holdout")
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        receipt = preflight(args.protocol, args.project_root)
        encoded = json.dumps(receipt, indent=2) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(encoded)
        print(encoded, end="")
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
