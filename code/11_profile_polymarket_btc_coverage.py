"""Extend the BTC noon-threshold development audit across two complete weeks."""

import argparse
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import median


PILOT_SCRIPT = Path(__file__).with_name("10_audit_polymarket_btc.py")
spec = importlib.util.spec_from_file_location("polymarket_pilot", PILOT_SCRIPT)
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)

DATES = tuple(date(2026, 4, day) for day in range(13, 27))
FRESHNESS_MINUTES = (5, 15, 30, 60, 120, 360)


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def reuse_pilot(folder):
    receipt = json.loads((folder / "completion.json").read_text(encoding="utf-8"))
    if pilot.sha256(PILOT_SCRIPT.read_bytes()) != receipt["student_runner_sha256"]:
        raise ValueError("The pilot runner differs from the prior receipt")
    manifest = receipt["files_sha256"]
    for name, digest in manifest.items():
        if pilot.sha256((folder / name).read_bytes()) != digest:
            raise ValueError(f"Pilot evidence hash mismatch: {name}")
    coverage = json.loads((folder / "coverage.json").read_text(encoding="utf-8"))
    if coverage["dataset_commit"] != pilot.REVISION:
        raise ValueError("The pilot used a different data release")

    prior_rows = read_jsonl(folder / "contract_audit.jsonl")
    prior_labels = read_jsonl(folder / "settlement_labels.jsonl")
    days = {}
    for summary in coverage["events"]:
        day = summary["event_date_et"]
        gamma = (folder / f"gamma_{day}.json").read_text(encoding="utf-8")
        days[date.fromisoformat(day)] = {
            "summary": summary,
            "rows": [r for r in prior_rows if r["event_date_et"] == day],
            "labels": [r for r in prior_labels if r["event_date_et"] == day],
            "gamma_source_text": gamma,
            "origin": "verified_prior_pilot",
        }
    return days


def audit_new_day(day, extension):
    summary, rows, labels, gamma = pilot.audit_day(day, None, extension)
    return {"summary": summary, "rows": rows, "labels": labels,
            "gamma_source_text": gamma.decode(), "origin": "new_archive_read"}


def save_day(output, day, records):
    path = output / "days" / f"{day}.json"
    with path.open("x", encoding="utf-8") as file:
        json.dump(records, file, ensure_ascii=False, allow_nan=False)
        file.write("\n")


