# Build historical weekly feature packets and index the verified daily source bars.
import argparse
import csv
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import io
from itertools import pairwise
import json
import math
from pathlib import Path
import statistics
from zipfile import ZipFile

import numpy as np

import binance_daily_quality_v1 as quality
import binance_daily_source_v1 as source


DAY = timedelta(days=1)
WEEK = timedelta(days=7)
PROTOCOL_PIN = "d557c12e052ddf99f28a5e8f1e504a709ecf691cb2dbbc71b509c87e7d2ff70b"
PARSER_PIN = "60111d72214a5bdb17596d993e2cb105c8283d542e36c08c567905d71d189c7e"
FEATURE_NAMES = ("momentum_7d", "volatility_7d", "volume_surprise_7d")
ARCHIVE_URL = "https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1d"


def canonical(value):
    return (json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def digest(content):
    return sha256(content).hexdigest()


def midnight(day):
    return datetime.combine(day, datetime.min.time(), UTC)


def save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != payload:
            raise ValueError(f"Existing audit output differs: {path}")
        return
    with path.open("xb") as stream:
        stream.write(payload)


def checked_bytes(path, wanted):
    data = path.read_bytes()
    if digest(data) != wanted:
        raise ValueError(f"SHA-256 mismatch: {path}")
    return data


def months(first, last):
    month = first.replace(day=1)
    while month <= last:
        yield month.isoformat()[:7]
        month = (month + timedelta(days=32)).replace(day=1)


def read_month(month, input_dir, processed_dir, data_dir):
    stem = f"BTCUSDT-1d-{month}"
    archive_name = f"{stem}.zip"
    checksum_name = f"{archive_name}.CHECKSUM"
    manifest_name = f"{stem}.manifest.json"
    checksum = (input_dir / checksum_name).read_bytes()
    checksum_fields = checksum.decode("ascii").split()
    if len(checksum_fields) != 2 or checksum_fields[1].lstrip("*") != archive_name:
        raise ValueError(f"Provider checksum filename differs for {month}")
    archive = checked_bytes(input_dir / archive_name, checksum_fields[0].lower())
    with ZipFile(io.BytesIO(archive)) as zipped:
        if zipped.namelist() != [f"{stem}.csv"]:
            raise ValueError(f"Unexpected member in {archive_name}")
        raw_csv = zipped.read(f"{stem}.csv")
    cached_csv = input_dir / f"{stem}.csv"
    if cached_csv.is_file() and cached_csv.read_bytes() != raw_csv:
        raise ValueError(f"Cached source CSV differs from official archive for {month}")
    bars, unit = source.parse_bars(raw_csv.decode("utf-8-sig"), month)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=list(bars[0]))
    writer.writeheader()
    writer.writerows(bars)
    processed_bytes = output.getvalue().encode("utf-8")
    if processed_dir is not None:
        checked_bytes(processed_dir / f"{stem}.csv", digest(processed_bytes))
    receipt = {
        "month": month,
        "source_url": f"{ARCHIVE_URL}/{archive_name}",
        "provider_checksum_url": f"{ARCHIVE_URL}/{checksum_name}",
        "archive_sha256": digest(archive),
        "provider_checksum_file_sha256": digest(checksum),
        "raw_csv_sha256": digest(raw_csv),
        "normalized_csv_sha256": digest(processed_bytes),
        "timestamp_unit": unit,
        "rows": len(bars),
        "first_date_utc": bars[0]["date"],
        "last_date_utc": bars[-1]["date"],
        "scope": "boundary_features_only" if month == "2024-12" else "reserved_calendar_daily_source",
    }
    provenance = input_dir / manifest_name
    if provenance.is_file():
        saved = provenance.read_bytes()
        manifest = json.loads(saved)
        expected = {
            "source_url": receipt["source_url"],
            "sha256": receipt["archive_sha256"],
            "source_timestamp_unit": unit,
            "rows": len(bars),
            "first_date": receipt["first_date_utc"],
            "last_date": receipt["last_date_utc"],
        }
        if any(manifest.get(field) != value for field, value in expected.items()):
            raise ValueError(f"Original acquisition receipt differs for {month}")
        receipt.update(
            source_manifest_sha256=digest(saved),
            original_downloaded_at_utc=manifest.get("downloaded_at_utc"),
        )
        save(data_dir / "binance_vision" / manifest_name, saved)
    save(data_dir / "binance_vision" / archive_name, archive)
    save(data_dir / "binance_vision" / checksum_name, checksum)
    return bars, receipt


