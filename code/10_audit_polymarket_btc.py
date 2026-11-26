"""Inspect the April 20–22 Polymarket BTC noon threshold development sample."""

import argparse
import csv
import hashlib
import io
import json
import math
import subprocess
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb


DAYS = tuple(date(2026, 4, day) for day in (20, 21, 22))
REVISION = "62f49f613b7bacbdbea80768644db8a965c1de96"
DATA_CARD = "https://huggingface.co/datasets/TimeSeventeen/Polymarket-v1"
BINANCE = "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1m"
ET = ZoneInfo("America/New_York")
HOURS_BEFORE_REFERENCE = 6
LOOKBACK_HOURS = 6


def get_bytes(url):
    return subprocess.check_output(
        ["curl", "-fsSL", "--max-time", "20", "--max-filesize", "2000000", url]
    )


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def reference_close(day, reference):
    name = f"BTCUSDT-1m-{day}.zip"
    url = f"{BINANCE}/{name}"
    archive = get_bytes(url)
    digest = sha256(archive)
    if digest != get_bytes(url + ".CHECKSUM").decode().split()[0]:
        raise ValueError(f"Binance ZIP hash mismatch for {day}")
    with zipfile.ZipFile(io.BytesIO(archive)) as file:
        with file.open(name.replace(".zip", ".csv")) as member:
            rows = list(csv.reader(io.TextIOWrapper(member, encoding="utf-8")))
    open_us = int(reference.timestamp()) * 1_000_000
    matches = [row for row in rows if int(row[0]) == open_us]
    if len(rows) != 1440 or len(matches) != 1 or int(matches[0][6]) != open_us + 59_999_999:
        raise ValueError(f"Unexpected Binance candle coverage or timestamp unit for {day}")
    return {
        "url": url,
        "checksum_url": url + ".CHECKSUM",
        "sha256": digest,
        "zip_rows": len(rows),
        "open_timestamp_us": open_us,
        "close_timestamp_us": int(matches[0][6]),
        "close_usdt": str(Decimal(matches[0][4])),
    }


def get_contracts(event, day, reference, cutoff, close):
    contracts = {}
    for market in event["markets"]:
        condition = market["conditionId"]
        description = market["description"]
        expected_rule = (
            'Binance 1 minute candle for BTC/USDT 12:00 in the ET timezone (noon)',
            'final "Close" price higher than the price specified in the title',
        )
        if not all(part in description for part in expected_rule):
            raise ValueError(f"Unexpected settlement rule in {market['slug']}")
        if market["negRisk"] or json.loads(market["outcomes"]) != ["Yes", "No"]:
            raise ValueError(f"Unexpected contract type in {market['slug']}")
        if not datetime.fromisoformat(market["startDate"]) < cutoff:
            raise ValueError(f"Market started after the pilot cutoff: {market['slug']}")
        if datetime.fromisoformat(market["endDate"]) != reference:
            raise ValueError(f"Unexpected reference start for {market['slug']}")
        payout = list(map(Decimal, json.loads(market["outcomePrices"])))
        if not (market["closed"] and market["umaResolutionStatus"] == "resolved"
                and payout in ([1, 0], [0, 1])):
            raise ValueError(f"Unexpected resolution state in {market['slug']}")
        if condition in contracts:
            raise ValueError(f"Duplicate condition ID: {condition}")
        strike = Decimal(market["groupItemTitle"].replace(",", ""))
        contracts[condition] = {
            "condition_id": condition,
            "event_date_et": str(day),
            "event_slug": event["slug"],
            "market_slug": market["slug"],
            "threshold_usdt": str(strike),
            "gamma_settled_yes": int(payout[0]),
            "binance_recomputed_yes": int(close > strike),
        }
    return contracts


