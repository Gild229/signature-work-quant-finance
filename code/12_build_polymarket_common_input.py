"""Build label-free pre-cutoff trade sequences for audited development dates."""

import argparse
import importlib.util
import json
import math
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path


AUDIT_PATH = Path(__file__).with_name("10_audit_polymarket_btc.py")
spec = importlib.util.spec_from_file_location("polymarket_audit", AUDIT_PATH)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_checked(file, expected_hash):
    content = file.read_bytes()
    if audit.sha256(content) != expected_hash:
        raise ValueError(f"Evidence hash mismatch: {file}")
    return json.loads(content)


def source_window(records, day):
    starts = {r["window_start_utc"] for r in records}
    cutoffs = {r["cutoff_utc"] for r in records}
    slugs = {r["event_slug"] for r in records}
    if len(starts) != 1 or len(cutoffs) != 1 or len(slugs) != 1:
        raise ValueError(f"Unequal forecast windows or event groups on {day}")
    start = datetime.fromisoformat(starts.pop()).astimezone(UTC)
    cutoff = datetime.fromisoformat(cutoffs.pop()).astimezone(UTC)
    if not start.date() == cutoff.date() == day or not start < cutoff:
        raise ValueError(f"Unexpected timestamp window on {day}")
    return int(start.timestamp()), int(cutoff.timestamp()), slugs.pop()


def query_window(url, conditions, start, cutoff, extension):
    placeholders = ", ".join("?" for _ in conditions)
    with audit.duckdb.connect(config={"threads": 2}) as conn:
        if extension:
            extension_path = str(extension).replace("'", "''")
            conn.execute(f"LOAD '{extension_path}'")
        conn.execute("SET http_timeout=25")
        conn.execute("SET http_retries=1")
        return conn.execute(f"""
            SELECT condition_id, block_timestamp, usdc_amount, p_event, D,
                   price, outcome_seq, outcome_label, taker_direction
            FROM read_parquet(?)
            WHERE block_timestamp >= ? AND block_timestamp < ?
                  AND condition_id IN ({placeholders})
            """, [url, start, cutoff, *conditions]).fetchall()


def read_day(day, evidence, receipt, extension):
    relative = f"days/{day}.json"
    recorded_hash = receipt["files_sha256"][relative]
    prior = read_checked(evidence / relative, recorded_hash)
    records = prior["rows"]
    if not records or any(r["event_date_et"] != str(day) for r in records):
        raise ValueError(f"Missing or mismatched event rows for {day}")
    by_condition = {r["condition_id"]: r for r in records}
    if len(by_condition) != len(records):
        raise ValueError(f"Duplicate contract IDs on {day}")
    start, cutoff, event_slug = source_window(records, day)
    url = f"{audit.DATA_CARD}/resolve/{audit.REVISION}/daily_aligned/{day:%Y_%m_%d}.parquet"
    if receipt["dataset_revision"] != audit.REVISION or prior["summary"]["parquet_url"] != url:
        raise ValueError(f"Archive version mismatch on {day}")
    fills = query_window(url, list(by_condition), start, cutoff, extension)
    result = defaultdict(lambda: defaultdict(list))
    counts = defaultdict(int)
    for condition, second, amount, probability, side, price, seq, outcome, taker in fills:
        if condition not in by_condition or not start <= second < cutoff:
            raise ValueError("Archive query returned a fill outside the common window")
        counts[condition] += 1
        if audit.valid_fill(amount, probability, side, price, seq, outcome, taker):
            result[condition][second].append((amount, probability, side))

    sequence = []
    universe = []
    for condition, expected in sorted(by_condition.items()):
        series = []
        for second, bucket in sorted(result[condition].items()):
            total = math.fsum(amount for amount, _, _ in bucket)
            row = {
                "event_group": event_slug,
                "condition_id": condition,
                "onchain_second": second,
                "trade_count": len(bucket),
                "total_usdce_notional": total,
                "signed_usdce_notional": math.fsum(amount * side for amount, _, side in bucket),
                "event_price_usdce_weighted": math.fsum(amount * p for amount, p, _ in bucket) / total,
            }
            series.append(row)
        verify_condition(condition, series, counts[condition], expected)
        universe.append({
            "event_group": event_slug,
            "condition_id": condition,
            "window_start_utc": expected["window_start_utc"],
            "cutoff_utc": expected["cutoff_utc"],
            "occupied_seconds": len(series),
            "valid_fills": expected["valid_window_fills"],
        })
        sequence.extend(series)
    return sequence, universe, {"date": str(day), "archive_url": url, "verified_prior_day_sha256": recorded_hash}


