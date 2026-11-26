import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError

import pyarrow as pa
import pyarrow.compute as pc


HERE = Path(__file__).resolve().parent
PROJECT_PATH = HERE / "63_audit_polymarket_nov20_book_witnesses.py"
PROJECT = runpy.run_path(str(PROJECT_PATH))
SOURCE, ROOT = PROJECT["SOURCE"], PROJECT["ROOT"]
MANIFESTS = ROOT / "polymarket_nov24_precutoff_manifest_20261126"
ROSTER = ROOT / "polymarket_post_fee_threshold_identity_20261126"
OUTPUT = ROOT / "polymarket_nov24_precutoff_trade_inputs_20261126"
DAY = "2026-11-24"
START = datetime.fromisoformat(f"{DAY}T05:00:00+00:00")
CUTOFF = datetime.fromisoformat(f"{DAY}T11:00:00+00:00")
HOUR = timedelta(hours=1)
COLUMNS = ("event_type", "market", "asset_id", "timestamp", "recv_lag_ms", "transaction_hash",
           "row_ordinal", "price", "size", "side")


class EmptyProjection(ValueError):
    pass


def bound_input(directory, filename, bindings):
    receipt_path, path = directory / "completion.json", directory / filename
    receipt_bytes, payload = receipt_path.read_bytes(), path.read_bytes()
    receipt = json.loads(receipt_bytes)
    if receipt["files_sha256"][filename] != sha256(payload).hexdigest():
        raise ValueError(f"The retained {filename} differs from its completion receipt")
    bindings.update({str(receipt_path): sha256(receipt_bytes).hexdigest(), str(path): sha256(payload).hexdigest()})
    return payload