def off_clock_payload(rows, month_receipts):
    receipts = {receipt["month"]: receipt for receipt in month_receipts}
    offset = 0
    encoded = []
    index = {}
    for row in rows:
        day = row["date"]
        data = canonical(row)
        receipt = receipts[day[:7]]
        index[day] = {
            "offset_bytes": offset,
            "length_bytes": len(data),
            "row_sha256": digest(data),
            "source_archive_sha256": receipt["archive_sha256"],
            "source_month": day[:7],
            "source_unit": receipt["timestamp_unit"],
        }
        encoded.append(data)
        offset += len(data)
    return b"".join(encoded), index


def build_features(bars, index, start, expected_weeks, checkpoint):
    calibration = checkpoint["fixed_calibration"]
    means = np.asarray(calibration["scaler_mean"], dtype=np.float64)
    scales = np.asarray(calibration["scaler_scale"], dtype=np.float64)
    if means.shape != (3,) or scales.shape != (3,) or not np.isfinite(means).all() or not (scales > 0).all():
        raise ValueError("Frozen scaler invalid")
    result = []
    for step in range(expected_weeks):
        monday = start + step * WEEK
        cutoff = midnight(monday) - timedelta(minutes=5)
        dates = [(monday - (15 - index) * DAY).isoformat() for index in range(14)]
        required = [bars[day] for day in dates]
        source_receipts = [{
            "date_utc": bar["date"],
            "bar_end_exclusive_utc": bar["bar_end_exclusive_utc"],
            "source_archive_sha256": index[bar["date"]]["source_archive_sha256"],
            "daily_row_sha256": index[bar["date"]]["row_sha256"],
        } for bar in required]
        latest = datetime.fromisoformat(source_receipts[-1]["bar_end_exclusive_utc"])
        if latest >= cutoff or any(datetime.fromisoformat(row["bar_end_exclusive_utc"]) >= cutoff for row in source_receipts):
            raise ValueError(f"Feature bar availability exceeds {cutoff}")
        former_volume = math.fsum(float(bar["volume_btc"]) for bar in required[:7])
        recent_volume = math.fsum(float(bar["volume_btc"]) for bar in required[-7:])
        features = None
        reasons = []
        if former_volume <= 0:
            reasons.append("nonpositive_prior_seven_day_base_volume")
        else:
            returns = [float(right["close"]) / float(left["close"]) - 1.0 for left, right in pairwise(required[-8:])]
            features = (
                float(required[-1]["close"]) / float(required[-7]["open"]) - 1.0,
                statistics.stdev(returns),
                recent_volume / former_volume - 1.0,
            )
            if not all(map(math.isfinite, features)):
                reasons.append("nonfinite_feature")
                features = None
        standardized = None if features is None else [round(float(value), 8) for value in (np.asarray(features) - means) / scales]
        result.append({
            "target_week_start_utc": monday.isoformat(),
            "target_week_end_utc": (monday + 6 * DAY).isoformat(),
            "issued_at_utc": cutoff.isoformat(),
            "label_available_after_utc": midnight(monday + WEEK).isoformat(),
            "first_feature_bar_date_utc": dates[0],
            "last_feature_bar_date_utc": dates[-1],
            "last_feature_bar_end_exclusive_utc": latest.isoformat(),
            "status": "ok" if standardized is not None else "missing_input",
            "missing_input_reasons": reasons,
            "features": standardized,
            "raw_features": list(features) if features is not None else None,
            "feature_bar_receipts": source_receipts,
        })
    return result


