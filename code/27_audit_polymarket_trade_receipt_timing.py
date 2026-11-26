"""Compare archived public trade receipts with canonical Polygon inclusion on development dates."""

import argparse
import json
import re
import runpy
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from itertools import batched
from pathlib import Path

import duckdb


HERE = Path(__file__).parent
quote_audit = runpy.run_path(str(HERE / "26_audit_polymarket_cutoff_quotes.py"))
chain_audit = runpy.run_path(str(HERE / "23_verify_polymarket_v2_development_resolution_clock.py"))
STANDARD_EXCHANGE = "0xe111180000d2663c0091e4f400237545b87b996b"
ORDER_FILLED = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"
ORDERS_MATCHED = "0x174b3811690657c217184f89418266767c87e4805d09680c39fc9c031c0cab7c"
HASH = re.compile(r"0x[0-9a-f]{64}\Z")
WINDOW_MINUTES = 5
SAMPLES_PER_CUTOFF_SIDE = 8
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
POLYMARKET_V2 = "https://huggingface.co/datasets/TimeSeventeen/Polymarket-v2/resolve/5b1b9153fb6505e4345896dea5d5236c5dbbbf09"


def stamp_ms(ms):
    return (UTC_EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds")


def db_project(query, parameters, extension):
    with duckdb.connect(config={"threads": 1}) as connection:
        if extension:
            connection.execute("LOAD '" + str(extension).replace("'", "''") + "'")
        connection.execute("SET http_timeout=25")
        connection.execute("SET http_retries=0")
        return connection.execute(query, parameters).fetchall()


def capture_day(event, extension):
    cutoff = datetime.fromisoformat(event["candidate_cutoff_utc"])
    if not event["metadata_ready"] or cutoff != cutoff.replace(minute=0, second=0, microsecond=0):
        raise ValueError("Unexpected development event schedule")
    selected = {market["condition_id"].encode() for market in event["contracts"]}
    if len(selected) != 11:
        raise ValueError("Unexpected development condition roster")
    span = timedelta(minutes=WINDOW_MINUTES)
    halves = ((cutoff-span, cutoff), (cutoff, cutoff+span))
    bound_rows = []
    sources = []
    for start, end in halves:
        uri = quote_audit["URL_TEMPLATE"].format(hour=start.strftime("%Y-%m-%dT%H"))
        headers = quote_audit["source_identity"](uri)
        limits = [int(edge.timestamp()) * 1_000_000 for edge in (start, end)]
        bound_rows.extend(db_project("""
            SELECT CAST(market AS VARCHAR), asset_id, epoch_ms(timestamp_received), epoch_ms(timestamp),
                   price, size, upper(side), lower(transaction_hash)
            FROM read_parquet(?)
            WHERE market = ANY(?) AND timestamp_received >= make_timestamptz(?)
              AND timestamp_received < make_timestamptz(?) AND event_type = 'last_trade_price'
            """, [uri, sorted(selected), *limits], extension))
        if quote_audit["source_identity"](uri) != headers:
            raise ValueError("PMXT archive identity changed during the read")
        sources.append({"url": uri, "object_identity": headers, "receive_window_utc": [start.isoformat(), end.isoformat()]})

    cutoff_ms = int(cutoff.timestamp()) * 1000
    radius_ms = WINDOW_MINUTES * 60_000
    by_print = defaultdict(list)
    invalid = Counter()
    for condition, token, received, exchange, price, shares, side, tx in bound_rows:
        if condition.encode() not in selected or not cutoff_ms - radius_ms <= received < cutoff_ms + radius_ms:
            raise ValueError("Archived print outside the bound development cohort or receive window")
        if not isinstance(tx, str) or not HASH.fullmatch(tx):
            invalid["absent_or_invalid_transaction_hash"] += 1
        elif not (isinstance(token, str) and token.isdecimal() and type(exchange) is int
                  and price is not None and 0 < price < 1 and shares is not None and shares > 0
                  and side in {"BUY", "SELL"}):
            invalid["absent_or_invalid_print_fields"] += 1
        else:
            by_print[(condition, token, tx, side, price, shares)].append((received, exchange))

    pre, post = [], []
    for identity, captures in by_print.items():
        received, exchange = min(captures)
        row = {"identity": identity, "first_receive_ms": received, "exchange_ms": exchange,
               "last_receive_ms": max(r for r, _ in captures), "capture_rows": len(captures)}
        target = pre if received < cutoff_ms else post
        target.append(row)
    for subset in (pre, post):
        subset.sort(key=lambda row: (abs(row["first_receive_ms"]-cutoff_ms), row["identity"]))
    return {
        "event_date_et": event["event_date_et"], "event_group": event["event_slug"], "cutoff_ms": cutoff_ms,
        "sources": sources, "archive_trade_print_rows": len(bound_rows), "excluded_prints": dict(invalid),
        "unique_print_candidates": {"before": len(pre), "at_or_after": len(post)},
        "duplicate_capture_rows": sum(len(captures)-1 for captures in by_print.values()),
        "sample": pre[:SAMPLES_PER_CUTOFF_SIDE] + post[:SAMPLES_PER_CUTOFF_SIDE],
    }


def rpc_queries(method, calls):
    """Bounded batches, preserving requests for which neither endpoint supplied evidence."""
    def fetch(items):
        pending = {str(key): (method, params) for key, params in items}
        collected = {}
        for rpc_url in chain_audit["RPC_URLS"]:
            result, _ = chain_audit["rpc_batch"](rpc_url, {"chain": ("eth_chainId", []), **pending})
            chain = result.pop("chain", None)
            if chain is not None and int(chain, 16) != 137:
                raise ValueError("RPC served a non-Polygon response")
            if chain is not None:
                collected.update(result)
                pending = {key: request for key, request in pending.items() if key not in result}
            if not pending:
                break
        return collected

    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = pool.map(fetch, batched(calls, 4))
        return {key: value for batch in batches for key, value in batch.items()}


def words(data, count):
    if not isinstance(data, str) or not re.fullmatch(f"0x[0-9a-fA-F]{{{64 * count}}}", data):
        raise ValueError("Unexpected ABI data length")
    return tuple(int(data[start:start+64], 16) for start in range(2, len(data), 64))


def find_taker_logs(receipt):
    trades, matched = [], []
    for log in receipt["logs"]:
        if log["address"].lower() != STANDARD_EXCHANGE or not log["topics"]:
            continue
        topic, *topics = [entry.lower() for entry in log["topics"]]
        if topic not in {ORDER_FILLED, ORDERS_MATCHED}:
            continue
        if (log["transactionHash"].lower() != receipt["transactionHash"].lower()
                or log["blockHash"].lower() != receipt["blockHash"].lower()
                or int(log["blockNumber"], 16) != int(receipt["blockNumber"], 16)
                or log.get("removed", False) is not False):
            raise ValueError("Exchange log differs from its transaction receipt")
        expected_topics = 3 if topic == ORDER_FILLED else 2
        if len(topics) != expected_topics or not all(HASH.fullmatch(t) for t in topics):
            raise ValueError("Unexpected V2 exchange topic fields")
        if topic == ORDER_FILLED and "0x"+topics[2][-40:] != STANDARD_EXCHANGE:
            continue
        side, token, maker, taker, *rest = words(log["data"], 7 if topic == ORDER_FILLED else 4)
        if side not in (0, 1) or not (token and maker and taker):
            raise ValueError("Invalid V2 aggregate order fields")
        key = (topics[0], topics[1], side, token, maker, taker)
        if topic == ORDER_FILLED:
            trades.append((key, int(log["logIndex"], 16)))
        else:
            matched.append(key)
    confirmed = set(key for key, number in Counter(matched).items() if number == 1)
    return [(key, index) for key, index in trades if key in confirmed]


def match_candidate(candidate, receipt, headers, cutoff_ms):
    condition, token, tx, side, price, quantity = candidate["identity"]
    row = {"condition_id": condition, "token_id": token, "transaction_hash": tx,
           "collector_first_receipt_utc": stamp_ms(candidate["first_receive_ms"]),
           "collector_last_receipt_utc": stamp_ms(candidate["last_receive_ms"]),
           "exchange_message_time_utc": stamp_ms(candidate["exchange_ms"]),
           "duplicate_or_repeated_capture_rows": candidate["capture_rows"]-1}
    if receipt is None:
        return {**row, "status": "rpc_receipt_unavailable"}
    if receipt["transactionHash"].lower() != tx or receipt["status"] not in {"0x1", "0x0"}:
        raise ValueError("RPC receipt identity or status differs from the query")
    if receipt["status"] == "0x0":
        return {**row, "status": "transaction_reverted"}
    block = int(receipt["blockNumber"], 16)
    header = headers.get(str(block))
    if header is None:
        return {**row, "status": "canonical_header_unavailable"}
    if int(header["number"], 16) != block or header["hash"].lower() != receipt["blockHash"].lower():
        return {**row, "status": "canonical_header_conflict"}

    matches = []
    for key, index in find_taker_logs(receipt):
        order_hash, _, side_code, token_int, maker, taker = key
        is_buy = side_code == 0
        shares, collateral = (taker, maker) if is_buy else (maker, taker)
        chain_price = Decimal(collateral) / Decimal(shares)
        if (str(token_int) == token and ("BUY" if is_buy else "SELL") == side
                and Decimal(shares).scaleb(-6) == quantity
                and chain_price.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) == price):
            matches.append((order_hash, index))
    if len(matches) != 1:
        return {**row, "status": "ambiguous_taker_match" if matches else "no_economic_taker_match"}
    order_hash, index = matches[0]
    block_ms = int(header["timestamp"], 16)*1000
    collect = candidate["first_receive_ms"]
    clock_class = "collector_" + ("before" if collect < cutoff_ms else "at_or_after")
    clock_class += "_polygon_" + ("before" if block_ms < cutoff_ms else "at_or_after")
    return {**row, "status": "confirmed_v2_taker_print", "canonical_block": block, "block_hash": header["hash"],
            "order_hash": order_hash, "log_index": index, "raw_archive_id": f"137_{block}_{index}",
            "canonical_polygon_block_time_utc": stamp_ms(block_ms), "cutoff_timing_class": clock_class,
            "inclusion_clock_minus_collector_clock_ms": block_ms-collect,
            "collector_clock_minus_exchange_clock_ms": collect-candidate["exchange_ms"]}


