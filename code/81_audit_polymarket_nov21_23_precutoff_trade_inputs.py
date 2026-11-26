import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
from subprocess import CalledProcessError
from time import sleep
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.compute as pc


BASE_PATH = Path(__file__).with_name("73_audit_polymarket_nov24_precutoff_trade_inputs.py")
BASE = runpy.run_path(str(BASE_PATH))
SOURCE, PROJECT, ROOT = (BASE[key] for key in ("SOURCE", "PROJECT", "ROOT"))
COLUMNS = BASE["COLUMNS"]
CATALOG = ROOT / "polymarket_nov21_23_precutoff_manifest_20261126"
CALIBRATION = ROOT / "polymarket_nov24_precutoff_trade_inputs_20261126"
ROSTER = BASE["ROSTER"]
DATES = ("2026-11-21", "2026-11-22", "2026-11-23")
HOUR = timedelta(hours=1)
DAY_BYTE_CAP = 16 * 1024 * 1024
PART_PAUSE_SECONDS = 0.7


class DayBudgetExhausted(ValueError):
    pass


class DayRanges(PROJECT["BoundedRanges"]):
    def __init__(self, budget):
        super().__init__()
        self.budget = budget

    def read(self, part, url, identity, offset, length, purpose):
        if self.budget["requested"] + length > DAY_BYTE_CAP:
            raise DayBudgetExhausted("The next exact range would exceed the date's shared 16 MiB request budget")
        before = self.bytes_requested
        try:
            return super().read(part, url, identity, offset, length, purpose)
        finally:
            self.budget["requested"] += self.bytes_requested - before


def digest(data):
    return sha256(data).hexdigest()


def load_inputs():
    bindings = {}
    baseline_path = CALIBRATION / "completion.json"
    baseline = baseline_path.read_bytes()
    baseline_hashes = json.loads(baseline)["runner_files_sha256"]
    for name, expected in baseline_hashes.items():
        if digest(Path(name).read_bytes()) != expected:
            raise ValueError(f"Previously completed Nov24 projection dependency changed: {name}")
    bindings[str(baseline_path)] = digest(baseline)
    static = json.loads(BASE["bound_input"](ROSTER, "event_rosters.json", bindings))
    evidence = [json.loads(line) for line in BASE["bound_input"](CATALOG, "hour_coverage.jsonl", bindings).splitlines()]
    if len(evidence) != 18 or {row["event_date_et"] for row in evidence} != set(DATES):
        raise ValueError("The bound manifest evidence must cover exactly the 18 requested hours")
    result = {}
    for date in DATES:
        event, = [row for row in static if row["event_date_et"] == date]
        start = datetime.fromisoformat(f"{date}T05:00:00+00:00")
        cutoff = datetime.fromisoformat(f"{date}T11:00:00+00:00")
        conditions = {bytes.fromhex(row["condition_id"][2:]): row for row in event["contracts"]}
        tokens = {int(row[f"{side}_asset_id"]) for row in event["contracts"] for side in ("yes", "no")}
        hours = [row for row in evidence if row["event_date_et"] == date]
        expected = [((start + index * HOUR).isoformat(), (start + (index + 1) * HOUR).isoformat()) for index in range(6)]
        if (event["rule_status"] != "exact_later_rule" or datetime.fromisoformat(event["diagnostic_cutoff_utc"]) != cutoff
                or len(event["contracts"]) != 11 or len(conditions) != 11 or len(tokens) != 22
                or not all(len(key) == 32 for key in conditions) or not all(0 < token < 2**256 for token in tokens)
                or [(row["hour_start_utc"], row["hour_end_utc"]) for row in hours] != expected
                or any(row["diagnostic_cutoff_utc"] != cutoff.isoformat() or row["event_slug"] != event["event_slug"]
                       or row["bound_conditions"] != 11 or row["bound_outcome_tokens"] != 22 for row in hours)):
            raise ValueError(f"Unbound static roster, manifest cohort or UTC window for {date}")
        result[date] = {"start": start, "cutoff": cutoff, "conditions": conditions, "hours": hours}
    return result, bindings


