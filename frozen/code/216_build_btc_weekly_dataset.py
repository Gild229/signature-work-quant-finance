# Build weekly return targets and predictors from daily BTCUSDT spot bars.
import argparse
import calendar
import csv
import hashlib
import io
import json
import math
import statistics
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple


ONE_DAY = timedelta(days=1)
ONE_WEEK = timedelta(days=7)
FEATURE_LOOKBACK = timedelta(days=15)
FORECAST_LEAD = timedelta(minutes=5)
RESERVED_START = date(2025, 1, 1)
RESERVED_END = date(2026, 9, 30)
FULL_ARCHIVE_NAMES = {
    "BTCUSDT-1d-2018-01_2026-10.csv",
    "BTCUSDT-1d-2018-01_2026-10-merged.csv",
}
FIELDS = (
    "target_week_start_utc",
    "issued_at_utc",
    "label_available_after_utc",
    "momentum_7d",
    "volatility_7d",
    "volume_surprise_7d",
    "realized_return",
)


class DailyBar(NamedTuple):
    open: float
    close: float
    volume_btc: float


def exact_date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"expected YYYY-MM-DD: {value!r}")
    return parsed


def midnight(day):
    return datetime.combine(day, time.min, UTC)


def processed_paths(directory, start, end):
    if start.day != 1 or end.day != calendar.monthrange(end.year, end.month)[1]:
        raise ValueError("processed-dir requires whole calendar months")
    month = start
    paths = []
    while month <= end:
        paths.append(directory / f"BTCUSDT-1d-{month:%Y-%m}.csv")
        month += timedelta(days=calendar.monthrange(month.year, month.month)[1])
    return paths


def decoded_lines(stream, digest):
    for line in stream:
        digest.update(line)
        yield line.decode("utf-8")


def read_daily(paths, start, end, monthly):
    bars = {}
    sources = []
    expected = start
    for path in paths:
        digest = hashlib.sha256()
        first = expected
        filename_month = path.stem.removeprefix("BTCUSDT-1d-")
        with path.open("rb") as stream:
            reader = csv.DictReader(decoded_lines(stream, digest), strict=True)
            fields = reader.fieldnames or []
            if len(set(fields)) != len(fields) or not {"open", "close", "volume_btc"} <= set(fields):
                raise ValueError(f"invalid daily header: {path}")
            date_key = "date_utc" if "date_utc" in fields else "date"
            utc_fields = ("open_time_utc", "bar_end_exclusive_utc")
            if date_key == "date" and not {date_key, *utc_fields} <= set(fields):
                raise ValueError(f"expected date_utc or date with both UTC bar timestamps: {path}")
            for row in reader:
                location = f"{path}:{reader.line_num}"
                if None in row or None in row.values():
                    raise ValueError(f"malformed row at {location}")
                day = exact_date(row[date_key])
                if day != expected or day > end:
                    raise ValueError(f"expected {expected} within approved range through {end}, received {day} at {location}")
                if monthly and day.strftime("%Y-%m") != filename_month:
                    raise ValueError(f"date {day} does not match source month at {location}")
                if "date" in row and row["date"] != day.isoformat():
                    raise ValueError(f"conflicting date fields at {location}")
                for column, boundary in zip(utc_fields, (day, day + ONE_DAY), strict=True):
                    canonical = midnight(boundary).isoformat()
                    if column in row and row[column] not in {canonical, canonical.replace("+00:00", "Z")}:
                        raise ValueError(f"invalid {column} at {location}")
                if "symbol" in row and row["symbol"] != "BTCUSDT":
                    raise ValueError(f"unexpected symbol at {location}")
                opening, closing, volume = (float(row[key]) for key in ("open", "close", "volume_btc"))
                if not all(map(math.isfinite, (opening, closing, volume))) or min(opening, closing) <= 0 or volume < 0:
                    raise ValueError(f"invalid open, close or base volume at {location}")
                bars[day] = DailyBar(opening, closing, volume)
                expected += ONE_DAY
        if expected == first:
            raise ValueError(f"no daily rows: {path}")
        if monthly and expected.strftime("%Y-%m") == filename_month:
            raise ValueError(f"first missing date in source month: {expected} in {path}")
        sources.append({"path": str(path), "sha256": digest.hexdigest(), "daily_bars": (expected - first).days,
                        "start_date_utc": first.isoformat(), "end_date_utc": (expected - ONE_DAY).isoformat()})
    if expected != end + ONE_DAY:
        raise ValueError(f"first missing calendar date: {expected}")
    return bars, sources


