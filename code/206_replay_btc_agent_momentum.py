import argparse
import csv
import hashlib
import json
import runpy
from collections import Counter
from datetime import date, timedelta
from decimal import InvalidOperation
from pathlib import Path


REPLAY_COLUMNS = (
    "signal_bar_date_utc", "feature_cutoff_utc", "reference_bar_date_utc",
    "reference_close_usdt", "current_close_usdt", "momentum_pct", "prior_signal_position",
    "target_position", "signal_position_after", "action", "reason",
)


def replay(strategy, bars, start, end, initial_position, build_decision):
    if start > end:
        raise ValueError("The start date must be on or before the end date")

    rows = []
    position = initial_position
    for offset in range((end - start).days + 1):
        decision = build_decision(strategy, bars, start + timedelta(days=offset), position)
        target = decision["target_position"]
        row = {column: decision.get(column) for column in REPLAY_COLUMNS}
        row["prior_signal_position"] = position
        if target is not None:
            position = target
        row["signal_position_after"] = position
        rows.append(row)
    return rows


def write_csv(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=REPLAY_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Replay archived BTC momentum signals in UTC date order.")
    parser.add_argument("--strategy", required=True, type=Path)
    parser.add_argument("--bars", required=True, type=Path)
    parser.add_argument("--start-date", required=True, type=date.fromisoformat)
    parser.add_argument("--end-date", required=True, type=date.fromisoformat)
    parser.add_argument("--initial-position", required=True, type=int, choices=(0, 1))
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()

    try:
        runner = Path(__file__).resolve()
        single_day_runner = runner.with_name("205_run_btc_agent_momentum.py")
        build_decision = runpy.run_path(str(single_day_runner))["build_decision"]
        bars_raw = args.bars.read_bytes()
        config_raw = args.strategy.read_bytes()
        strategy = json.loads(config_raw)
        rows = replay(strategy, bars_raw, args.start_date, args.end_date, args.initial_position, build_decision)
        entries = [row for row in rows if row["action"] == "ENTER_LONG"]
        exits = [row for row in rows if row["action"] == "EXIT_LONG"]
        counts = Counter(row["action"] for row in rows)
        summary = {
            "strategy_id": strategy["strategy_id"],
            "scope": "historical_development_signal_replay",
            "start_date_utc": args.start_date.isoformat(),
            "end_date_utc": args.end_date.isoformat(),
            "input_file": args.bars.name,
            "input_sha256": hashlib.sha256(bars_raw).hexdigest(),
            "strategy_sha256": hashlib.sha256(config_raw).hexdigest(),
            "single_day_runner_sha256": hashlib.sha256(single_day_runner.read_bytes()).hexdigest(),
            "replay_runner_sha256": hashlib.sha256(runner.read_bytes()).hexdigest(),
            "initial_signal_position": args.initial_position,
            "last_signal_position": rows[-1]["signal_position_after"],
            "position_carry": "Use the last valid target as the next day’s signal position, without simulating fills.",
            "days": len(rows),
            "days_with_momentum": len(rows) - counts["NO_ACTION"],
            "days_without_momentum": counts["NO_ACTION"],
            "action_counts": {action: counts[action] for action in
                              ("ENTER_LONG", "EXIT_LONG", "HOLD_LONG", "STAY_FLAT", "NO_ACTION")},
            "orders_sent": 0,
            "fills_simulated": 0,
            "after_cost_return_computed": False,
            "formal_evaluation": False,
        }
        output = json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        args.output_dir.mkdir(parents=True, exist_ok=False)
        write_csv(args.output_dir / "daily_signals.csv", rows)
        write_csv(args.output_dir / "entry_signals.csv", entries)
        write_csv(args.output_dir / "exit_signals.csv", exits)
        with (args.output_dir / "summary.json").open("x", encoding="utf-8") as stream:
            stream.write(output)
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as error:
        parser.error(str(error))
    print(output, end="")


if __name__ == "__main__":
    main()
