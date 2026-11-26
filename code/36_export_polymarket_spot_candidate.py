import argparse
import io
import json
import subprocess
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo


BINANCE = "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1m"
SOURCE_DOCS = "https://github.com/binance/binance-public-data"
MINUTE_US = 60_000_000
DAY_MINUTES = 1440
NY = ZoneInfo("America/New_York")
SHANGHAI = ZoneInfo("Asia/Shanghai")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
EXPECTED_DATES = tuple((date(2026, 4, 29) + timedelta(days=offset)).isoformat() for offset in range(14))
COLUMNS = ("open_time_us", "archive_close_time_us", "open_usdt", "high_usdt", "low_usdt", "close_usdt", "base_volume_btc")


def digest(content):
    return sha256(content).hexdigest()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def read_bound(root, receipt, relative_path):
    content = (root / relative_path).read_bytes()
    if digest(content) != receipt["files_sha256"][relative_path]:
        raise ValueError(f"Source hash mismatch: {root / relative_path}")
    return content


def utc_time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError(f"Expected UTC timestamp: {value}")
    return stamp.astimezone(UTC)


def epoch_us(stamp):
    delta = stamp - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def load_windows(bridge, shared):
    bridge_receipt_payload = (bridge / "completion.json").read_bytes()
    shared_receipt_payload = (shared / "completion.json").read_bytes()
    bridge_receipt = json.loads(bridge_receipt_payload)
    shared_receipt = json.loads(shared_receipt_payload)
    roster_payload = read_bound(bridge, bridge_receipt, "prediction/decision_roster.jsonl")
    ledger_payload = read_bound(bridge, bridge_receipt, "prediction/prediction_input_binding.json")
    shared_payload = read_bound(shared, shared_receipt, "local_pairing_manifest.json")
    ledger, manifest = json.loads(ledger_payload), json.loads(shared_payload)
    binding = ledger["binding"]
    if (binding["schema"] != "polymarket_v2_reported_notional_v1"
            or binding["evaluator_data_read"] is not False
            or manifest["outcome_files_read"] is not False
            or manifest["evaluation_split_selected"] is not False
            or digest(canonical_json(binding)) != ledger["ledger_id"]
            or digest(roster_payload) != binding["decision_roster_sha256"]
            or any(ledger["ledger_id"] != source for source in (
                manifest["input_ledger_id"], shared_receipt["input_ledger_id"],
                bridge_receipt["actual_inputs"]["input_ledger_id"],
            ))
            or binding["source_hashes"]["observations.jsonl"] != manifest["original_observations_sha256"]
            or manifest["counts"] != shared_receipt["counts"]):
        raise ValueError("Prediction roster, ledger and shared input manifest do not match")

    groups = defaultdict(list)
    seen = set()
    for line in roster_payload.splitlines():
        row = json.loads(line)
        condition = row["condition_id"]
        if condition in seen:
            raise ValueError("Duplicate condition in the prediction roster")
        seen.add(condition)
        groups[row["event_group"]].append(row)
    dates = tuple(entry["event_date_et"] for entry in manifest["events"])
    event_groups = [entry["event_group"] for entry in manifest["events"]]
    if (dates != EXPECTED_DATES or len(event_groups) != len(groups) or set(event_groups) != set(groups)
            or len(seen) != binding["counts"]["decisions"] or len(seen) != manifest["counts"]["cases"]
            or len(groups) != binding["counts"]["event_groups"] or len(groups) != manifest["counts"]["event_groups"]):
        raise ValueError("Only the 14 registered development events are eligible for this export")

    windows = []
    for index, entry in enumerate(manifest["events"], start=1):
        group, day = entry["event_group"], entry["event_date_et"]
        decisions = groups[group]
        file = f"inputs/event_{index:03d}.json"
        expected_conditions = set(entry["case_to_condition"].values())
        if (entry["file"] != file.rsplit("/", 1)[-1]
                or entry["file_sha256"] != shared_receipt["files_sha256"][file]
                or entry["cases"] != len(decisions) or len(expected_conditions) != len(decisions)
                or expected_conditions != {row["condition_id"] for row in decisions}):
            raise ValueError(f"Case mapping differs from the prediction roster for {group}")
        start = utc_time(decisions[0]["window_start_utc"])
        cutoff = utc_time(entry["decision_time_utc"])
        if (start.date() != date.fromisoformat(day) or cutoff.date() != start.date()
                or start.second or start.microsecond or cutoff.second or cutoff.microsecond
                or cutoff - start != timedelta(hours=6)
                or cutoff.astimezone(NY).date().isoformat() != day
                or any(row["event_date_et"] != day or utc_time(row["window_start_utc"]) != start
                       or utc_time(row["decision_time_utc"]) != cutoff for row in decisions)):
            raise ValueError(f"Inconsistent or unsupported archive window for {group}")
        windows.append((day, group, start, cutoff, len(decisions), index))

    return windows, {
        "input_ledger_id": ledger["ledger_id"],
        "bridge_receipt_sha256": digest(bridge_receipt_payload),
        "decision_roster_sha256": digest(roster_payload),
        "prediction_binding_sha256": digest(ledger_payload),
        "shared_receipt_sha256": digest(shared_receipt_payload),
        "shared_pairing_manifest_sha256": digest(shared_payload),
    }