def read_fills(url, condition_ids, extension):
    with duckdb.connect(config={"threads": 2}) as connection:
        if extension:
            connection.execute("LOAD " + "'" + str(extension).replace("'", "''") + "'")
        connection.execute("SET http_timeout=25")
        connection.execute("SET http_retries=1")
        return connection.execute(
            """
            SELECT condition_id, block_timestamp, usdc_amount, p_event, D,
                   price, outcome_seq, outcome_label, taker_direction,
                   winning_outcome_label, market_slug
            FROM read_parquet(?)
            WHERE condition_id = ANY(?)
            """, [url, list(condition_ids)]
        ).fetchall()


def valid_fill(amount, event_price, side, price, outcome_seq, outcome, taker):
    if not (outcome, outcome_seq) in {("Yes", 1), ("No", 2)} or taker not in {"BUY", "SELL"}:
        return False
    if amount is None or not math.isfinite(amount) or amount <= 0:
        return False
    if event_price is None or price is None or not (0 <= event_price <= 1 and 0 <= price <= 1):
        return False
    normalized_price = price if outcome_seq == 1 else 1 - price
    normalized_side = (1 if outcome_seq == 1 else -1) * (1 if taker == "BUY" else -1)
    return abs(event_price - normalized_price) < 1e-9 and side == normalized_side