class HistoricalOutcomes:
    def __init__(self, data_directory):
        self.data = Path(data_directory)
        self.index = json.loads((self.data / "bar_index.json").read_bytes())
        schedule = self.index["schedule"]
        start = date.fromisoformat(schedule["first_target_week_utc"])
        self.weeks = {(start + step * WEEK).isoformat() for step in range(schedule["expected_full_weeks"])}

    def read_day(self, stream, day):
        pointer = self.index["days"].get(day)
        if pointer is None:
            return None, None
        stream.seek(pointer["offset_bytes"])
        payload = stream.read(pointer["length_bytes"])
        if digest(payload) != pointer["row_sha256"]:
            raise ValueError(f"Indexed historical source row did not match: {day}")
        bar = json.loads(payload)
        if bar["date"] != day:
            raise ValueError(f"Indexed historical source day did not match: {day}")
        return bar, {key: pointer[key] for key in ("row_sha256", "source_archive_sha256", "source_month", "source_unit")}

    def observe(self, week_iso):
        if week_iso not in self.weeks:
            raise ValueError(f"Week is outside the formal label calendar: {week_iso}")
        monday = date.fromisoformat(week_iso)
        sunday = (monday + 6 * DAY).isoformat()
        with (self.data / "normalized_daily.jsonl").open("rb") as stream:
            open_bar, open_receipt = self.read_day(stream, week_iso)
            close_bar, close_receipt = self.read_day(stream, sunday)
        opening = float(open_bar["open"]) if open_bar is not None else None
        closing = float(close_bar["close"]) if close_bar is not None else None
        reasons = []
        if opening is None:
            reasons.append("missing_target_monday_open")
        if closing is None:
            reasons.append("missing_target_sunday_close")
        realized = closing / opening - 1.0 if not reasons else None
        if realized is not None and (not math.isfinite(realized) or realized < -1):
            raise ValueError(f"Invalid validated historical outcome for {week_iso}")
        return {
            "target_week_start_utc": week_iso,
            "target_week_end_utc": sunday,
            "label_available_after_utc": midnight(monday + WEEK).isoformat(),
            "status": "observed" if realized is not None else "missing",
            "reason": "; ".join(reasons) or None,
            "realized_return": realized,
            "opening": opening,
            "closing": closing,
            "monday_source": open_receipt,
            "sunday_source": close_receipt,
        }


