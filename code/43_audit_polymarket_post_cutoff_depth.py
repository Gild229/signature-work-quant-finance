import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).parent
audit = runpy.run_path(str(HERE / "26_audit_polymarket_cutoff_quotes.py"))
WINDOW_SECONDS = (1, 5, 30, 60, 300, 420, 600, 900)
SIZE_BANDS = (1, 10, 100)


def levels(payload):
    if payload is None:
        return []
    exact = json.loads(payload)
    if not isinstance(exact, list):
        raise ValueError("Unexpected order-book array")
    parsed = []
    for level in exact:
        if isinstance(level, dict):
            price, size = Decimal(str(level["price"])), Decimal(str(level["size"]))
        else:
            price, size = map(lambda value: Decimal(str(value)), level)
        if not (price.is_finite() and size.is_finite() and 0 < price < 1 and size > 0):
            raise ValueError("Invalid resting price or size")
        parsed.append((price, size))
    if len(parsed) != len({price for price, _ in parsed}):
        raise ValueError("Repeated price level")
    return parsed


def verify_book(row, cutoff):
    condition, asset, kind, received, exchange, *_ = row
    if kind != "book":
        return None, "not_snapshot"
    if received < cutoff or exchange < cutoff:
        return None, "one_clock_before_cutoff"
    if exchange > received:
        return None, "negative_collector_delay"
    try:
        bids, asks = levels(row[-2]), levels(row[-1])
    except (ValueError, TypeError, ArithmeticError, KeyError):
        return None, "invalid_level_data"
    if not bids or not asks:
        return None, "missing_book_side"
    best_bid, best_ask = max(bids), min(asks)
    if best_bid[0] >= best_ask[0]:
        return None, "locked_or_crossed"
    return {
        "condition_id": condition, "asset_id": asset,
        "collector_received_ms_after_cutoff": round((received - cutoff).total_seconds() * 1000),
        "venue_event_ms_after_cutoff": round((exchange - cutoff).total_seconds() * 1000),
        "ask_levels": len(asks), "bid_levels": len(bids),
        "best_ask_size": str(best_ask[1]), "total_displayed_ask_size": str(sum(size for _, size in asks)),
    }, None


def summarize_window(books, seconds):
    rows = [row for row in books if row["collector_received_ms_after_cutoff"] < seconds * 1000]
    token_keys = {(row["condition_id"], row["asset_id"]) for row in rows}
    tokens_by_market = defaultdict(set)
    by_market_and_clock = defaultdict(set)
    for row in rows:
        tokens_by_market[row["condition_id"]].add(row["asset_id"])
        by_market_and_clock[row["condition_id"], row["collector_received_ms_after_cutoff"]].add(row["asset_id"])
    return {
        "window_seconds_exclusive": seconds, "qualifying_direct_snapshots": len(rows),
        "condition_token_pairs": len(token_keys), "conditions_any_token": len(tokens_by_market),
        "conditions_both_tokens_somewhere_in_window": sum(len(tokens) == 2 for tokens in tokens_by_market.values()),
        "conditions_both_tokens_same_collector_ms": len(
            {condition for (condition, _), tokens in by_market_and_clock.items() if len(tokens) == 2}),
        "distinct_tokens_with_best_ask_min_shares": {
            str(size): len({(row["condition_id"], row["asset_id"]) for row in rows
                            if Decimal(row["best_ask_size"]) >= size}) for size in SIZE_BANDS
        },
    }