def get_bytes(url):
    return subprocess.check_output(["curl", "-fsSL", "--max-time", "20", "--max-filesize", "2000000", url])


def get_verified_archive(url):
    checksum = get_bytes(url + ".CHECKSUM")
    fields = checksum.decode("ascii").split()
    if (len(fields) != 2 or fields[1].lstrip("*") != url.rsplit("/", 1)[-1]
            or len(fields[0]) != 64 or any(ch not in "0123456789abcdef" for ch in fields[0])):
        raise ValueError(f"Unexpected Binance checksum record: {url}")
    archive = get_bytes(url)
    if digest(archive) != fields[0]:
        raise ValueError(f"Binance archive checksum mismatch: {url}")
    return archive, fields[0], digest(checksum)


def read_time_fields(line):
    separator = line.index(b",")
    open_us = int(line[:separator])
    for _ in range(5):
        separator = line.index(b",", separator + 1)
    close_us = int(line[separator + 1:line.index(b",", separator + 1)])
    return open_us, close_us


def read_ohlcv(line):
    fields = [value.decode("ascii") for value in line.split(b",", 6)[1:6]]
    op, high, low, close, volume = map(Decimal, fields)
    if (not all(value.is_finite() for value in (op, high, low, close, volume))
            or low <= 0 or not low <= min(op, close) <= max(op, close) <= high or volume < 0):
        raise ValueError("Invalid in-window Binance OHLCV")
    return fields


def verify_window(rows, start_us, cutoff_us):
    for open_us, close_us, *_ in rows:
        if open_us < start_us or close_us >= cutoff_us:
            raise ValueError("Candle falls outside the start-inclusive, close-strict window")
    expected = range(start_us, cutoff_us, MINUTE_US)
    if (len(rows) != len(expected)
            or any(row[:2] != [open_us, open_us + MINUTE_US - 1]
                   for row, open_us in zip(rows, expected, strict=True))):
        raise ValueError("Missing, misaligned or unordered candles inside the candidate window")


def verify_boundary_rejections():
    start = MINUTE_US
    cutoff = 3 * MINUTE_US
    rows = [[stamp, stamp + MINUTE_US - 1] for stamp in range(start, cutoff, MINUTE_US)]
    verify_window(rows, start, cutoff)
    cases = {
        "open_before_window_start": [[0, MINUTE_US - 1], rows[-1]],
        "archive_close_equal_to_cutoff": [rows[0], [rows[-1][0], cutoff]],
    }
    for name, rejected in cases.items():
        try:
            verify_window(rejected, start, cutoff)
        except ValueError as error:
            if not str(error).startswith("Candle falls outside"):
                raise
        else:
            raise ValueError(f"Unexpectedly accepted boundary check: {name}")
    return list(cases)


def scan_day(window):
    day, group, start, cutoff, contracts, index = window
    filename = f"BTCUSDT-1m-{day}"
    url = f"{BINANCE}/{filename}.zip"
    archive, archive_hash, checksum_hash = get_verified_archive(url)
    rows = []
    midnight_us = epoch_us(datetime.combine(date.fromisoformat(day), time(), UTC))
    start_us, cutoff_us = epoch_us(start), epoch_us(cutoff)
    day_count = 0
    with zipfile.ZipFile(io.BytesIO(archive)) as zip_file:
        with zip_file.open(filename + ".csv") as handle:
            for line in handle:
                open_us, close_us = read_time_fields(line)
                if open_us != midnight_us + day_count * MINUTE_US or close_us != open_us + MINUTE_US - 1:
                    raise ValueError(f"Unexpected daily time keys for {day}")
                day_count += 1
                if start_us <= open_us and close_us < cutoff_us:
                    rows.append([open_us, close_us, *read_ohlcv(line)])
    if day_count != DAY_MINUTES:
        raise ValueError(f"Unexpected daily row count for {day}")
    verify_window(rows, start_us, cutoff_us)
    package = canonical_json({
        "schema": "polymarket_v2_candidate_binance_spot_ohlcv_v1",
        "role": "retrospective development candidate only",
        "event_group": group, "window_start_utc": start.isoformat(), "candidate_cutoff_utc": cutoff.isoformat(),
        "columns": list(COLUMNS), "ohlcv": rows,
    }) + b"\n"
    metadata = {
        "file": f"spot_events/event_{index:03d}.json", "file_sha256": digest(package), "bytes": len(package),
        "event_date_et": day, "event_group": group, "contracts": contracts,
        "window_start_utc": start.isoformat(), "candidate_cutoff_utc": cutoff.isoformat(),
        "source_archive_url": url, "published_checksum_url": url + ".CHECKSUM",
        "source_archive_sha256": archive_hash, "published_checksum_file_sha256": checksum_hash,
        "archive_time_keys_checked": day_count, "archive_ohlcv_rows_parsed": len(rows),
        "outside_window_ohlcv_rows_parsed": 0,
        "last_archive_close_us": rows[-1][1], "last_bar_completion_equals_cutoff": rows[-1][1] + 1 == cutoff_us,
    }
    return package, metadata


