"""Check historical quote and depth evidence on three existing development dates."""

import argparse
import json
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import duckdb


DEVELOPMENT_DATES = ("2026-04-30", "2026-05-06", "2026-05-12")
URL_TEMPLATE = "https://r2v2.pmxt.dev/polymarket_orderbook_{hour}.parquet"
FRESHNESS_SECONDS = (1, 5, 30, 60, 300)


def source_identity(url):
    response = subprocess.check_output(
        ["curl", "-fsSI", "--max-time", "12", url], text=True,
    )
    headers = {}
    for line in response.splitlines():
        if line.startswith("HTTP/"):
            headers = {"status": int(line.split()[1])}
        elif ":" in line:
            name, value = line.split(":", 1)
            headers[name.casefold()] = value.strip()
    if (headers.get("status") != 200 or not headers.get("etag")
            or headers.get("accept-ranges") != "bytes"):
        raise ValueError("Archive object did not advertise a stable range-readable identity")
    return {key: headers[key] for key in ("etag", "content-length", "last-modified", "accept-ranges")}


def load_events(folder):
    receipt = json.loads((folder / "completion.json").read_bytes())
    inventory = "v2-resolved/event_inventory.jsonl"
    payload = (folder / inventory).read_bytes()
    digest = sha256(payload).hexdigest()
    if digest != receipt["files_sha256"][inventory]:
        raise ValueError("V2 metadata differs from its receipt")
    events = [event for line in payload.splitlines()
              if (event := json.loads(line))["event_date_et"] in DEVELOPMENT_DATES]
    if tuple(event["event_date_et"] for event in events) != DEVELOPMENT_DATES:
        raise ValueError("Missing bounded development roster")
    return events, digest


def read_hour(url, conditions, start, cutoff, extension):
    start_us, cutoff_us = (int(point.timestamp()) * 1_000_000 for point in (start, cutoff))
    with duckdb.connect(config={"threads": 1}) as connection:
        if extension:
            connection.execute("LOAD '" + str(extension).replace("'", "''") + "'")
        connection.execute("SET http_timeout=25")
        connection.execute("SET http_retries=0")
        records = connection.execute("""
            SELECT CAST(market AS VARCHAR), asset_id, event_type, epoch_ms(timestamp_received),
                   epoch_ms(timestamp), best_bid, best_ask, price, size, side,
                   CASE WHEN event_type = 'book' THEN bids END,
                   CASE WHEN event_type = 'book' THEN asks END
            FROM read_parquet(?)
            WHERE market = ANY(?) AND timestamp_received >= make_timestamptz(?)
              AND timestamp_received < make_timestamptz(?)
              AND event_type IN ('price_change', 'book')
            """, [url, [condition.encode() for condition in conditions], start_us, cutoff_us]).fetchall()
    rows = []
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    for condition, asset, kind, received_ms, exchange_ms, *fields in records:
        received = epoch + timedelta(milliseconds=received_ms)
        exchange = epoch + timedelta(milliseconds=exchange_ms)
        rows.append((condition, asset, kind, received, exchange, *fields))
    return rows


def visible_levels(levels):
    if not isinstance(levels, str):
        return False
    values = json.loads(levels)
    if not isinstance(values, list):
        raise ValueError("Unexpected book snapshot level storage")
    return bool(values)


def audit_asset(cond, asset, records, cutoff):
    updates = [row for row in records if row[2] == "price_change"]
    books = [row for row in records if row[2] == "book"]
    latest = max((row[3] for row in updates), default=None)
    last_updates = [row for row in updates if row[3] == latest]
    latest_pair = {(row[5], row[6]) for row in last_updates}
    two_sided = len(latest_pair) == 1 and all(
        bid is not None and ask is not None and 0 < bid < ask < 1 for bid, ask in latest_pair
    )
    touches = {
        row[9] for row in last_updates if two_sided and row[8] is not None and row[8] > 0 and (
            (row[9] == "BUY" and row[7] == row[5]) or (row[9] == "SELL" and row[7] == row[6])
        )
    }
    latest_completed = max((row[3] for row in books if visible_levels(row[10]) and visible_levels(row[11])),
                           default=None)
    received_counts = Counter(row[3] for row in records)
    latencies = [(row[3] - row[4]).total_seconds() for row in records]
    return {
        "condition_id": cond, "asset_id": asset, "price_changes": len(updates), "book_rows": len(books),
        "receive_milliseconds_with_multiple_rows": sum(n > 1 for n in received_counts.values()),
        "negative_exchange_to_collector_lag_rows": sum(lag < 0 for lag in latencies),
        "latest_price_change_received_utc": latest.isoformat() if latest is not None else None,
        "latest_price_change_age_seconds": (cutoff - latest).total_seconds() if latest is not None else None,
        "latest_price_change_rows_at_same_ms": len(last_updates),
        "latest_price_change_quote_pairs_conflict_at_same_ms": len(latest_pair) > 1,
        "latest_price_change_two_sided_uncrossed_interior_quote": two_sided,
        "latest_price_change_positive_size_touch_sides": sorted(touches),
        "latest_two_sided_book_received_utc": latest_completed.isoformat() if latest_completed else None,
        "latest_two_sided_book_age_seconds": (cutoff - latest_completed).total_seconds() if latest_completed else None,
    }


