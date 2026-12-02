import argparse
import csv
import hashlib
import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from statistics import mean, median


COLUMNS = ("episode", "entry_date_utc", "exit_date_utc", "observed_through_date_utc",
           "entry_feature_cutoff_utc", "exit_feature_cutoff_utc", "holding_days", "status")


def summarize_holds(rows, plan):
    if plan["initial_signal_position"] != 0:
        raise ValueError("This summary requires an observed flat start")
    start = date.fromisoformat(plan["start_date_utc"])
    end = date.fromisoformat(plan["end_date_utc"])
    expected_days = (end - start).days + 1
    if expected_days < 1 or expected_days != len(rows) or len(rows) != plan["days"]:
        raise ValueError("Daily signal coverage does not match the replay summary")

    episodes = []
    entry_day = entry_cutoff = None
    prior_position = 0
    action_counts = Counter()
    position_counts = Counter()
    for offset, row in enumerate(rows):
        day = date.fromisoformat(row["date_utc"])
        if day != start + timedelta(days=offset) or int(row["prior_signal_position"]) != prior_position:
            raise ValueError(f"Unexpected date or prior signal position on {day}")
        current = int(row["signal_position_after"])
        if current not in (0, 1):
            raise ValueError(f"Invalid signal position on {day}")
        if row["target_position"] == "":
            if row["action"] != "NO_ACTION" or current != prior_position:
                raise ValueError(f"An unavailable target must retain the prior signal on {day}")
            position_counts["unavailable"] += 1
        else:
            target = int(row["target_position"])
            if current != target or row["action"] == "NO_ACTION":
                raise ValueError(f"The valid target must match the resulting signal state on {day}")
            position_counts["long_targets" if target else "flat_targets"] += 1

        action_counts[row["action"]] += 1
        if prior_position == 0 and current == 1:
            if row["action"] != "ENTER_LONG":
                raise ValueError(f"An entry transition must have an entry signal on {day}")
            entry_day, entry_cutoff = day, row["feature_cutoff_utc"]
        if prior_position == 1 and current == 0:
            if row["action"] != "EXIT_LONG" or entry_day is None:
                raise ValueError(f"An exit transition must follow a recorded entry on {day}")
            episodes.append({
                "episode": len(episodes) + 1,
                "entry_date_utc": entry_day.isoformat(),
                "exit_date_utc": day.isoformat(),
                "observed_through_date_utc": day.isoformat(),
                "entry_feature_cutoff_utc": entry_cutoff,
                "exit_feature_cutoff_utc": row["feature_cutoff_utc"],
                "holding_days": (day - entry_day).days,
                "status": "closed",
            })
            entry_day = entry_cutoff = None
        prior_position = current

    if entry_day is not None:
        episodes.append({
            "episode": len(episodes) + 1,
            "entry_date_utc": entry_day.isoformat(),
            "observed_through_date_utc": end.isoformat(),
            "entry_feature_cutoff_utc": entry_cutoff,
            "holding_days": (end - entry_day).days,
            "status": "open_at_end",
        })
    if (action_counts != Counter(plan["action_counts"]) or prior_position != plan["last_signal_position"]
            or len(episodes) != action_counts["ENTER_LONG"]
            or sum(row["status"] == "closed" for row in episodes) != action_counts["EXIT_LONG"]):
        raise ValueError("The signal transitions do not match the replay counts")
    return episodes, position_counts


def main():
    parser = argparse.ArgumentParser(description="Pair BTC entry and exit signals into UTC holding periods.")
    parser.add_argument("--replay-dir", required=True, type=Path)
    args = parser.parse_args()
    replay_dir = args.replay_dir

    try:
        source = replay_dir / "daily_signals.csv"
        plan = json.loads((replay_dir / "summary.json").read_text(encoding="utf-8"))
        with source.open(encoding="utf-8", newline="") as stream:
            episodes, counts = summarize_holds(list(csv.DictReader(stream)), plan)
        durations = [row["holding_days"] for row in episodes if row["status"] == "closed"]
        output_file = replay_dir / "holding_periods.csv"
        with output_file.open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(episodes)
        summary = {
            "policy_id": plan["policy_id"],
            "start_date_utc": plan["start_date_utc"],
            "end_date_utc": plan["end_date_utc"],
            "scope": "historical_development_signal_replay",
            "duration_convention": "Elapsed UTC days between entry and exit signal bar boundaries, or through the final signal bar boundary for open episodes.",
            "long_targets": counts["long_targets"],
            "flat_targets": counts["flat_targets"],
            "unavailable_targets": counts["unavailable"],
            "closed_episodes": len(durations),
            "open_episodes": len(episodes) - len(durations),
            "total_closed_holding_days": sum(durations),
            "mean_closed_holding_days": round(mean(durations), 6) if durations else None,
            "median_closed_holding_days": median(durations) if durations else None,
            "min_closed_holding_days": min(durations, default=None),
            "max_closed_holding_days": max(durations, default=None),
            "daily_signal_csv_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "holding_period_csv_sha256": hashlib.sha256(output_file.read_bytes()).hexdigest(),
            "summary_runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "fills_simulated": 0,
            "formal_evaluation": False,
        }
        output = json.dumps(summary, indent=2) + "\n"
        with (replay_dir / "holding_summary.json").open("x", encoding="utf-8") as stream:
            stream.write(output)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(output, end="")


if __name__ == "__main__":
    main()