def audit_day(day, local_source, extension):
    reference = datetime.combine(day, time(12), ET).astimezone(UTC)
    cutoff = reference - timedelta(hours=HOURS_BEFORE_REFERENCE)
    start = cutoff - timedelta(hours=LOOKBACK_HOURS)
    if start.date() != day or cutoff.date() != day:
        raise ValueError("The pilot lookback must fit in the UTC source partition")
    slug = f"bitcoin-above-on-april-{day.day}"
    gamma_url = f"https://gamma-api.polymarket.com/events/slug/{slug}"
    event_source = get_bytes(gamma_url)
    event = json.loads(event_source)
    if event["slug"] != slug or event["negRisk"]:
        raise ValueError(f"Unexpected event {event['slug']}")
    candle = reference_close(day, reference)
    markets = get_contracts(event, day, reference, cutoff, Decimal(candle['close_usdt']))
    file = f"{day:%Y_%m_%d}.parquet"
    url = f"{DATA_CARD}/resolve/{REVISION}/daily_aligned/{file}"
    fills = read_fills(str(local_source / file) if local_source else url, markets, extension)
    by_market = defaultdict(list)
    for condition, *row in fills:
        by_market[condition].append(row)
    snapshots = []
    labels = []
    invalid_fills = 0
    day_bounds = datetime.combine(day, time(), UTC).timestamp()
    start_ts, cutoff_ts = int(start.timestamp()), int(cutoff.timestamp())
    for condition, market in markets.items():
        rows = by_market[condition]
        seen_labels = sorted({r[8] for r in rows if r[8] is not None})
        labels.append({**market, "archive_winning_labels": seen_labels})
        if any(r[0] is None or not day_bounds <= r[0] < day_bounds + 86400 for r in rows):
            raise ValueError(f"Unexpected source day for {condition}")
        if any(r[9] != market['market_slug'] for r in rows):
            raise ValueError(f"Archive slug differs from Gamma for {condition}")
        window = [r for r in rows if start_ts <= r[0] < cutoff_ts]
        eligible = [(t, amount, price, side) for t, amount, price, side, raw_price,
                    seq, outcome, taker, _, _ in window
                    if valid_fill(amount, price, side, raw_price, seq, outcome, taker)]
        invalid_fills += len(window) - len(eligible)
        seconds = {r[0] for r in eligible}
        latest = max(seconds, default=None)
        latest_fills = [r for r in eligible if r[0] == latest]
        last_weight = math.fsum(r[1] for r in latest_fills)
        mark = math.fsum(r[1] * r[2] for r in latest_fills) / last_weight if last_weight else None
        snapshots.append({
            "condition_id": condition,
            "event_date_et": str(day),
            "event_slug": slug,
            "threshold_usdt": market["threshold_usdt"],
            "window_start_utc": start.isoformat(),
            "cutoff_utc": cutoff.isoformat(),
            "archive_day_fills": len(rows),
            "window_fills": len(window),
            "valid_window_fills": len(eligible),
            "distinct_trade_seconds": len(seconds),
            "window_usdce_notional": math.fsum(r[1] for r in eligible),
            "signed_window_usdce_notional": math.fsum(r[1] * r[3] for r in eligible),
            "latest_trade_second": latest,
            "latest_trade_age_seconds": cutoff_ts - latest if latest is not None else None,
            "latest_second_fills": len(latest_fills),
            "latest_second_usdce_weighted_event_price": mark,
        })
    counts = {
        "contracts": len(markets),
        "archive_day_fills": len(fills),
        "contracts_seen_on_archive_day": sum(bool(s["archive_day_fills"]) for s in snapshots),
        "contracts_with_pre_cutoff_fill": sum(bool(s["valid_window_fills"]) for s in snapshots),
        "contracts_with_two_or_more_trade_seconds": sum(s["distinct_trade_seconds"] >= 2 for s in snapshots),
        "window_invalid_fills": invalid_fills,
        "contracts_tied_on_latest_second": sum(s["latest_second_fills"] > 1 for s in snapshots),
        "gamma_binance_label_mismatches": sum(a["gamma_settled_yes"] != a["binance_recomputed_yes"] for a in labels),
        "contracts_with_archive_winning_label": sum(bool(a["archive_winning_labels"]) for a in labels),
        "archive_gamma_label_mismatches": sum(bool(a["archive_winning_labels"]) and a["archive_winning_labels"] !=
            ["Yes" if a["gamma_settled_yes"] else "No"] for a in labels),
    }
    result = {
        "event_date_et": str(day), "event_slug": slug, "gamma_url": gamma_url,
        "gamma_snapshot_sha256": sha256(event_source), "parquet_url": url,
        "reference_candle": candle, "counts": counts,
        "covered_contract_trade_age_seconds": sorted(s["latest_trade_age_seconds"] for s in snapshots
                                                    if s["latest_trade_age_seconds"] is not None),
    }
    return result, snapshots, labels, event_source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--local-parquets", type=Path, help="Directory of pinned daily_aligned input files")
    parser.add_argument("--httpfs-extension", type=Path, help="Optional path to signed DuckDB httpfs extension")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output directory to preserve the preceding audit")
    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(lambda day: audit_day(day, args.local_parquets, args.httpfs_extension), DAYS))
    args.output.mkdir(parents=True)
    for summary, _, _, event_source in results:
        (args.output / f"gamma_{summary['event_date_et']}.json").write_bytes(event_source)
    for name, rows in (
        ("contract_audit.jsonl", [row for _, snapshots, _, _ in results for row in snapshots]),
        ("settlement_labels.jsonl", [row for _, _, labels, _ in results for row in labels]),
    ):
        (args.output / name).write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    report = {
        "generated_utc": datetime.now(UTC).isoformat(),
        "role": "development-only data audit",
        "data_card": DATA_CARD,
        "dataset_commit": REVISION,
        "query_engine": f"DuckDB {duckdb.__version__}",
        "window": "6 hours of on-chain fills ending strictly before a cutoff 6 hours before the noon ET candle",
        "mark": "USDC.e notional-weighted normalized trade price at the latest valid observed second",
        "limitations": [
            "Current Gamma metadata and historical block timestamps do not certify historical availability or latency.",
            "Rows from the same event share a reference candle; the pilot does not set the evaluation split.",
            "contract_audit.jsonl contains same-day coverage diagnostics; archive_day_fills must never be used as a predictor.",
            "settlement_labels.jsonl and Gamma snapshots are for label auditing only.",
        ],
        "events": [summary for summary, _, _, _ in results],
    }
    (args.output / "coverage.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
