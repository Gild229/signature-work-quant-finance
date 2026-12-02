import argparse
import csv
import hashlib
import io
import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


REQUIRED_COLUMNS = {"date", "symbol", "exchange", "open_time_utc", "bar_end_exclusive_utc", "close"}
ACTION_BY_POSITION = {
    (0, 0): "STAY_FLAT",
    (0, 1): "ENTER_LONG",
    (1, 0): "EXIT_LONG",
    (1, 1): "HOLD_LONG",
}


def load_daily_closes(raw, exchange, symbol, days):
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if not REQUIRED_COLUMNS.issubset(reader.fieldnames or []):
        raise ValueError("The CSV is missing required UTC daily bar fields")

    closes = {}
    for row in reader:
        day = date.fromisoformat(row["date"])
        if day not in days:
            continue
        if day in closes:
            raise ValueError(f"Duplicate UTC bar date: {day}")
        if row["exchange"] != exchange or row["symbol"] != symbol:
            raise ValueError(f"Unexpected exchange or symbol on {day}")

        start = datetime.combine(day, time(), timezone.utc)
        end = start + timedelta(days=1)
        if (datetime.fromisoformat(row["open_time_utc"]) != start
                or datetime.fromisoformat(row["bar_end_exclusive_utc"]) != end):
            raise ValueError(f"Unexpected UTC bar boundary on {day}")

        try:
            close = Decimal(row["close"])
        except (InvalidOperation, TypeError):
            close = None
        closes[day] = close if close is not None and close.is_finite() and close > 0 else None
    return closes


def build_decision(strategy, bars, as_of, position):
    if (strategy["indicator"] != "close_to_close_rate_of_change_pct"
            or strategy["bar_interval"] != "1d" or strategy["bar_timezone"] != "UTC"
            or strategy["market"] != "spot"):
        raise ValueError("This runner implements close-to-close momentum on UTC spot daily bars")
    lookback = strategy["lookback_days"]
    if type(lookback) is not int or lookback < 1:
        raise ValueError("lookback_days must be a positive integer")
    threshold = Decimal(strategy["long_above_pct"])
    if not threshold.is_finite():
        raise ValueError("long_above_pct must be finite")

    days = [as_of - timedelta(days=offset) for offset in range(lookback, -1, -1)]
    closes = load_daily_closes(bars, strategy["exchange"], strategy["symbol"], days)
    unavailable = [day.isoformat() for day in days if closes.get(day) is None]
    record = {
        "strategy_id": strategy["strategy_id"],
        "scope": "historical_development_signal_check",
        "exchange": strategy["exchange"],
        "symbol": strategy["symbol"],
        "market": strategy["market"],
        "signal_bar_date_utc": as_of.isoformat(),
        "feature_cutoff_utc": datetime.combine(as_of + timedelta(days=1), time(), timezone.utc).isoformat(),
        "historical_data_available_at_utc": None,
        "reference_bar_date_utc": days[0].isoformat(),
        "lookback_days": lookback,
        "long_above_pct": str(threshold),
        "assumed_current_position": position,
        "orders_sent": 0,
        "fills_simulated": 0,
    }
    if unavailable:
        record.update(target_position=None, action="NO_ACTION", reason="required_close_unavailable",
                      unavailable_bar_dates_utc=unavailable)
        return record

    reference_close = closes[days[0]]
    current_close = closes[as_of]
    momentum = (current_close / reference_close - 1) * 100
    target = int(momentum > threshold)
    record.update(
        reference_close_usdt=str(reference_close),
        current_close_usdt=str(current_close),
        momentum_pct=str(round(momentum, 8)),
        target_position=target,
        action=ACTION_BY_POSITION[position, target],
        reason="momentum_above_threshold" if target else "momentum_at_or_below_threshold",
    )
    return record


def main():
    parser = argparse.ArgumentParser(description="Run one offline BTC momentum decision on archived UTC daily bars.")
    parser.add_argument("--strategy", required=True, type=Path)
    parser.add_argument("--bars", required=True, type=Path)
    parser.add_argument("--as-of-date", required=True, type=date.fromisoformat)
    parser.add_argument("--current-position", required=True, type=int, choices=(0, 1))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    try:
        config = args.strategy.read_bytes()
        bars = args.bars.read_bytes()
        record = build_decision(json.loads(config), bars, args.as_of_date, args.current_position)
        record.update(
            input_file=args.bars.name,
            input_sha256=hashlib.sha256(bars).hexdigest(),
            strategy_sha256=hashlib.sha256(config).hexdigest(),
            runner_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        )
        output = json.dumps(record, indent=2, allow_nan=False) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(output)
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as error:
        parser.error(str(error))
    print(output, end="")


if __name__ == "__main__":
    main()