def verify_condition(condition, series, raw_count, expected):
    latest = series[-1] if series else None
    observed = (
        raw_count, len(series), sum(r["trade_count"] for r in series),
        latest["onchain_second"] if latest else None,
        latest["trade_count"] if latest else 0,
    )
    keys = ("window_fills", "distinct_trade_seconds", "valid_window_fills", "latest_trade_second", "latest_second_fills")
    if observed != tuple(expected[k] for k in keys):
        raise ValueError(f"Fill count or time reconciliation failed for {condition}")
    for column, prior_column in (("total_usdce_notional", "window_usdce_notional"),
                                  ("signed_usdce_notional", "signed_window_usdce_notional")):
        if not math.isclose(math.fsum(r[column] for r in series), expected[prior_column], rel_tol=1e-12, abs_tol=1e-9):
            raise ValueError(f"Volume reconciliation failed for {condition}: {column}")
    if latest and not math.isclose(latest["event_price_usdce_weighted"],
                                   expected["latest_second_usdce_weighted_event_price"], abs_tol=1e-12):
        raise ValueError(f"Latest price mark reconciliation failed for {condition}")


def write_jsonl(file, rows):
    with file.open("x", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, allow_nan=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--day", type=date.fromisoformat, action="append", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--httpfs-extension", type=Path)
    args = parser.parse_args()
    if args.output.exists() or len(args.day) != len(set(args.day)):
        parser.error("Use a new output path and unique dates")
    receipt_path = args.evidence / "completion.json"
    receipt = read_json(receipt_path)
    pilot_receipt = read_json(Path(receipt["reused_pilot_completion"]))
    if audit.sha256(AUDIT_PATH.read_bytes()) != pilot_receipt["student_runner_sha256"]:
        raise ValueError("The shared validation code differs from the audited version")
    rows, universe, sources = [], [], []
    for day in sorted(args.day):
        observed, contracts, source = read_day(day, args.evidence, receipt, args.httpfs_extension)
        rows.extend(observed)
        universe.extend(contracts)
        sources.append(source)
    keys = {(r["event_group"], r["condition_id"], r["onchain_second"]) for r in rows}
    if len(keys) != len(rows):
        raise ValueError("Duplicate sequence keys")
    args.output.mkdir(parents=True)
    write_jsonl(args.output / "observations.jsonl", rows)
    write_jsonl(args.output / "contracts.jsonl", universe)
    report = {
        "created_utc": datetime.now(UTC).isoformat(),
        "role": "development-only common input reconciliation without model fit",
        "upstream_receipt_sha256": audit.sha256(receipt_path.read_bytes()),
        "archive_revision": audit.REVISION,
        "source_days": sources,
        "event_groups": len(sources),
        "contracts": len(universe),
        "contracts_with_trades": sum(r["occupied_seconds"] > 0 for r in universe),
        "valid_fills": sum(r["trade_count"] for r in rows),
        "contract_second_rows": len(rows),
        "limits": [
            "Block timestamp denotes on-chain event time; availability and order execution time are unverified.",
            "Only occupied seconds are emitted, and within-second ordering is not inferred.",
            "Settlement, winner, full-day totals, and post-cutoff trades are absent from the outputs.",
        ],
    }
    (args.output / "reconciliation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