def prepare(protocol_path, input_dir, processed_dir, calibration_dir, checkpoint_path, output):
    protocol_bytes = checked_bytes(protocol_path, PROTOCOL_PIN)
    protocol = json.loads(protocol_bytes)
    frozen = protocol["calibration"]
    raw_checkpoint = checked_bytes(checkpoint_path, frozen["bound_online_checkpoint_sha256"])
    checkpoint = json.loads(raw_checkpoint)
    if tuple(checkpoint["feature_names"]) != FEATURE_NAMES or checkpoint["feature_rounding_decimal_places"] != 8:
        raise ValueError("Frozen feature specification differs")
    checked_bytes(Path(source.__file__), PARSER_PIN)
    for name, hash_key in (("base.json", "development_base_sha256"), ("weekly.csv", "development_weekly_fixture_sha256")):
        save(output / "calibration" / name, checked_bytes(calibration_dir / name, frozen[hash_key]))
    save(output / "calibration" / "checkpoint.json", raw_checkpoint)
    reserved = protocol["reserved_calendar"]
    first_day = date.fromisoformat(reserved["start_utc"])
    last_day = date.fromisoformat(reserved["end_utc"])
    first_week = date.fromisoformat(reserved["first_target_week_utc"])
    last_week = date.fromisoformat(reserved["last_target_week_utc"])
    count = reserved["expected_full_weeks"]
    if first_week.weekday() != 0 or first_week + (count - 1) * WEEK != last_week:
        raise ValueError("Frozen calendar is inconsistent")
    boundary_month = (first_week - 15 * DAY).replace(day=1)
    rows = []
    month_receipts = []
    for month in months(boundary_month, last_day):
        bars, receipt = read_month(month, input_dir, processed_dir, output)
        rows.extend(bars)
        month_receipts.append(receipt)
    if len(month_receipts) != 22 or sum(receipt["scope"] == "reserved_calendar_daily_source" for receipt in month_receipts) != 21:
        raise ValueError("Expected 21 reserved months and one feature-only boundary month")
    expected_days = [(boundary_month + idx * DAY).isoformat() for idx in range((last_day - boundary_month).days + 1)]
    if [row["date"] for row in rows] != expected_days:
        raise ValueError("Assembled daily time axis contains a gap, overlap, or wrong date")
    _, issues, quality_summary = quality.check_rows(
        rows, now=midnight(last_day + DAY), start_date=boundary_month.isoformat(), end_date=last_day.isoformat(),
    )
    if quality_summary["error_issues"] != 0:
        raise ValueError("Monthly archive QA has blocking issues")
    normalized_bytes, index = off_clock_payload(rows, month_receipts)
    features = build_features({row["date"]: row for row in rows}, index, first_week, count, checkpoint)
    save(output / "normalized_daily.jsonl", normalized_bytes)
    bar_index = {
        "protocol_sha256": PROTOCOL_PIN,
        "schedule": reserved,
        "normalized_daily_sha256": digest(normalized_bytes),
        "days": index,
    }
    save(output / "bar_index.json", canonical(bar_index))
    feature_bytes = canonical(features)
    save(output / "features.json", feature_bytes)
    manifest = {
        "schema": "btc_weekly_historical_daily_inputs_v1",
        "protocol_sha256": PROTOCOL_PIN,
        "source": "Binance Vision spot UTC BTCUSDT 1d",
        "dataset_terms": source.TERMS,
        "dataset_license": "CC BY-NC-SA 4.0 and Binance Vision dataset terms",
        "verification": "Verified cached official ZIP against archived provider checksum; normalized with the original parser",
        "reserved_months_verified": 21,
        "feature_boundary_months_verified": 1,
        "normalized_daily_rows": len(rows),
        "reserved_daily_rows": (last_day - first_day).days + 1,
        "first_daily_source_date_utc": rows[0]["date"],
        "last_daily_source_date_utc": rows[-1]["date"],
        "first_feature_day_utc": features[0]["first_feature_bar_date_utc"],
        "first_forecast_cutoff_utc": features[0]["issued_at_utc"],
        "final_feature_day_utc": features[-1]["last_feature_bar_date_utc"],
        "formal_calendar_weeks": len(features),
        "weeks_with_complete_feature_vector": sum(row["features"] is not None for row in features),
        "straddling_label_excluded_week_utc": "2024-12-30",
        "prepared_target_outcomes": 0,
        "boundary_units": {"2024-12": "ms", "2025-01": "us"},
        "quality_summary": quality_summary,
        "batch_parser_sha256": PARSER_PIN,
        "quality_code_sha256": digest(Path(quality.__file__).read_bytes()),
        "features_sha256": digest(feature_bytes),
        "normalized_daily_sha256": digest(normalized_bytes),
        "bar_index_sha256": digest(canonical(bar_index)),
        "months": month_receipts,
    }
    save(output / "data_manifest.json", canonical(manifest))
    save(output / "quality_issues.json", canonical(issues))
    return manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--archive-dir", type=Path, required=True)
    parser.add_argument("--processed-dir", type=Path)
    parser.add_argument("--calibration-dir", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    receipt = prepare(args.protocol, args.archive_dir, args.processed_dir, args.calibration_dir, args.checkpoint, args.output_dir)
    print(json.dumps({key: value for key, value in receipt.items() if key not in ("months", "quality_summary")}, indent=2))


if __name__ == "__main__":
    main()