def trade_row(row, contract, start, cutoff, hour_start):
    venue, lag = row["timestamp"], row["recv_lag_ms"]
    if not isinstance(venue, datetime) or venue.utcoffset() != timedelta(0) or type(lag) is not int:
        return "missing_or_invalid_clock", None
    receive = venue + timedelta(milliseconds=lag)
    if not hour_start <= receive < min(hour_start + HOUR, cutoff):
        return "outside_pinned_receive_hour", None
    if not start <= venue <= receive < cutoff:
        return "venue_before_window_or_after_receive", None
    token_sides = {int(contract[f"{side}_asset_id"]).to_bytes(32, "big"): side for side in ("yes", "no")}
    asset = row["asset_id"]
    if asset not in token_sides:
        return "unknown_token", None
    tx = row["transaction_hash"]
    if not isinstance(tx, bytes) or len(tx) != 32 or not any(tx):
        return "missing_transaction_hash", None
    price, size = row["price"], row["size"]
    if (not isinstance(price, Decimal) or not price.is_finite() or not 0 < price < 1
            or not isinstance(size, Decimal) or not size.is_finite() or size <= 0):
        return "invalid_reported_price_or_size", None
    if row["side"] not in ("BUY", "SELL"):
        return "invalid_reported_side", None
    if type(row["row_ordinal"]) is not int or row["row_ordinal"] < 0:
        raise ValueError("Eligible trade message lacks a source ordinal")
    return "eligible", {"condition_id": contract["condition_id"], "strike_usdt": contract["strike_usdt"],
                        "asset_id": str(int.from_bytes(asset, "big")), "token_side": token_sides[asset],
                        "venue_at_utc": venue.isoformat(), "received_at_utc": receive.isoformat(), "recv_lag_ms": lag,
                        "transaction_hash": "0x" + tx.hex(), "row_ordinal": row["row_ordinal"],
                        "reported_token_price": str(price), "reported_token_size": str(size), "reported_side": row["side"]}


