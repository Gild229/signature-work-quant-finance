import argparse
import csv
import hashlib
import io
import json
import runpy
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


GATES = ("ma_composite", "arrangement_score", "spacing")
FACTOR_FIELDS = (*GATES, "temporal_score")
COLUMNS = (
    "date_utc", "feature_cutoff_utc", *FACTOR_FIELDS, "prior_signal_position",
    "target_position", "signal_position_after", "action", "failed_conditions",
)


def read_factor_rows(raw, start, end):
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    required = {"date_utc", "feature_cutoff_utc", "status", *FACTOR_FIELDS}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError("The factor CSV is missing required fields")
    rows = {}
    for row in reader:
        day = date.fromisoformat(row["date_utc"])
        if not start <= day <= end or day in rows:
            raise ValueError(f"Duplicate or unexpected factor date: {day}")
        cutoff = datetime.combine(day + timedelta(days=1), time(), timezone.utc)
        if datetime.fromisoformat(row["feature_cutoff_utc"]) != cutoff:
            raise ValueError(f"Unexpected feature cutoff on {day}")
        if row["status"] not in {"available", "unavailable"}:
            raise ValueError(f"Unexpected factor status on {day}")
        rows[day] = row
    return rows


def replay(by_date, start, end, initial, thresholds, actions):
    rows = []
    position = initial
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        factor = by_date.get(day, {})
        row = {field: factor.get(field) for field in FACTOR_FIELDS}
        row.update(date_utc=day.isoformat(), feature_cutoff_utc=factor.get("feature_cutoff_utc"),
                   prior_signal_position=position, target_position=None, action="NO_ACTION",
                   failed_conditions="factor_unavailable")
        if factor.get("status") == "available":
            values = {field: Decimal(factor[field]) for field in GATES}
            if not all(value.is_finite() for value in values.values()):
                raise ValueError(f"Non-finite verified factor on {day}")
            failed = [field for field in GATES if values[field] <= thresholds[field]]
            target = int(not failed)
            row.update(target_position=target, action=actions[position, target],
                       failed_conditions="|".join(failed))
            position = target
        row["signal_position_after"] = position
        rows.append(row)
    return rows


def write_csv(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Replay a long-or-flat BTC MA-composite development policy.")
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--factors", required=True, type=Path)
    parser.add_argument("--factor-run", required=True, type=Path)
    parser.add_argument("--initial-position", type=int, choices=(0, 1), required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()

    try:
        runner = Path(__file__).resolve()
        action_source = runner.with_name("205_run_btc_agent_momentum.py")
        actions = runpy.run_path(str(action_source))["ACTION_BY_POSITION"]
        policy_raw = args.policy.read_bytes()
        factors_raw = args.factors.read_bytes()
        receipt_raw = args.factor_run.read_bytes()
        policy = json.loads(policy_raw)
        receipt = json.loads(receipt_raw)
        factor_hash = hashlib.sha256(factors_raw).hexdigest()
        if policy["factor_id"] != receipt["factor_id"] or factor_hash != receipt["output_csv_sha256"]:
            raise ValueError("The factor ID and CSV must match the archived factor run")
        thresholds = {key: Decimal(value) for key, value in policy["long_if_all_strictly_above"].items()}
        if thresholds.keys() != set(GATES) or not all(value.is_finite() for value in thresholds.values()):
            raise ValueError("The policy requires three finite thresholds")
        if policy["position_mode"] != "long_flat":
            raise ValueError("The runner supports long-or-flat research signals")
        start = date.fromisoformat(receipt["start_date_utc"])
        end = date.fromisoformat(receipt["end_date_utc"])
        if start > end:
            raise ValueError("The factor-run date range is reversed")
        rows = replay(read_factor_rows(factors_raw, start, end), start, end, args.initial_position, thresholds, actions)
        counts = Counter(row["action"] for row in rows)
        summary = {
            "policy_id": policy["policy_id"],
            "factor_id": policy["factor_id"],
            "scope": "historical_development_signal_replay",
            "start_date_utc": start.isoformat(),
            "end_date_utc": end.isoformat(),
            "days": len(rows),
            "initial_signal_position": args.initial_position,
            "last_signal_position": rows[-1]["signal_position_after"],
            "action_counts": {name: counts[name] for name in
                              ("ENTER_LONG", "EXIT_LONG", "HOLD_LONG", "STAY_FLAT", "NO_ACTION")},
            "policy_sha256": hashlib.sha256(policy_raw).hexdigest(),
            "factor_csv_sha256": factor_hash,
            "factor_run_sha256": hashlib.sha256(receipt_raw).hexdigest(),
            "runner_sha256": hashlib.sha256(runner.read_bytes()).hexdigest(),
            "action_source_sha256": hashlib.sha256(action_source.read_bytes()).hexdigest(),
            "orders_sent": 0,
            "fills_simulated": 0,
            "after_cost_return_computed": False,
            "formal_evaluation": False,
        }
        output = json.dumps(summary, indent=2, allow_nan=False) + "\n"
        args.output_dir.mkdir(parents=True, exist_ok=False)
        write_csv(args.output_dir / "daily_signals.csv", rows)
        write_csv(args.output_dir / "entry_signals.csv", [row for row in rows if row["action"] == "ENTER_LONG"])
        write_csv(args.output_dir / "exit_signals.csv", [row for row in rows if row["action"] == "EXIT_LONG"])
        with (args.output_dir / "summary.json").open("x", encoding="utf-8") as stream:
            stream.write(output)
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as error:
        parser.error(str(error))
    print(output, end="")


if __name__ == "__main__":
    main()
