import argparse
import csv
import hashlib
import json
import runpy
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import InvalidOperation
from pathlib import Path


def sign(value):
    return int(value > 0) - int(value < 0)


def arrangement_score(averages):
    pairs = [sign(left - right) for left, right in zip(averages, averages[1:])]
    direction = sign(sum(pairs))
    if direction == 0:
        return 0
    matches = [pair == direction for pair in pairs]
    count = sum(matches)
    if count == 3:
        return 4 * direction
    if count == 2 and matches[1]:
        return 3 * direction
    return count * direction


def score_window(closes, periods):
    current = [sum(closes[-period:]) / period for period in periods]
    previous = [sum(closes[-period - 1:-1]) / period for period in periods]
    arrangement = arrangement_score(current)
    spacing = (sum(left / right for left, right in zip(current, current[1:])) - 3) / 3
    temporal = sum(sign(today - yesterday) for today, yesterday in zip(current, previous))
    composite = (arrangement * spacing * temporal if spacing >= 0
                 else arrangement * abs(spacing) * abs(temporal))
    return current, arrangement, spacing, temporal, composite


def build_rows(close_by_day, periods, start, end):
    rows = []
    lookback = periods[-1]
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        closes = [close_by_day.get(day - timedelta(days=lag)) for lag in range(lookback, -1, -1)]
        row = {
            "date_utc": day.isoformat(),
            "feature_cutoff_utc": datetime.combine(day + timedelta(days=1), time(), timezone.utc).isoformat(),
            "status": "unavailable",
        }
        if None not in closes:
            averages, arrangement, spacing, temporal, composite = score_window(closes, periods)
            row.update({f"sma_{period}": str(value) for period, value in zip(periods, averages)})
            row.update(arrangement_score=arrangement, spacing=str(spacing), temporal_score=temporal,
                       ma_composite=str(composite), status="available")
        rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser(description="Build the daily BTC moving-average composite factor offline.")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--bars", required=True, nargs="+", type=Path)
    parser.add_argument("--start-date", required=True, type=date.fromisoformat)
    parser.add_argument("--end-date", required=True, type=date.fromisoformat)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    try:
        runner = Path(__file__).resolve()
        bar_loader = runner.with_name("205_run_btc_agent_momentum.py")
        load_daily_closes = runpy.run_path(str(bar_loader))["load_daily_closes"]
        config_raw = args.config.read_bytes()
        config = json.loads(config_raw)
        periods = config["sma_days"]
        if periods != [5, 20, 60, 120] or config["input"] != "completed_utc_spot_daily_close":
            raise ValueError("This factor version requires the specified 5, 20, 60, and 120-day UTC spot SMAs")
        if args.start_date > args.end_date:
            raise ValueError("The start date must be on or before the end date")

        first_input = args.start_date - timedelta(days=periods[-1])
        required_days = {first_input + timedelta(days=i) for i in range((args.end_date - first_input).days + 1)}
        close_by_day = {}
        inputs = []
        for path in args.bars:
            raw = path.read_bytes()
            closes = load_daily_closes(raw, config["exchange"], config["symbol"], required_days)
            if close_by_day.keys() & closes.keys():
                raise ValueError(f"Duplicate bar dates across inputs: {path.name}")
            close_by_day.update(closes)
            inputs.append({"file": path.name, "sha256": hashlib.sha256(raw).hexdigest()})

        rows = build_rows(close_by_day, periods, args.start_date, args.end_date)
        fields = ["date_utc", "feature_cutoff_utc", *(f"sma_{period}" for period in periods),
                  "arrangement_score", "spacing", "temporal_score", "ma_composite", "status"]
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        counts = Counter(row["status"] for row in rows)
        summary = {
            "factor_id": config["factor_id"],
            "scope": "historical_development_feature_calculation",
            "start_date_utc": args.start_date.isoformat(),
            "end_date_utc": args.end_date.isoformat(),
            "warmup_start_utc": first_input.isoformat(),
            "available_days": counts["available"],
            "unavailable_days": counts["unavailable"],
            "historical_data_available_at_utc": None,
            "source_document_sha256": config["source_document_sha256"],
            "inputs": inputs,
            "config_sha256": hashlib.sha256(config_raw).hexdigest(),
            "runner_sha256": hashlib.sha256(runner.read_bytes()).hexdigest(),
            "bar_loader_sha256": hashlib.sha256(bar_loader.read_bytes()).hexdigest(),
            "output_csv_sha256": hashlib.sha256(args.output.read_bytes()).hexdigest(),
            "strategy_decisions": 0,
            "orders_sent": 0,
            "formal_evaluation": False,
        }
    except (OSError, KeyError, TypeError, ValueError, InvalidOperation) as error:
        parser.error(str(error))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
