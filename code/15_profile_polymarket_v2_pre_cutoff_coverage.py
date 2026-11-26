"""Count pre-cutoff archived fills without selecting prices, outcomes or strategies."""

import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

import duckdb


FRESHNESS_SECONDS = (300, 900, 1800, 3600, 7200)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_new_json(path, value):
    content = json.dumps(value, indent=2, allow_nan=False) + "\n"
    staging = path.with_suffix(".tmp")
    with staging.open("x", encoding="utf-8") as f:
        f.write(content)
    if path.exists():
        raise FileExistsError(path)
    staging.replace(path)


def load_calendar(folder):
    receipt_file = folder / "completion.json"
    receipt = load_json(receipt_file)
    relative = "v2-resolved/event_inventory.jsonl"
    inventory = folder / relative
    if digest(inventory) != receipt["files_sha256"][relative]:
        raise ValueError("Inventory hash differs from source receipt")
    v2 = receipt["observed"]["v2"]
    with inventory.open(encoding="utf-8") as f:
        days = [item for line in f if (item := json.loads(line))["metadata_ready"]]
    if len(days) != v2["metadata_ready_days"] or len({d["event_date_et"] for d in days}) != len(days):
        raise ValueError("Unexpected event calendar size or duplicate dates")
    if sum(len(d["contracts"]) for d in days) != v2["metadata_ready_contracts"]:
        raise ValueError("Event calendar and contract total disagree")
    return days, {
        "inventory_receipt_sha256": digest(receipt_file), "inventory_sha256": digest(inventory),
        "dataset": v2["archive_dataset"], "revision": v2["archive_revision"],
        "archive_body_columns": ["condition_id", "block_timestamp"],
        "rule": "start inclusive, cutoff exclusive; outcome, price and volume columns not queried",
        "prior_development_probe_et": receipt["v2_development_fill_probe"]["source_date_et"],
        "search_exposed_ready_days_et": v2["ready_days_with_prior_result_excerpt_exposure"],
    }


def read_counts(url, conditions, start, cutoff, extension):
    placeholders = ",".join("?" for _ in conditions)
    with duckdb.connect(config={"threads": 1}) as conn:
        if extension:
            address = str(extension).replace("'", "''")
            conn.execute(f"LOAD '{address}'")
        conn.execute("SET http_timeout=25")
        conn.execute("SET http_retries=1")
        return conn.execute(f"""
            SELECT condition_id, count(*), count(DISTINCT block_timestamp),
                   min(block_timestamp), max(block_timestamp)
            FROM read_parquet(?)
            WHERE block_timestamp >= ? AND block_timestamp < ?
              AND condition_id IN ({placeholders})
            GROUP BY condition_id
            """, [url, start, cutoff, *conditions]).fetchall()


def audit_day(day, binding, extension):
    day_name = day["event_date_et"]
    window = [day["candidate_window_start_utc"], day["candidate_cutoff_utc"]]
    start, cutoff = (int(datetime.fromisoformat(value).timestamp()) for value in window)
    if cutoff - start != 6 * 3600:
        raise ValueError(f"Unexpected audit window on {day_name}")
    roster = sorted(c["condition_id"] for c in day["contracts"])
    if not roster or len(set(roster)) != len(roster):
        raise ValueError(f"Invalid contract roster on {day_name}")
    url = f"https://huggingface.co/datasets/{binding['dataset']}/resolve/{binding['revision']}/{day['archive_file']}"
    raw = read_counts(url, roster, start, cutoff, extension)
    observed = {row[0]: row[1:] for row in raw}
    if len(observed) != len(raw) or set(observed) - set(roster):
        raise ValueError(f"Query returned unexpected contract keys on {day_name}")
    records = []
    for condition in roster:
        n, seconds, first, latest = observed.get(condition, (0, 0, None, None))
        if n and not (1 <= seconds <= n and start <= first <= latest < cutoff):
            raise ValueError(f"Count or window reconciliation failed for {day_name} {condition}")
        records.append({"condition_id": condition, "archived_fills_in_window": n,
                        "distinct_trade_seconds": seconds, "first_trade_second": first, "latest_trade_second": latest,
                        "latest_trade_age_at_cutoff_seconds": cutoff-latest if latest is not None else None})
    return {"event_date_et": day_name, "event_group": day["event_slug"], "archive_url": url,
            "candidate_window_utc": window, "contracts": records}