def weekly_rows(bars, start, end):
    monday = start + timedelta(days=(-start.weekday()) % 7)
    rows = []
    warmup = 0
    while monday + 6 * ONE_DAY <= end:
        target_end = monday + ONE_WEEK
        first_feature_day = monday - FEATURE_LOOKBACK
        if first_feature_day < start:
            warmup += 1
            monday = target_end
            continue
        last_14 = [bars[first_feature_day + index * ONE_DAY] for index in range(14)]
        prior_volume = math.fsum(bar.volume_btc for bar in last_14[:7])
        if prior_volume == 0:
            raise ValueError(f"prior seven-day base volume is zero for target week {monday}")
        returns = [right.close / left.close - 1.0 for left, right in pairwise(last_14[-8:])]
        features = (
            last_14[-1].close / last_14[-7].open - 1.0,
            statistics.stdev(returns),
            math.fsum(bar.volume_btc for bar in last_14[-7:]) / prior_volume - 1.0,
        )
        realized = bars[target_end - ONE_DAY].close / bars[monday].open - 1.0
        if not all(map(math.isfinite, (*features, realized))):
            raise ValueError(f"nonfinite weekly feature or label for target week {monday}")
        rows.append((monday.isoformat(), (midnight(monday) - FORECAST_LEAD).isoformat(),
                     midnight(target_end).isoformat(), *features, realized))
        monday = target_end
    return rows, warmup


def main():
    parser = argparse.ArgumentParser()
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--input", type=Path, action="append")
    inputs.add_argument("--processed-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--start-date", required=True)
    parser.add_argument("--end-date", required=True)
    args = parser.parse_args()
    try:
        start, end = exact_date(args.start_date), exact_date(args.end_date)
        if start > end or (start <= RESERVED_END and end >= RESERVED_START):
            raise ValueError("input bounds must be ordered and outside the reserved 2025-01-01 through 2026-09-30 interval")
        inputs = args.input or processed_paths(args.processed_dir, start, end)
        paths = [path.resolve() for path in inputs]
        if any(path.name in FULL_ARCHIVE_NAMES for path in paths):
            raise ValueError("use individually dated monthly files or a development-only daily CSV")
        if args.processed_dir and any(path.name != source.name for path, source in zip(paths, inputs, strict=True)):
            raise ValueError("monthly source resolved to an unexpected filename")
        if len(set(paths)) != len(paths):
            raise ValueError("duplicate input files")
        outputs = [path.resolve() for path in (args.output, args.summary) if path is not None]
        if len(set(outputs)) != len(outputs) or any(path.exists() for path in outputs):
            raise ValueError("weekly output paths must be distinct and new")
        bars, sources = read_daily(paths, start, end, monthly=args.processed_dir is not None)
        rows, warmup = weekly_rows(bars, start, end)
        if not rows:
            raise ValueError("no complete target weeks with all 14 preceding feature bars")
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(rows)
        payload = buffer.getvalue().encode("utf-8")
        summary = {
            "start_date_utc": start.isoformat(),
            "end_date_utc": end.isoformat(),
            "daily_bars": len(bars),
            "weekly_rows": len(rows),
            "warmup_weeks_excluded": warmup,
            "first_target_week_start_utc": rows[0][0],
            "last_target_week_start_utc": rows[-1][0],
            "output": str(outputs[0]),
            "output_sha256": hashlib.sha256(payload).hexdigest(),
        }
        for path in outputs:
            path.parent.mkdir(parents=True, exist_ok=True)
        with outputs[0].open("xb") as stream:
            stream.write(payload)
        if args.summary:
            with outputs[1].open("x", encoding="utf-8") as stream:
                json.dump({**summary, "sources": sources}, stream, indent=2)
                stream.write("\n")
        print(json.dumps(summary, sort_keys=True))
    except (OSError, ValueError, OverflowError, csv.Error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