def summarize(days, failures):
    contracts = [r for day in days for r in day["rows"]]
    labels = [r for day in days for r in day["labels"]]
    keys = {r["condition_id"] for r in contracts}
    if len(keys) != len(contracts) or len(labels) != len(keys) or keys != {r["condition_id"] for r in labels}:
        raise ValueError("Contract observations and labels do not match one-to-one")

    for r in contracts:
        if r["latest_trade_second"] is not None:
            t = datetime.fromtimestamp(r["latest_trade_second"], UTC)
            if not datetime.fromisoformat(r["window_start_utc"]) <= t < datetime.fromisoformat(r["cutoff_utc"]):
                raise ValueError(f"Observation outside window: {r['condition_id']}")
            if not 0 <= r["latest_second_usdce_weighted_event_price"] <= 1:
                raise ValueError(f"Probability mark out of bounds: {r['condition_id']}")
    ages = [r["latest_trade_age_seconds"] for r in contracts if r["latest_trade_age_seconds"] is not None]
    label_by_id = {r["condition_id"]: r for r in labels}
    definitions = set()
    per_day = []
    for day in days:
        summary = day["summary"]
        if pilot.sha256(day["gamma_source_text"].encode()) != summary["gamma_snapshot_sha256"]:
            raise ValueError(f"Gamma snapshot mismatch: {summary['event_date_et']}")
        descriptions = {m["description"] for m in json.loads(day["gamma_source_text"])["markets"]}
        definitions.update(descriptions)
        daily_ages = [r["latest_trade_age_seconds"] for r in day["rows"] if r["latest_trade_age_seconds"] is not None]
        per_day.append({
            "event_date_et": summary["event_date_et"],
            "origin": day["origin"],
            "counts": summary["counts"],
            "valid_window_fills": sum(r["valid_window_fills"] for r in day["rows"]),
            "fresh_within_minutes": {str(m): sum(a <= m * 60 for a in daily_ages) for m in FRESHNESS_MINUTES},
            "binance_candle": summary["reference_candle"],
            "gamma_url": summary["gamma_url"],
            "parquet_url": summary["parquet_url"],
        })
    label_agreement = sum(
        r["gamma_settled_yes"] == r["binance_recomputed_yes"]
        and r["archive_winning_labels"] == ["Yes" if r["gamma_settled_yes"] else "No"] for r in labels
    )
    counts = {
        "attempted_event_days": len(DATES),
        "completed_event_days": len(days),
        "new_event_days": sum(day["origin"] == "new_archive_read" for day in days),
        "contracts": len(contracts),
        "contracts_with_valid_trade": len(ages),
        "contracts_without_valid_trade": len(contracts) - len(ages),
        "contracts_with_two_trade_seconds": sum(r["distinct_trade_seconds"] >= 2 for r in contracts),
        "matched_whole_utc_day_fills": sum(r["archive_day_fills"] for r in contracts),
        "unfiltered_window_fills": sum(r["window_fills"] for r in contracts),
        "valid_window_fills": sum(r["valid_window_fills"] for r in contracts),
        "contracts_with_multiple_latest_second_fills": sum(r["latest_second_fills"] > 1 for r in contracts),
        "median_latest_trade_age_seconds": median(ages) if ages else None,
        "max_latest_trade_age_seconds": max(ages, default=None),
        "three_source_label_matches": label_agreement,
        "gamma_binance_label_mismatches": sum(r["gamma_settled_yes"] != r["binance_recomputed_yes"] for r in labels),
        "contracts_with_archive_winning_label": sum(bool(r["archive_winning_labels"]) for r in labels),
        "archive_gamma_label_mismatches": sum(
            bool(r["archive_winning_labels"]) and r["archive_winning_labels"] != ["Yes" if r["gamma_settled_yes"] else "No"]
            for r in labels
        ),
        "rule_text_variants_in_current_gamma": len(definitions),
    }
    freshness = []
    for minutes in FRESHNESS_MINUTES:
        matching = [r for r in contracts if r["latest_trade_age_seconds"] is not None
                    and r["latest_trade_age_seconds"] <= minutes * 60]
        freshness.append({
            "minutes": minutes,
            "contracts": len(matching),
            "event_days_with_at_least_one_contract": len({r["event_date_et"] for r in matching}),
            "settled_yes": sum(label_by_id[r["condition_id"]]["gamma_settled_yes"] for r in matching),
        })
    return {
        "recorded_utc": datetime.now(UTC).isoformat(),
        "role": "development sample coverage and label audit only",
        "cohort_rationale": "Two complete contiguous Monday–Sunday weeks near the end of the pinned v1 archive, chosen before scanning their trade coverage",
        "event_dates_et": [str(d) for d in DATES],
        "candidate_cutoff": "10:00 UTC; observe valid on-chain fills in [04:00, 10:00) UTC",
        "dataset": pilot.DATA_CARD,
        "revision": pilot.REVISION,
        "duckdb_version": pilot.duckdb.__version__,
        "counts": counts,
        "freshness_sensitivity": freshness,
        "events": per_day,
        "failures": failures,
        "limits": [
            "These dates and freshness values are development diagnostics only. No protocol threshold or split is selected.",
            "All strikes for one event day share a reference close. Adjacent days can also be dependent.",
            "On-chain event time and current market metadata do not prove arrival-time availability or executable price.",
            "Whole-day counts, final labels and Gamma snapshots are audit fields only.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reuse-pilot", type=Path, required=True)
    parser.add_argument("--httpfs-extension", type=Path)
    args = parser.parse_args()
    days = reuse_pilot(args.reuse_pilot)
    if not set(days).issubset(DATES):
        parser.error("Pilot dates must fall in the audit range")
    (args.output / "days").mkdir(parents=True)
    for day, records in days.items():
        save_day(args.output, day, records)
    failures = {}
    with ThreadPoolExecutor(max_workers=3) as workers:
        pending = {workers.submit(audit_new_day, day, args.httpfs_extension): day for day in DATES if day not in days}
        for future in as_completed(pending):
            day = pending[future]
            try:
                records = future.result()
            except Exception as error:
                failures[str(day)] = f"{type(error).__name__}: {error}"
                print(f"{day}: incomplete, {failures[str(day)]}", flush=True)
            else:
                save_day(args.output, day, records)
                days[day] = records
                print(f"{day}: {len(records['rows'])} contracts audited", flush=True)
    report = summarize([days[day] for day in sorted(days)], failures)
    (args.output / "coverage.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["counts"], indent=2), flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