def summarize(calendar, completed, failures, binding):
    sampled = [record for day in completed for record in day["contracts"]]
    ages = [r["latest_trade_age_at_cutoff_seconds"] for r in sampled
            if r["latest_trade_age_at_cutoff_seconds"] is not None]
    months = {}
    for day in completed:
        month = day["event_date_et"][:7]
        counts = months.setdefault(month, Counter())
        counts["event_days"] += 1
        counts["contracts"] += len(day["contracts"])
        counts["contracts_with_fills"] += sum(r["archived_fills_in_window"] > 0 for r in day["contracts"])
    return {**binding, "recorded_utc": datetime.now(UTC).isoformat(), "role": "outcome-blind aggregate availability audit",
            "planned_event_days": len(calendar), "successful_archive_reads": len(completed),
            "failed_archive_reads": failures, "roster_contracts_on_read_days": len(sampled),
            "event_days_with_any_fill": sum(any(r["archived_fills_in_window"] for r in d["contracts"]) for d in completed),
            "contracts_with_any_fill": len(ages), "contracts_without_fill": len(sampled)-len(ages),
            "archived_fills_in_window": sum(r["archived_fills_in_window"] for r in sampled),
            "contracts_with_multiple_trade_seconds": sum(r["distinct_trade_seconds"] >= 2 for r in sampled),
            "contracts_with_latest_fill_within_seconds": {str(t): sum(age <= t for age in ages) for t in FRESHNESS_SECONDS},
            "coverage_by_month_of_successful_reads": months,
            "limits": ["Rows counted as archived fill occurrences, not deduplicated, price-normalized or execution validated.",
                       "Observed block timestamps are a candidate information proxy; publication latency and available quotes are unverified.",
                       "The report includes no outcome labels, no split selection and no performance results.",
                       "Zero within a successful read and an unavailable shard are distinct states."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--httpfs-extension", type=Path)
    parser.add_argument("--workers", type=int, choices=(1, 2, 3, 4), default=3)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    args = parser.parse_args()
    calendar, binding = load_calendar(args.inventory)
    calendar = [d for d in calendar if (not args.start or d["event_date_et"] >= str(args.start))
                and (not args.end or d["event_date_et"] <= str(args.end))]
    if not calendar:
        parser.error("No candidates in requested date range")
    binding["calendar_dates_et"] = [d["event_date_et"] for d in calendar]
    binding["runner_sha256"] = digest(Path(__file__))
    directory = args.output / "days"
    directory.mkdir(parents=True)
    write_new_json(args.output / "input_binding.json", binding)
    results, failures = {}, {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(audit_day, d, binding, args.httpfs_extension): d["event_date_et"] for d in calendar}
        for future in as_completed(pending):
            day = pending[future]
            try:
                record = future.result()
            except Exception as error:
                failures[day] = f"{type(error).__name__}: {error}"
                print(f"{day}: incomplete ({failures[day]})", flush=True)
            else:
                write_new_json(directory / f"{day}.json", record)
                results[day] = record
                if len(results) <= 3 or len(results) % 10 == 0:
                    print(f"{len(results)}/{len(calendar)} archive reads checked (latest: {day})", flush=True)
    summary = summarize(calendar, [results[k] for k in sorted(results)], failures, binding)
    write_new_json(args.output / "coverage.json", summary)
    print(json.dumps({k:v for k,v in summary.items() if k != "calendar_dates_et"}, indent=2), flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