def lean_parts(hour):
    parsed = urlsplit(hour["manifest_url"])
    started = datetime.fromisoformat(hour["hour_start_utc"])
    if (parsed.scheme != "https" or parsed.netloc != "dl.pendulumflow.com" or parsed.query or parsed.fragment
            or parsed.path != started.strftime("/v3.1/%Y-%m-%d/%H/%Y-%m-%dT%H.manifest.json")):
        raise ValueError("The bound archive manifest is outside the exact official hour scope")
    files = [row for row in hour["crypto_files"] if row["role"] == "lean"]
    if not files or len({row["file"] for row in files}) != len(files):
        raise ValueError("The published manifest has absent or repeated lean objects")
    for row in files:
        tag, part = row["sub_tag"], row["part"]
        if tag not in (None, "bitcoin") or row["category"] != "crypto" or (part is not None and (type(part) is not int or part <= 0)):
            raise ValueError("Unexpected lean archive partition")
        unit = "" if tag is None else ".bitcoin"
        piece = "" if part is None else f".p{part}"
        if (row["file"] != f"{hour['hour_utc']}.crypto{unit}{piece}.parquet" or type(row["bytes"]) is not int
                or row["bytes"] <= 0 or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
            raise ValueError("Unexpected lean archive object identity")
    return files


def scan_part(hour, entry, event, budget):
    reader = DayRanges(budget)
    filename = entry["file"]
    url = hour["manifest_url"].rsplit("/", 1)[0] + "/" + filename
    identity_fields = {"size": entry["bytes"], "sha256": entry["sha256"]}
    result = {"file": filename, "source_sha256": entry["sha256"], "archive_url": url, "range_reads": reader.reads}
    rows, exclusions = [], Counter()
    try:
        head = SOURCE["archive_head"](url, identity_fields)
        result["object_identity"] = head
        try:
            table, groups = PROJECT["projection"](reader, filename, url, head, COLUMNS,
                                                   lambda metadata: BASE["candidate_groups"](metadata, event["conditions"]))
        except BASE["EmptyProjection"]:
            groups = []
        else:
            condition_values = pa.array(list(event["conditions"]), type=pa.binary())
            native = table.filter(pc.is_in(table["market"].cast(pa.binary()), value_set=condition_values))
            hour_start = datetime.fromisoformat(hour["hour_start_utc"])
            for row in native.to_pylist():
                if row["event_type"] != "last_trade_price":
                    raise ValueError("The scoped print projection contains another event type")
                status, record = trade_row(row, event["conditions"][row["market"]], event["start"], event["cutoff"], hour_start)
                exclusions[status] += 1
                if record is not None:
                    rows.append({**record, "event_date_et": hour["event_date_et"], "archive_file": filename,
                                 "archive_object_sha256": entry["sha256"], "hour_utc": hour["hour_utc"],
                                 "manifest_generation": hour["manifest_generation"]})
        if SOURCE["archive_head"](url, identity_fields) != head:
            raise ValueError("The lean object changed during projected reading")
        result.update(state="verified_projection", trade_groups_read=groups, counts=dict(exclusions))
    except (ValueError, KeyError, TypeError, OSError, CalledProcessError, OverflowError, pa.ArrowException) as error:
        stderr = getattr(error, "stderr", None)
        message = stderr.decode(errors="replace").strip() if isinstance(stderr, bytes) else str(error)
        limited = bool(re.search(r"\b(?:HTTP|error)\D{0,16}(?:401|403|429)\b", message, flags=re.I))
        missing = bool(re.search(r"\b(?:HTTP|error)\D{0,16}404\b", message, flags=re.I))
        result.update(state="unverified", reason=f"{type(error).__name__}: {message[:500]}", counts=None,
                      stop_day=isinstance(error, DayBudgetExhausted), stop_access=limited,
                      transport_failure=isinstance(error, CalledProcessError) and not (missing or limited))
        rows = []
    result.update(range_bytes_requested=reader.bytes_requested,
                  range_bytes_received=sum(row.get("bytes_received", 0) for row in reader.reads))
    return rows, result


def summarize(event, rows, hours):
    by_condition, by_transaction, content = defaultdict(list), defaultdict(set), Counter()
    print_fields = ("condition_id", "asset_id", "venue_at_utc", "reported_token_price",
                    "reported_token_size", "reported_side", "transaction_hash")
    for row in rows:
        by_condition[row["condition_id"]].append(row)
        key = tuple(row[field] for field in print_fields)
        content[key] += 1
        by_transaction[row["transaction_hash"]].add(key)
    ordinals = Counter((row["hour_utc"], row["row_ordinal"]) for row in rows)
    collisions = sum(count - 1 for count in ordinals.values())
    complete = all(hour["projection_complete"] for hour in hours) and collisions == 0
    condition_summary = []
    for item in sorted(event["conditions"].values(), key=lambda row: Decimal(row["strike_usdt"])):
        items = by_condition[item["condition_id"]]
        latest = max((datetime.fromisoformat(row["received_at_utc"]) for row in items), default=None)
        sides = Counter(row["token_side"] for row in items)
        quantity_by_side = {side: str(sum((Decimal(row["reported_token_size"]) for row in items
                                         if row["token_side"] == side), Decimal(0))) for side in sides}
        condition_summary.append({"condition_id": item["condition_id"], "strike_usdt": item["strike_usdt"],
                                  "hour_coverage_complete": complete, "eligible_rows": len(items),
                                  "eligible_rows_by_token": dict(sides), "observed_share_quantity_by_token": quantity_by_side,
                                  "distinct_transactions": len({row["transaction_hash"] for row in items}),
                                  "occupied_receive_seconds": len({row["received_at_utc"][:19] for row in items}),
                                  "latest_received_at_utc": latest.isoformat() if latest else None,
                                  "latest_receive_age_at_cutoff_seconds": (event["cutoff"] - latest).total_seconds() if latest else None})
    return condition_summary, {"hour_coverage_complete": complete, "verified_hours": sum(hour["projection_complete"] for hour in hours),
                              "eligible_trade_messages": len(rows), "distinct_transaction_hashes": len(by_transaction),
                              "exact_content_excess_rows": sum(count - 1 for count in content.values()),
                              "same_hash_distinct_content_groups": sum(len(items) > 1 for items in by_transaction.values()),
                              "repeated_hour_ordinal_rows": collisions,
                              "conditions_with_eligible_messages": sum(row["eligible_rows"] > 0 for row in condition_summary),
                              "conditions_with_both_tokens_observed": sum(len(row["eligible_rows_by_token"]) == 2 for row in condition_summary)}


def artificial_clock_checks():
    start = datetime(2000, 1, 2, 5, tzinfo=UTC)
    cutoff = start + 6 * HOUR
    unit = timedelta(milliseconds=1)
    contract = {"condition_id": "0x" + "ab" * 32, "strike_usdt": "64000", "yes_asset_id": "1", "no_asset_id": "2"}
    row = {"asset_id": (1).to_bytes(32, "big"), "timestamp": start, "recv_lag_ms": 0,
           "transaction_hash": b"x" * 32, "row_ordinal": 0, "price": Decimal("0.4"), "size": Decimal("1"), "side": "BUY"}
    cases = {"include_start": (row, start, "eligible"),
             "exclude_prior_date_venue": ({**row, "timestamp": start - timedelta(days=1), "recv_lag_ms": 86_400_001}, start, "venue_before_window_or_after_receive"),
             "exclude_prior_window_even_if_received_at_start": ({**row, "timestamp": start - unit, "recv_lag_ms": 1}, start, "venue_before_window_or_after_receive"),
             "exclude_receive_at_cutoff": ({**row, "timestamp": cutoff - unit, "recv_lag_ms": 1}, cutoff - HOUR, "outside_pinned_receive_hour"),
             "exclude_next_partition_receive": ({**row, "timestamp": start + HOUR - unit, "recv_lag_ms": 1}, start, "outside_pinned_receive_hour"),
             "exclude_venue_after_receive": ({**row, "timestamp": start + unit, "recv_lag_ms": -1}, start, "venue_before_window_or_after_receive"),
             "include_prior_hour_venue_in_session_if_receive_matches_partition": ({**row, "timestamp": start + HOUR - unit, "recv_lag_ms": 1}, start + HOUR, "eligible")}
    for name, (message, partition, expected) in cases.items():
        actual, _ = trade_row(message, contract, start, cutoff, partition)
        if actual != expected:
            raise AssertionError(f"Artificial clock boundary failed: {name}")
    return list(cases)


def run(output):
    events, inputs = load_inputs()
    artificial = artificial_clock_checks()
    output.mkdir(parents=True, exist_ok=False)
    raw, all_parts, all_hours, conditions, days = [], [], [], [], []
    halt_access = False
    failures = 0
    attempts = 0
    for date, event in events.items():
        day_rows, hours = [], []
        budget = {"requested": 0}
        stop_day = False
        for hour in event["hours"]:
            parts = []
            known = hour["manifest_state"] == "published_crypto_pair"
            for entry in lean_parts(hour) if known else []:
                if halt_access or stop_day:
                    state = "unvisited_after_source_stop" if halt_access else "unvisited_after_day_byte_cap"
                    part = {"file": entry["file"], "source_sha256": entry["sha256"], "state": state,
                            "counts": None, "range_bytes_requested": 0, "range_bytes_received": 0}
                else:
                    if attempts:
                        sleep(PART_PAUSE_SECONDS)
                    attempts += 1
                    rows, part = scan_part(hour, entry, event, budget)
                    failures = failures + 1 if part.get("transport_failure") else 0
                    halt_access = part.get("stop_access", False) or failures >= 2
                    stop_day = part.get("stop_day", False)
                    day_rows.extend(rows)
                part.update(event_date_et=date, hour_utc=hour["hour_utc"], manifest_generation=hour["manifest_generation"],
                            manifest_sha256=hour["manifest_sha256"])
                parts.append(part)
                all_parts.append(part)
            hour_record = {key: hour[key] for key in ("event_date_et", "hour_utc", "hour_start_utc", "hour_end_utc",
                                                      "manifest_generation", "manifest_sha256", "manifest_state", "capture_metadata")}
            verified = bool(parts) and all(part["state"] == "verified_projection" for part in parts)
            hour_record.update(projection_complete=verified, part_states=dict(Counter(part["state"] for part in parts)),
                               manifest_unknown_reason=hour["unknown_reason"])
            hours.append(hour_record)
            print(hour["hour_utc"], "verified", verified, "retained", len(day_rows), flush=True)
        day_rows.sort(key=lambda row: (row["received_at_utc"], row["hour_utc"], row["row_ordinal"], row["archive_file"]))
        exact_conditions, totals = summarize(event, day_rows, hours)
        raw.extend(day_rows)
        all_hours.extend(hours)
        conditions.extend({"event_date_et": date, **row} for row in exact_conditions)
        days.append({"event_date_et": date, **totals, "start_inclusive_utc": event["start"].isoformat(),
                     "cutoff_exclusive_utc": event["cutoff"].isoformat(), "range_bytes_requested": budget["requested"]})
    paths = {"archive_trade_rows.jsonl": raw, "condition_trade_coverage.json": conditions,
             "date_trade_coverage.json": days, "part_receipts.json": all_parts, "hour_checks.json": all_hours}
    for name, data in paths.items():
        if name.endswith(".jsonl"):
            BASE["jsonl"](output / name, data)
        else:
            SOURCE["write_json"](output / name, data)
    complete = all(day["hour_coverage_complete"] for day in days)
    report = {"status": "completed" if complete else "partial", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "fixed_dates_et": DATES, "requested_hours": len(all_hours),
              "verified_hours": sum(hour["projection_complete"] for hour in all_hours),
              "part_states": dict(Counter(row["state"] for row in all_parts)), "parts_attempted": attempts,
              "eligible_trade_messages": len(raw), "range_bytes_requested": sum(day["range_bytes_requested"] for day in days),
              "day_byte_cap": DAY_BYTE_CAP, "per_part_byte_cap": PROJECT["BYTE_CAP"], "retries": 0,
              "input_files_sha256": inputs, "runner_sha256": digest(Path(__file__).read_bytes()),
              "files_sha256": {name: digest((output / name).read_bytes()) for name in paths},
              "artificial_clock_checks": artificial, "development_only": True, "trade_direction_inferred": False,
              "settlement_outcomes_read": False, "opening_state_read": False, "strategy_runs": 0, "orders_placed": 0,
              "limits": ["Native token prices, sizes, raw side, timestamp and ordinal are preserved without a side inference or deduplication.",
                         "Condition volume sums are observed-row shares and can include repeated prints. They are not canonical turnover.",
                         "A complete projection establishes the examined objects and columns, not actual market-level capture completeness, local receipt or continuous executable depth.",
                         "Unknown or unvisited partitions remain directly identifiable in the part and hour receipts."]}
    SOURCE["write_json"](output / "completion.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_nov21_23_precutoff_trade_inputs_20261126")
    run(parser.parse_args().output)