def reconcile_upstream(day, records, extension):
    matched = [row for row in records if row["status"] == "confirmed_v2_taker_print"]
    if not matched:
        return {"scope": "No confirmed taker prints to trace to the upstream archive", "matched_rows": 0}
    source = f"{POLYMARKET_V2}/OrderFilled/{day.replace('-', '_')}.parquet"
    by_id = {row["raw_archive_id"]: row for row in matched}
    if len(by_id) != len(matched):
        raise ValueError("Repeated on-chain taker log in selected distinct print candidates")
    raw = db_project("""
        SELECT id, lower(order_hash), token_asset_id, timestamp
        FROM read_parquet(?) WHERE id = ANY(?)
        """, [source, sorted(by_id)], extension)
    seen = set()
    for row_id, order, token, stamp in raw:
        record = by_id[row_id]
        if (row_id in seen or order != record["order_hash"] or token != record["token_id"]
                or datetime.fromtimestamp(stamp, UTC).isoformat(timespec="milliseconds")
                    != record["canonical_polygon_block_time_utc"]):
            raise ValueError("Raw archive differs from verified Polygon transaction fields")
        seen.add(row_id)
    return {"source": source, "matched_rows": len(seen), "missing_raw_ids": sorted(by_id.keys()-seen),
            "projection": ["id", "order_hash", "token_asset_id", "timestamp"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("inventory", "output"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--httpfs-extension", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output file")
    events, digest = quote_audit["load_events"](args.inventory)
    with ThreadPoolExecutor(max_workers=2) as pool:
        days = list(pool.map(lambda event: capture_day(event, args.httpfs_extension), events))
    print("Collected three archive windows; fetching sampled Polygon receipts.", flush=True)
    txs = sorted({row["identity"][2] for day in days for row in day["sample"]})
    receipts = rpc_queries("eth_getTransactionReceipt", [(tx, [tx]) for tx in txs])
    block_numbers = sorted({int(o["blockNumber"], 16) for o in receipts.values()})
    headers = rpc_queries("eth_getBlockByNumber", [(n, [hex(n), False]) for n in block_numbers])
    for day in days:
        day["candidate_cutoff_utc"] = stamp_ms(day["cutoff_ms"])
        records = [match_candidate(row, receipts.get(row["identity"][2]), headers, day["cutoff_ms"])
                   for row in day.pop("sample")]
        day["status_counts"] = dict(Counter(row["status"] for row in records))
        day["cutoff_timing_counts"] = dict(Counter(row["cutoff_timing_class"] for row in records
                                                if "cutoff_timing_class" in row))
        day["matched_records"] = records
        try:
            day["upstream_v2_archive_trace"] = reconcile_upstream(day["event_date_et"], records, args.httpfs_extension)
        except (ValueError, duckdb.Error) as error:
            day["upstream_v2_archive_trace"] = {"status": "unverified", "error": str(error)}
        print(f"{day['event_date_et']}: {day['status_counts']}", flush=True)
    result = {
        "recorded_utc": datetime.now(UTC).isoformat(), "development_only": True, "inventory_sha256": digest,
        "selected_unique_transaction_hashes": len(txs), "polygon_receipts_received": len(receipts),
        "polygon_headers_received": len(headers), "standard_polygon_exchange": STANDARD_EXCHANGE,
        "minutes_each_side": WINDOW_MINUTES, "max_candidates_each_side_per_event": SAMPLES_PER_CUTOFF_SIDE,
        "events": days,
        "limits": ["The candidate sample is nearest captured prints around the cutoff; it is not an estimate of whole-feed completeness.",
                   "Exact transaction, native token, side, share size and four-decimal rounded price with a matched taker summary are required.",
                   "Clock differences combine two sampling and publication mechanisms and any clock skew. Inclusion is not confirmation or consumer receipt.",
                   "Raw archive matches verify upstream identity only. The daily_aligned table lacks transaction and log identifiers.",
                   "No later event labels, order submissions, fees estimates or financial performance were used."],
    }
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
        handle.write("\n")


if __name__ == "__main__":
    main()