def export(bridge, shared, output):
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing output: {output}")
    windows, source_binding = load_windows(bridge, shared)
    boundary_checks = verify_boundary_rejections()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(scan_day, windows))
    entries = [entry for _, entry in results]
    minutes = sum(entry["archive_ohlcv_rows_parsed"] for entry in entries)
    if (minutes != 14 * 360 or not all(entry["archive_ohlcv_rows_parsed"] == 360 for entry in entries)
            or not all(entry["last_bar_completion_equals_cutoff"] for entry in entries)):
        raise ValueError("Unexpected aggregate pre-cutoff spot coverage")

    manifest = {
        "role": "Unadmitted candidate spot input for exposed Polymarket V2 development groups only",
        **source_binding, "asset": "Binance spot BTCUSDT", "frequency": "1m", "source_documentation": SOURCE_DOCS,
        "candidate_field_order": list(COLUMNS), "events": entries,
        "windows": len(entries), "pre_cutoff_ohlcv_rows": minutes,
        "daily_archives_verified_against_published_checksums": len(entries),
        "daily_time_keys_examined": sum(entry["archive_time_keys_checked"] for entry in entries),
        "outside_window_ohlcv_rows_parsed": 0,
        "boundary_checks_rejected": boundary_checks,
        "clock_interpretation": [
            "Archive close timestamps are the last microsecond within the bar. Bars open at or after the window start and must have archive_close_time_us strictly below the cutoff.",
            "The final included bar completes exactly at the candidate cutoff in all events. Its archive OHLCV is known retrospectively; the archive clock does not establish when a contemporaneous consumer could first observe those data.",
            "Binance publishes daily files the next day. The ZIP download is historical evidence only, not a verified live feed or availability record.",
        ],
        "outcomes_read": False, "derived_features_created": False,
        "admitted_to_shared_packet": False, "point_in_time_availability_verified": False,
        "formal_protocol_frozen": False, "evaluation_split_selected": False, "primary_endpoint": None,
    }

    output.mkdir(parents=True, exist_ok=False)
    (output / "spot_events").mkdir()
    hashes = {}
    for package, entry in results:
        with (output / entry["file"]).open("xb") as handle:
            handle.write(package)
        hashes[entry["file"]] = entry["file_sha256"]
    with (output / "spot_candidate_manifest.json").open("xb") as handle:
        payload = canonical_json(manifest) + b"\n"
        handle.write(payload)
        hashes["spot_candidate_manifest.json"] = digest(payload)
    recorded = datetime.now(UTC)
    runner = Path(__file__).resolve()
    receipt = {
        "recorded_at_utc": recorded.isoformat(), "recorded_at_shanghai": recorded.astimezone(SHANGHAI).isoformat(),
        "state": "checksum_verified_spot_candidate_only",
        "runner": str(runner), "runner_sha256": digest(runner.read_bytes()),
        "source_bridge": str(bridge / "completion.json"), "source_shared_inputs": str(shared / "completion.json"),
        "source_binding": source_binding, "files_sha256": hashes,
        "counts": {name: manifest[name] for name in (
            "windows", "pre_cutoff_ohlcv_rows", "daily_archives_verified_against_published_checksums",
            "daily_time_keys_examined", "outside_window_ohlcv_rows_parsed",
        )},
        "boundary_checks_rejected": boundary_checks, "clock_interpretation": manifest["clock_interpretation"],
        "primary_endpoint": None, "outcomes_read": False, "derived_features_created": False,
        "shared_packet_modified": False, "point_in_time_availability_verified": False,
        "formal_protocol_frozen": False, "model_fits": 0, "formal_scoring_runs": 0, "strategy_runs": 0,
        "llm_calls": 0, "paid_api_calls": 0, "brokerage_orders": 0,
    }
    with (output / "completion.json").open("x", encoding="utf-8") as handle:
        json.dump(receipt, handle, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")
    return receipt


def main():
    parser = argparse.ArgumentParser()
    for option in ("bridge", "shared-inputs", "output"):
        parser.add_argument(f"--{option}", required=True, type=Path)
    args = parser.parse_args()
    receipt = export(args.bridge.resolve(), args.shared_inputs.resolve(), args.output.resolve())
    print(canonical_json(receipt["counts"]).decode())


if __name__ == "__main__":
    main()
