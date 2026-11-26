"""Reconcile settlement labels for the recorded V2 development panel."""

import argparse
import csv
import hashlib
import importlib.util
import io
import json
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo


METADATA_HELPER = Path(__file__).with_name("14_inventory_polymarket_event_metadata.py")
BINANCE = "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1m"
NY = ZoneInfo("America/New_York")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_bound_rows(directory, relative_name):
    receipt_bytes = (directory / "completion.json").read_bytes()
    receipt = json.loads(receipt_bytes)
    payload = (directory / relative_name).read_bytes()
    digest = sha256(payload)
    if digest != receipt["files_sha256"][relative_name]:
        raise ValueError(f"Input has changed since its completion record: {relative_name}")
    binding = {
        "path": str(directory / relative_name), "sha256": digest,
        "receipt_sha256": sha256(receipt_bytes),
    }
    return [json.loads(line) for line in payload.splitlines()], receipt, binding


def get_bytes(url):
    return subprocess.check_output(
        ["curl", "-fsSL", "--max-time", "20", "--max-filesize", "2000000", url]
    )


def reference_candle(day, open_time):
    filename = f"BTCUSDT-1m-{day}.zip"
    url = f"{BINANCE}/{filename}"
    archive = get_bytes(url)
    digest = sha256(archive)
    if digest != get_bytes(url + ".CHECKSUM").decode().split()[0]:
        raise ValueError("Binance Vision checksum mismatch")
    with zipfile.ZipFile(io.BytesIO(archive)) as file:
        with file.open(filename.replace(".zip", ".csv")) as member:
            rows = list(csv.reader(io.TextIOWrapper(member, encoding="utf-8")))
    start_us = int(open_time.timestamp()) * 1_000_000
    matches = [row for row in rows if int(row[0]) == start_us]
    if len(rows) != 1440 or len(matches) != 1 or int(matches[0][6]) != start_us + 59_999_999:
        raise ValueError("Unexpected Binance candle coverage or timestamps")
    close = Decimal(matches[0][4])
    if not close.is_finite() or close <= 0:
        raise ValueError("Invalid Binance reference close")
    return close, {
        "url": url, "checksum_url": url + ".CHECKSUM", "archive_sha256": digest,
        "rows": len(rows), "open_timestamp_utc": open_time.isoformat(),
        "close_timestamp_us": int(matches[0][6]), "close_usdt": str(close),
    }