def inspect_event(event, extension, horizon):
    cutoff = datetime.fromisoformat(event["candidate_cutoff_utc"])
    conditions = sorted(contract["condition_id"] for contract in event["contracts"])
    if cutoff.minute or cutoff.second or not event["metadata_ready"] or len(set(conditions)) != 11:
        raise ValueError("Unexpected previously exposed development roster")
    end = cutoff + timedelta(seconds=horizon)
    url = audit["URL_TEMPLATE"].format(hour=cutoff.strftime("%Y-%m-%dT%H"))
    source = audit["source_identity"](url)
    data = audit["read_hour"](url, conditions, cutoff, end, extension)
    if source != audit["source_identity"](url):
        raise ValueError("The archive object changed during the bounded read")
    messages, invalid, good = Counter(), Counter(), []
    for row in data:
        condition, asset, kind, received, *_ = row
        if condition not in conditions or not asset.isdecimal() or not cutoff <= received < end:
            raise ValueError("Archive row outside the pinned scope")
        messages[kind] += 1
        book, reason = verify_book(row, cutoff)
        if book is not None:
            good.append(book)
        elif kind == "book":
            invalid[reason] += 1
    return {
        "date_et": event["event_date_et"], "event_group": event["event_slug"],
        "cutoff_utc": cutoff.isoformat(), "collector_window_end_exclusive_utc": end.isoformat(),
        "roster_conditions": len(conditions), "archive_url": url, "source_headers": source,
        "received_messages": dict(messages), "rejected_direct_snapshots": dict(invalid),
        "snapshots": sorted(good, key=lambda row: (
            row["collector_received_ms_after_cutoff"], row["condition_id"], row["asset_id"])),
        "by_window": [summarize_window(good, seconds) for seconds in WINDOW_SECONDS if seconds <= horizon],
        "snapshots_at_or_after_seven_minutes": summarize_window(
            [row for row in good if row["collector_received_ms_after_cutoff"] >= 420000
             and row["venue_event_ms_after_cutoff"] >= 420000], horizon),
    }


def verify_artificial():
    now = datetime(2000, 1, 1, tzinfo=UTC)
    delay = now + timedelta(milliseconds=100)
    bids = '[{"price":"0.49","size":"20"}]'
    asks = '[{"price":"0.51","size":"15"},{"price":"0.52","size":"90"}]'
    case_a = ("fixture", "1", "book", delay, now, None, None, None, None, None, bids, asks)
    case_b = ("fixture", "2", *case_a[2:])
    a, b = [verify_book(row, now)[0] for row in (case_a, case_b)]
    assert a["best_ask_size"] == "15" and a["total_displayed_ask_size"] == "105"
    counts = summarize_window([a, b], 1)
    assert counts["conditions_both_tokens_same_collector_ms"] == 1
    assert counts["distinct_tokens_with_best_ask_min_shares"] == {"1": 2, "10": 2, "100": 0}
    assert verify_book((*case_a[:4], now - timedelta(milliseconds=1), *case_a[5:]), now)[1] == "one_clock_before_cutoff"
    assert verify_book((*case_a[:-2], asks, bids), now)[1] == "locked_or_crossed"
    assert summarize_window([{**a, "collector_received_ms_after_cutoff": 1000}], 1)["condition_token_pairs"] == 0
    return ["depth_requires_snapshot_and_positive_levels", "simultaneous_tokens_counted_separately",
            "venue_before_cutoff_rejected", "crossed_book_rejected", "window_upper_bound_excluded"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--httpfs-extension", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--horizon", type=int, choices=(300, 900), default=300)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output file")
    events, source_sha = audit["load_events"](args.inventory)
    checks = verify_artificial()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda event: inspect_event(event, args.httpfs_extension, args.horizon), events))
    report = {
        "recorded_at_utc": datetime.now(UTC).isoformat(), "development_roster_sha256": source_sha,
        "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(), "artificial_checks": checks,
        "events": results, "horizon_seconds": args.horizon, "settlement_labels_read": False, "orders_simulated": 0,
        "primary_endpoint_direction": "student_selected_net_strategy_return",
        "historical_execution_verified": False, "formal_protocol_frozen": False,
        "scope": "Direct two-sided snapshots displaying depth within the bounded post-cutoff window.",
        "limitations": ["Displayed size does not establish a hypothetical order would have filled.",
                        "Clock checks use venue event and third-party collector times, not actual researcher receipt.",
                        "Delta records are counted as activity only. No missing depth or queue position is imputed."],
    }
    with args.output.open("x") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    print(json.dumps([(event["date_et"], event["received_messages"], event["by_window"][-1]) for event in results]))


if __name__ == "__main__":
    main()