def audit_event(event, extension):
    cutoff = datetime.fromisoformat(event["candidate_cutoff_utc"])
    start = cutoff - timedelta(hours=1)
    conditions = {contract["condition_id"] for contract in event["contracts"]}
    if not (event["metadata_ready"] and cutoff.utcoffset() == timedelta(0)
            and cutoff.minute == cutoff.second == cutoff.microsecond == 0
            and len(conditions) == len(event["contracts"]) == 11):
        raise ValueError("Unexpected development roster/cutoff format")
    url = URL_TEMPLATE.format(hour=start.strftime("%Y-%m-%dT%H"))
    source = source_identity(url)
    rows = read_hour(url, sorted(conditions), start, cutoff, extension)
    if source_identity(url) != source:
        raise ValueError("PMXT source identity changed while reading")

    by_asset = defaultdict(list)
    for row in rows:
        cond, asset, kind, received, exchange, *_ = row
        if not (cond in conditions and isinstance(asset, str) and asset.isdecimal()
                and kind in {"price_change", "book"} and start <= received < cutoff and exchange is not None):
            raise ValueError("Feed record does not satisfy the archive projection")
        by_asset[(cond, asset)].append(row)
    summaries = [audit_asset(cond, asset, records, cutoff) for (cond, asset), records in sorted(by_asset.items())]
    scope = {cond: len({asset for market, asset in by_asset if market == cond}) for cond in sorted(conditions)}
    two_sided = [r for r in summaries if r["latest_price_change_two_sided_uncrossed_interior_quote"]]
    return {
        "event_date_et": event["event_date_et"], "event_group": event["event_slug"],
        "candidate_cutoff_utc": cutoff.isoformat(), "receive_window_start_utc": start.isoformat(),
        "archive_url": url, "object_headers": source, "roster_conditions": len(conditions),
        "observed_asset_counts_by_condition": scope, "rows": len(rows),
        "observed_condition_asset_pairs": len(summaries), "quote_rows": sum(r["price_changes"] for r in summaries),
        "snapshot_rows": sum(r["book_rows"] for r in summaries),
        "pairs_with_directly_observed_two_sided_snapshot": sum(
            r["latest_two_sided_book_received_utc"] is not None for r in summaries),
        "pairs_with_latest_two_sided_price_change_quote": len(two_sided),
        "latest_two_sided_price_change_quote_freshness": {str(seconds): sum(
            r["latest_price_change_age_seconds"] <= seconds for r in two_sided) for seconds in FRESHNESS_SECONDS},
        "pairs_with_conflicting_quotes_at_latest_receive_ms": sum(
            r["latest_price_change_quote_pairs_conflict_at_same_ms"] for r in summaries),
        "pairs_with_both_positive_size_touch_updates_at_latest_receive_ms": sum(
            len(r["latest_price_change_positive_size_touch_sides"]) == 2 for r in summaries),
        "assets": summaries,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("inventory", "output"):
        parser.add_argument(f"--{flag}", required=True, type=Path)
    parser.add_argument("--httpfs-extension", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output file already exists")
    events, inventory_hash = load_events(args.inventory)
    results, failures = [], []
    with ThreadPoolExecutor(max_workers=2) as executor:
        workers = [executor.submit(audit_event, event, args.httpfs_extension) for event in events]
        for event, worker in zip(events, workers, strict=True):
            try:
                result = worker.result()
            except (ValueError, KeyError, duckdb.Error, OSError, subprocess.CalledProcessError) as error:
                failures.append({"event_date_et": event["event_date_et"], "error": str(error)})
            else:
                results.append(result)
                print(f"{result['event_date_et']}: {result['rows']} quote/snapshot messages", flush=True)
    report = {
        "recorded_utc": datetime.now(UTC).isoformat(), "development_only": True,
        "inventory_sha256": inventory_hash, "source_code_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "selection": "Three fixed, previously exposed development dates, checked only in the hour before the candidate cutoff.",
        "observations": results, "failures": failures,
        "limits": ["Quote ages refer to a third-party collector and are coverage at diagnostic age bins.",
                   "An observed quote and a touch-side size update neither reconstruct continuous depth nor guarantee execution.",
                   "Same-millisecond arrival can hide ordering. No opposite-token equivalence or missing sizes are imputed.",
                   "No label, order, trade simulation, PnL, primary endpoint selection or fitted model is produced."],
    }
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