def audit_day(event, metadata):
    day = event["event_date_et"]
    slug = event["event_slug"]
    reference = datetime.combine(date.fromisoformat(day), time(12), NY).astimezone(UTC)
    earliest = reference + timedelta(minutes=1)
    cutoff = reference - timedelta(hours=6)
    window_start = cutoff - timedelta(hours=6)
    if (metadata.timestamp(event["expected_reference_open_utc"]) != reference
            or metadata.timestamp(event["candidate_cutoff_utc"]) != cutoff
            or metadata.timestamp(event["candidate_window_start_utc"]) != window_start
            or event["gamma_url"] != f"{metadata.GAMMA}/{slug}"):
        raise ValueError("Pinned event identity or UTC schedule does not match the rule")

    live, status = metadata.public_json(event["gamma_url"])
    if live is None:
        raise ValueError(f"Unable to read historical settlement metadata: {status}")
    if (live.get("slug") != slug or metadata.timestamp(live.get("endDate")) != reference
            or live.get("negRisk") is not False):
        raise ValueError("Gamma event identity does not match the pinned group")
    expected = {row["condition_id"]: row for row in event["contracts"]}
    live_markets = live["markets"]
    live_ids = [row["conditionId"].lower() for row in live_markets]
    if len(live_ids) != len(expected) or set(live_ids) != set(expected):
        raise ValueError("Live contract membership changed")

    close, candle = reference_candle(day, reference)
    labels = []
    clocks = []
    for condition, market in zip(live_ids, live_markets, strict=True):
        pinned = expected[condition]
        clause = metadata.rule_clause(market.get("description"))
        fields = metadata.pick_market_fields(market, reference, window_start, cutoff, clause)
        if (fields["metadata_issues"] or any(fields[key] != pinned[key] for key in (
            "market_id", "market_slug", "strike_usdt", "operative_clause_sha256",
        )) or not all(phrase in clause for phrase in (
            'Binance 1 minute candle for BTC/USDT 12:00 in the ET timezone (noon)',
            'final "Close" price higher than the price specified in the title',
        ))):
            raise ValueError(f"Contract identity or rule mismatch: {condition}")
        if market.get("closed") is not True or market.get("umaResolutionStatus") != "resolved":
            raise ValueError(f"No final resolved Gamma settlement for {condition}")
        payout = tuple(Decimal(value) for value in json.loads(market["outcomePrices"]))
        if payout not in ((1, 0), (0, 1)):
            raise ValueError(f"Non-binary Gamma settlement for {condition}")
        tokens = json.loads(market["clobTokenIds"])
        if (len(tokens) != 2 or len(set(tokens)) != 2
                or not all(isinstance(token, str) and token.isdecimal() for token in tokens)):
            raise ValueError(f"Invalid Gamma token ordering metadata: {condition}")
        strike = Decimal(pinned["strike_usdt"])
        yes_label = int(close > strike)
        if yes_label != int(payout[0]):
            raise ValueError(f"Binance reference and Gamma settlement disagree: {condition}")

        identity = {"event_date_et": day, "event_group": slug, "condition_id": condition}
        labels.append({
            **identity, "strike_usdt": str(strike), "binance_close_usdt": str(close),
            "binance_recomputed_yes": yes_label, "gamma_settled_yes": int(payout[0]),
        })
        gamma_closed = metadata.timestamp(market.get("closedTime"))
        if gamma_closed is None or gamma_closed < earliest:
            raise ValueError(f"Missing or premature Gamma closure timestamp: {condition}")
        clocks.append({
            **identity, "reference_candle_end_utc": earliest.isoformat(),
            "gamma_closed_metadata_utc": gamma_closed.isoformat(),
            "verified_consumer_receipt_utc": None,
        })
    timing_evidence = {
        "event_date_et": day, "event_group": slug, "gamma_url": event["gamma_url"],
        "binance": candle, "contracts_matched": len(labels),
        "latest_gamma_closed_metadata_utc": max(row["gamma_closed_metadata_utc"] for row in clocks),
    }
    return labels, clocks, timing_evidence


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, type=Path)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    roster, receipt, panel_binding = read_bound_rows(args.panel.resolve(), "contracts.jsonl")
    inventory, _, inventory_binding = read_bound_rows(
        args.inventory.resolve(), "v2-resolved/event_inventory.jsonl",
    )
    approved = receipt["predeclared_dates_et"]
    events = [row for row in inventory if row["event_date_et"] in approved]
    panel_keys = {(row["event_group"], row["condition_id"]): (
        row["window_start_utc"], row["cutoff_utc"],
    ) for row in roster}
    inventory_keys = {(row["event_slug"], contract["condition_id"]): (
        row["candidate_window_start_utc"], row["candidate_cutoff_utc"],
    ) for row in events for contract in row["contracts"]}
    if ([row["event_date_et"] for row in events] != approved
            or not all(row["metadata_ready"] for row in events)
            or len(panel_keys) != len(roster)
            or len(inventory_keys) != sum(len(row["contracts"]) for row in events)
            or inventory_keys != panel_keys):
        raise ValueError("Development roster and pinned metadata do not match")

    spec = importlib.util.spec_from_file_location("polymarket_metadata", METADATA_HELPER)
    metadata = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(metadata)
    labels = []
    clocks = []
    day_records = []
    failures = []
    args.output.mkdir(parents=True, exist_ok=False)
    with ThreadPoolExecutor(max_workers=3) as executor:
        jobs = [executor.submit(audit_day, event, metadata) for event in events]
        for event, job in zip(events, jobs, strict=True):
            try:
                day_labels, day_clocks, day_record = job.result()
            except (ValueError, KeyError, TypeError, IndexError, ArithmeticError,
                    OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
                failures.append({"event_date_et": event["event_date_et"], "error": str(exc)})
                print(f"{event['event_date_et']} failed: {exc}", flush=True)
            else:
                labels.extend(sorted(day_labels, key=lambda row: row["condition_id"]))
                clocks.extend(sorted(day_clocks, key=lambda row: row["condition_id"]))
                day_records.append(day_record)
                print(f"{event['event_date_et']}: {len(day_labels)} labels reconciled", flush=True)

    write_jsonl(args.output / "settlement_labels.jsonl", labels)
    write_jsonl(args.output / "candidate_label_clock.jsonl", clocks)
    write_jsonl(args.output / "day_sources_evaluator_only.jsonl", day_records)
    verification = {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "development_only": True,
        "inputs": {"panel": panel_binding, "inventory": inventory_binding},
        "metadata_helper_sha256": sha256(METADATA_HELPER.read_bytes()),
        "event_groups_expected": len(events), "event_groups_reconciled": len(day_records),
        "contracts_expected": len(roster), "contracts_reconciled": len(labels),
        "failures": failures,
        "clock_limit": "Gamma metadata and reference boundaries do not demonstrate actual data receipt.",
    }
    (args.output / "verification.json").write_text(json.dumps(verification, indent=2) + "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