def elapsed_inputs(bindings):
    roster = json.loads(bound_input(ROSTER, "event_rosters.json", bindings))
    coverage = bound_input(MANIFESTS, "hour_coverage.jsonl", bindings)
    event, = (row for row in roster if row["event_date_et"] == DAY)
    contracts = {bytes.fromhex(row["condition_id"][2:]): row for row in event["contracts"]}
    tokens = [int(row[f"{side}_asset_id"]) for row in contracts.values() for side in ("yes", "no")]
    if (len(event["contracts"]) != 11 or len(contracts) != 11 or len(set(tokens)) != 22
            or any(len(key) != 32 for key in contracts) or any(not 0 < token < 2**256 for token in tokens)
            or event["rule_status"] != "exact_later_rule"
            or datetime.fromisoformat(event["diagnostic_cutoff_utc"]) != CUTOFF):
        raise ValueError("Unverified event, condition roster, token roster or diagnostic cutoff")
    hours = [json.loads(line) for line in coverage.splitlines()]
    expected = [((START + index * HOUR).isoformat(), (START + (index + 1) * HOUR).isoformat())
                for index in range((CUTOFF - START) // HOUR)]
    observed = [(row["hour_start_utc"], row["hour_end_utc"]) for row in hours]
    if observed != expected or any(row["diagnostic_cutoff_utc"] != CUTOFF.isoformat() for row in hours):
        raise ValueError("The bound source hours do not match the diagnostic interval")
    return contracts, hours


def candidate_groups(metadata, conditions):
    relevant = []
    for index in range(metadata.num_row_groups):
        group = metadata.row_group(index)
        columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        kind = columns["event_type"].statistics
        if kind is None or not kind.has_min_max:
            raise ValueError("A row group lacks event-type statistics")
        if not kind.min <= "last_trade_price" <= kind.max:
            continue
        market = columns["market"].statistics
        if market is None or not market.has_min_max:
            raise ValueError("A possible trade row group lacks market statistics")
        if not any(market.min <= condition <= market.max for condition in conditions):
            continue
        if kind.min != "last_trade_price" or kind.max != "last_trade_price":
            raise ValueError("A potentially matching group mixes trade prints with other event types")
        relevant.append(index)
    if not relevant:
        raise EmptyProjection("No row group can contain these conditions' trade messages")
    return relevant


def checked_row(row, contract, hour_start):
    asset, venue, lag, tx = (row[name] for name in ("asset_id", "timestamp", "recv_lag_ms", "transaction_hash"))
    side_map = {int(contract[f"{side}_asset_id"]).to_bytes(32, "big"): side for side in ("yes", "no")}
    if asset not in side_map:
        return "unknown_token", None
    if not isinstance(venue, datetime) or venue.utcoffset() != timedelta(0) or not isinstance(lag, int):
        return "missing_or_invalid_clock", None
    received = venue + timedelta(milliseconds=lag)
    if not hour_start <= received < min(hour_start + HOUR, CUTOFF):
        return "outside_pinned_receive_hour", None
    if not START <= venue <= received:
        return "venue_before_window_or_after_receive", None
    if not isinstance(tx, bytes) or len(tx) != 32 or not any(tx):
        return "missing_transaction_hash", None
    price, size = row["price"], row["size"]
    if (not isinstance(price, Decimal) or not price.is_finite() or not 0 < price < 1
            or not isinstance(size, Decimal) or not size.is_finite() or size <= 0):
        return "invalid_reported_price_or_size", None
    if row["side"] not in {"BUY", "SELL"}:
        return "invalid_reported_side", None
    if not isinstance(row["row_ordinal"], int) or row["row_ordinal"] < 0:
        raise ValueError("Eligible trade row has no valid archive ordinal")
    return "eligible", {
        "condition_id": contract["condition_id"], "strike_usdt": contract["strike_usdt"],
        "asset_id": str(int.from_bytes(asset, "big")), "token_side": side_map[asset],
        "venue_at_utc": venue.isoformat(), "received_at_utc": received.isoformat(), "recv_lag_ms": lag,
        "transaction_hash": "0x" + tx.hex(), "row_ordinal": row["row_ordinal"],
        "reported_token_price": str(price), "reported_token_size": str(size), "reported_side": row["side"],
    }


def scan_part(hour, entry, contracts):
    reader = PROJECT["BoundedRanges"]()
    filename = entry["file"]
    result = {"file": filename, "source_sha256": entry["sha256"], "range_reads": reader.reads}
    url = hour["manifest_url"].rsplit("/", 1)[0] + "/" + filename
    rows, counts = [], Counter()
    try:
        identity = SOURCE["archive_head"](url, {"size": entry["bytes"], "sha256": entry["sha256"]})
        result["object_identity"] = identity
        try:
            table, groups = PROJECT["projection"](reader, filename, url, identity, COLUMNS,
                                                   lambda metadata: candidate_groups(metadata, contracts))
        except EmptyProjection:
            groups = []
        else:
            table = table.filter(pc.is_in(table["market"].cast(pa.binary()), value_set=pa.array(list(contracts))))
            hour_start = datetime.fromisoformat(hour["hour_start_utc"])
            for row in table.to_pylist():
                if row["event_type"] != "last_trade_price":
                    raise ValueError("A projected target row was not a trade message")
                status, record = checked_row(row, contracts[row["market"]], hour_start)
                counts[status] += 1
                if record is not None:
                    rows.append(record | {"archive_file": filename, "hour_utc": hour["hour_utc"],
                                          "manifest_generation": hour["manifest_generation"]})
    except (ValueError, KeyError, OSError, CalledProcessError, OverflowError) as exc:
        error = exc.stderr.decode(errors="replace").strip() if isinstance(exc, CalledProcessError) else str(exc)
        return [], result | {"state": "unverified", "reason": error, "range_bytes_requested": reader.bytes_requested}
    return rows, result | {"state": "verified_projection", "trade_groups_read": groups,
                           "counts": dict(counts), "range_bytes_requested": reader.bytes_requested}


def compare_rows(contracts, rows, complete):
    by_condition, by_tx, copies = defaultdict(list), defaultdict(set), Counter()
    content_fields = ("condition_id", "asset_id", "venue_at_utc", "reported_token_price",
                      "reported_token_size", "reported_side", "transaction_hash")
    for row in rows:
        by_condition[row["condition_id"]].append(row)
        content = tuple(row[key] for key in content_fields)
        copies[content] += 1
        by_tx[row["transaction_hash"]].add(content)
    summary = []
    for contract in sorted(contracts.values(), key=lambda row: Decimal(row["strike_usdt"])):
        condition = contract["condition_id"]
        matching = by_condition[condition]
        latest = max((datetime.fromisoformat(row["received_at_utc"]) for row in matching), default=None)
        summary.append({"condition_id": condition, "strike_usdt": contract["strike_usdt"],
                        "hour_coverage_complete": complete, "eligible_rows": len(matching),
                        "eligible_rows_by_token": dict(Counter(row["token_side"] for row in matching)),
                        "distinct_transactions": len({row["transaction_hash"] for row in matching}),
                        "occupied_receive_seconds": len({row["received_at_utc"][:19] for row in matching}),
                        "latest_received_at_utc": latest.isoformat() if latest else None,
                        "latest_receive_age_at_cutoff_seconds": (CUTOFF - latest).total_seconds() if latest else None})
    return summary, {"distinct_transaction_hashes": len(by_tx),
                     "exact_content_excess_rows": sum(count - 1 for count in copies.values()),
                     "same_hash_distinct_content_groups": sum(len(content) > 1 for content in by_tx.values())}


def jsonl(path, rows):
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    if not parser.parse_args().run:
        return
    bindings = {}
    contracts, hours = elapsed_inputs(bindings)
    OUTPUT.mkdir()
    rows, statuses = [], []
    for hour in hours:
        parts = []
        if hour["manifest_state"] == "published_crypto_pair":
            items = [entry for entry in hour["crypto_files"] if entry["role"] == "lean"]
            if not items or len({entry["file"] for entry in items}) != len(items):
                raise ValueError("Invalid manifest lean file set")
            for entry in items:
                observed, status = scan_part(hour, entry, contracts)
                parts.append(status)
                rows.extend(observed)
        verified = bool(parts) and all(part["state"] == "verified_projection" for part in parts)
        statuses.append({key: hour[key] for key in ("hour_utc", "manifest_generation", "manifest_sha256",
                                                    "manifest_state", "capture_metadata")}
                        | {"projection_complete": verified, "parts": parts})
        print(f"{hour['hour_utc']} verified={verified} retained_total={len(rows)}", flush=True)
    rows.sort(key=lambda row: (row["received_at_utc"], row["hour_utc"], row["row_ordinal"]))
    if len({(row["hour_utc"], row["row_ordinal"]) for row in rows}) != len(rows):
        raise ValueError("Duplicate hour/ordinal identities across retained crypto parts")
    verified_hours = sum(row["projection_complete"] for row in statuses)
    complete = verified_hours == len(hours)
    summary, counts = compare_rows(contracts, rows, complete)
    filenames = ("eligible_trade_messages.jsonl", "condition_coverage.jsonl", "hour_checks.jsonl")
    for filename, data in zip(filenames, (rows, summary, statuses), strict=True):
        jsonl(OUTPUT / filename, data)
    total_bytes = sum(part["range_bytes_requested"] for hour in statuses for part in hour["parts"])
    receipt = {"status": "completed" if complete else "partial", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "event_date_et": DAY, "start_inclusive_utc": START.isoformat(), "cutoff_exclusive_utc": CUTOFF.isoformat(),
               "target_conditions": len(contracts), "requested_hours": len(hours), "verified_hours": verified_hours,
               "conditions_with_eligible_messages": sum(row["eligible_rows"] > 0 for row in summary),
               "conditions_with_both_tokens_observed": sum(len(row["eligible_rows_by_token"]) == 2 for row in summary),
               "eligible_trade_messages": len(rows), "counts": counts, "range_bytes_requested": total_bytes,
               "input_files_sha256": bindings,
               "runner_files_sha256": {str(path): sha256(path.read_bytes()).hexdigest()
                                       for path in (Path(__file__), PROJECT_PATH, PROJECT["SOURCE_PATH"])},
               "files_sha256": {name: sha256((OUTPUT / name).read_bytes()).hexdigest() for name in filenames},
               "archive_schema": "https://archive.pendulumflow.com/formats/v3.1",
               "settlement_outcomes_read": False, "forecasts_generated": False, "strategy_returns_calculated": False,
               "trade_direction_inferred": False, "verified_archived_arrival_only": True,
               "limitations": ["Reported trade messages cover whole venue matches. Raw token side and size are retained.",
                               "All eligible archive rows are retained; transaction and content repetition are counted.",
                               "Missing messages may reflect collector coverage; receipt time is not local executable time.",
                               "This scan does not join per-trade witness provenance or establish book and fill coverage."]}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
