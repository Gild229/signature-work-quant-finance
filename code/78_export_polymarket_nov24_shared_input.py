import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
OUTPUT = ROOT / "polymarket_nov24_shared_input_20261126"
DAY = "2026-11-24"
EVENT = "bitcoin-above-on-november-24-2026"
SCHEMA = "polymarket_nov24_shared_market_input_v1"
FROZEN_ROSTER = "polymarket_post_fee_threshold_identity_20261126"
PRECUTOFF_MANIFEST = "polymarket_nov24_precutoff_manifest_20261126"
PRECUTOFF_TRADES = "polymarket_nov24_precutoff_trade_inputs_20261126"
START = datetime.fromisoformat(f"{DAY}T05:00:00+00:00")
CUTOFF = datetime.fromisoformat(f"{DAY}T11:00:00+00:00")
ONE_HOUR = timedelta(hours=1)
CONDITION_FIELDS = ("condition_id", "strike_usdt", "yes_asset_id", "no_asset_id")
OBSERVATION_FIELDS = {
    "archive_file", "asset_id", "condition_id", "hour_utc", "manifest_generation", "received_at_utc",
    "recv_lag_ms", "reported_side", "reported_token_price", "reported_token_size", "row_ordinal",
    "strike_usdt", "token_side", "transaction_hash", "venue_at_utc",
}
HASH = re.compile(r"0x[0-9a-f]{64}")
STRIKE = re.compile(r"[1-9][0-9]*(?:\.[0-9]+)?")
TOKEN = re.compile(r"[1-9][0-9]{0,77}")


def digest(blob):
    return sha256(blob).hexdigest()


def canonical(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode()


def read_bound(directory, names, inputs):
    source = ROOT / directory
    receipt_path = source / "completion.json"
    data = receipt_path.read_bytes()
    receipt = json.loads(data)
    inputs[str(receipt_path)] = digest(data)
    payloads = []
    for name in names:
        path = source / name
        raw = path.read_bytes()
        actual = digest(raw)
        if receipt["files_sha256"][name] != actual:
            raise ValueError(f"Input differs from its completion receipt: {name}")
        inputs[str(path)] = actual
        payloads.append(raw)
    return receipt, payloads


def read_inputs():
    bindings = {}
    audit, (raw, coverage, hours) = read_bound(
        PRECUTOFF_TRADES, ("eligible_trade_messages.jsonl", "condition_coverage.jsonl", "hour_checks.jsonl"), bindings,
    )
    roster_receipt, (roster,) = read_bound(FROZEN_ROSTER, ("event_rosters.json",), bindings)
    _, (manifests,) = read_bound(PRECUTOFF_MANIFEST, ("hour_coverage.jsonl",), bindings)
    if (audit["status"] != "completed" or audit["event_date_et"] != DAY or not audit["verified_archived_arrival_only"]
            or audit["start_inclusive_utc"] != START.isoformat() or audit["cutoff_exclusive_utc"] != CUTOFF.isoformat()
            or any(audit[key] for key in ("settlement_outcomes_read", "forecasts_generated",
                                         "strategy_returns_calculated", "trade_direction_inferred"))
            or roster_receipt["settlement_label_fields_projected"] or roster_receipt["formal_evaluation_cohort_selected"]
            or any(bindings.get(path) != value for path, value in audit["input_files_sha256"].items())):
        raise ValueError("The source receipts do not bind the exact completed development input scope")
    required = {str(HERE / name) for name in ("73_audit_polymarket_nov24_precutoff_trade_inputs.py",
                                              "63_audit_polymarket_nov20_book_witnesses.py",
                                              "59_audit_polymarket_nov20_v31_books.py")}
    if set(audit["runner_files_sha256"]) != required:
        raise ValueError("Unexpected producer runner list in the source receipt")
    code_hashes = {}
    for name, recorded in audit["runner_files_sha256"].items():
        actual = digest(Path(name).read_bytes())
        if actual != recorded:
            raise ValueError(f"The bound source runner changed: {Path(name).name}")
        code_hashes[name] = actual
    return audit, json.loads(roster), [json.loads(line) for line in manifests.splitlines()], [
        [json.loads(line) for line in payload.splitlines()] for payload in (raw, coverage, hours)
    ], bindings, code_hashes


def roster_for_event(roster):
    event, = [row for row in roster if row["event_date_et"] == DAY]
    if (event["event_slug"] != EVENT or event["rule_status"] != "exact_later_rule"
            or datetime.fromisoformat(event["diagnostic_cutoff_utc"]) != CUTOFF):
        raise ValueError("No bound exact-rule roster at the supported decision cutoff")
    contracts = [{field: row[field] for field in CONDITION_FIELDS} for row in event["contracts"]]
    tokens = [row[field] for row in contracts for field in ("yes_asset_id", "no_asset_id")]
    if (len(contracts) != 11 or len({row["condition_id"] for row in contracts}) != 11
            or any(not HASH.fullmatch(row["condition_id"]) or not STRIKE.fullmatch(row["strike_usdt"]) for row in contracts)
            or len({Decimal(row["strike_usdt"]) for row in contracts}) != 11
            or len(set(tokens)) != 22 or any(not TOKEN.fullmatch(token) or not int(token) < 2**256 for token in tokens)):
        raise ValueError("Require 11 unique threshold conditions and 22 distinct native token IDs")
    return sorted(contracts, key=lambda row: Decimal(row["strike_usdt"]))


def bind_hours(manifests, checked, audit):
    expected = {hour.strftime("%Y-%m-%dT%H"): hour
                for hour in (START + step * ONE_HOUR for step in range((CUTOFF - START) // ONE_HOUR))}
    by_check = {row["hour_utc"]: row for row in checked}
    by_manifest = {row["hour_utc"]: row for row in manifests}
    if (len(expected) != len(checked) or len(expected) != len(manifests)
            or by_check.keys() != expected.keys() or by_manifest.keys() != expected.keys()
            or audit["verified_hours"] != len(expected) or audit["requested_hours"] != len(expected)):
        raise ValueError("The scoped projection does not cover every expected archive hour")
    available, counts = {}, Counter()
    for hour, start in expected.items():
        check, manifest = by_check[hour], by_manifest[hour]
        if (not check["projection_complete"] or check["manifest_state"] != "published_crypto_pair"
                or any(check[key] != manifest[key] for key in ("manifest_generation", "manifest_sha256", "manifest_state"))
                or manifest["hour_start_utc"] != start.isoformat() or manifest["hour_end_utc"] != (start + ONE_HOUR).isoformat()
                or manifest["diagnostic_cutoff_utc"] != CUTOFF.isoformat()):
            raise ValueError("A scanned hour does not match the bound manifest generation or time")
        parts = {part["file"]: part for part in check["parts"]}
        listed = {part["file"]: part for part in manifest["crypto_files"] if part["role"] == "lean"}
        if not parts or len(parts) != len(check["parts"]) or parts.keys() != listed.keys():
            raise ValueError("The scan does not cover the full manifest-listed crypto part set")
        for name, part in parts.items():
            identity = part["object_identity"]
            if (part["state"] != "verified_projection" or part["source_sha256"] != listed[name]["sha256"]
                    or identity["x-bz-info-sha256"] != listed[name]["sha256"]
                    or int(identity["content-length"]) != listed[name]["bytes"] or not identity.get("x-bz-file-id")):
                raise ValueError("A scanned crypto part does not match the bound object identity")
            counts[hour, name] = part["counts"].get("eligible", 0)
        available[hour] = (start, manifest["manifest_generation"], set(parts))
    return available, counts


def check_observations(rows, contracts, hours):
    roster = {row["condition_id"]: row for row in contracts}
    seen, by_part, previous = set(), Counter(), None
    for row in rows:
        if set(row) != OBSERVATION_FIELDS:
            raise ValueError("Unexpected raw trade fields in a pre-cutoff observation")
        contract = roster.get(row["condition_id"])
        token, side = row["asset_id"], row["token_side"]
        if (contract is None or row["strike_usdt"] != contract["strike_usdt"] or side not in {"yes", "no"}
                or token != contract[f"{side}_asset_id"]):
            raise ValueError("An observation does not bind to the original token and threshold")
        hour, filename, ordinal = (row[field] for field in ("hour_utc", "archive_file", "row_ordinal"))
        hour_start, generation, files = hours[hour]
        key = hour, ordinal
        tx, lag = row["transaction_hash"], row["recv_lag_ms"]
        if (row["manifest_generation"] != generation or filename not in files
                or type(ordinal) is not int or ordinal < 0 or key in seen
                or not HASH.fullmatch(tx) or int(tx, 16) == 0 or type(lag) is not int or lag < 0):
            raise ValueError("An observation has invalid/reused identity, archive generation, or lag")
        seen.add(key)
        venue, receive = (datetime.fromisoformat(row[key]) for key in ("venue_at_utc", "received_at_utc"))
        if (venue.utcoffset() != UTC.utcoffset(venue) or receive.utcoffset() != UTC.utcoffset(receive)
                or receive != venue + timedelta(milliseconds=lag)
                or not START <= venue <= receive < CUTOFF or not hour_start <= receive < hour_start + ONE_HOUR):
            raise ValueError("An arrival cannot be reconstructed in its strict pre-cutoff hour")
        order = receive, hour, ordinal
        if previous is not None and order <= previous:
            raise ValueError("Trade observations do not have a stable monotone receive-time order")
        previous = order
        price_text, size_text = row["reported_token_price"], row["reported_token_size"]
        if (not isinstance(price_text, str) or not isinstance(size_text, str)
                or not re.fullmatch(r"[0-9]+\.[0-9]{4}", price_text)
                or not re.fullmatch(r"[0-9]+\.[0-9]{6}", size_text)
                or not 0 < Decimal(price_text) < 1 or Decimal(size_text) <= 0
                or row["reported_side"] not in {"BUY", "SELL"}):
            raise ValueError("An observation lacks exact raw Decimal price/size or native reported side")
        by_part[hour, filename] += 1
    return by_part


def reconcile_coverage(contracts, rows, summaries, audit):
    by_condition, by_tx, copies = defaultdict(list), defaultdict(set), Counter()
    content_fields = ("condition_id", "asset_id", "venue_at_utc", "reported_token_price",
                      "reported_token_size", "reported_side", "transaction_hash")
    for row in rows:
        by_condition[row["condition_id"]].append(row)
        content = tuple(row[key] for key in content_fields)
        copies[content] += 1
        by_tx[row["transaction_hash"]].add(content)
    counts = {"distinct_transaction_hashes": len(by_tx),
              "exact_content_excess_rows": sum(count - 1 for count in copies.values()),
              "same_hash_distinct_content_groups": sum(len(content) > 1 for content in by_tx.values())}
    if (len(rows) != audit["eligible_trade_messages"] or counts != audit["counts"]
            or len(contracts) != audit["target_conditions"] or len(summaries) != len(contracts)
            or [row["condition_id"] for row in summaries] != [row["condition_id"] for row in contracts]):
        raise ValueError("Trade or condition totals differ from the bound source receipt")
    rechecked = []
    for summary, contract in zip(summaries, contracts, strict=True):
        identity = contract["condition_id"]
        observed = by_condition[identity]
        latest = datetime.fromisoformat(observed[-1]["received_at_utc"]) if observed else None
        expected = {"condition_id": identity, "strike_usdt": contract["strike_usdt"], "hour_coverage_complete": True,
                    "eligible_rows": len(observed), "eligible_rows_by_token": dict(Counter(row["token_side"] for row in observed)),
                    "distinct_transactions": len({row["transaction_hash"] for row in observed}),
                    "occupied_receive_seconds": len({row["received_at_utc"][:19] for row in observed}),
                    "latest_received_at_utc": latest.isoformat() if latest else None,
                    "latest_receive_age_at_cutoff_seconds": (CUTOFF - latest).total_seconds() if latest else None}
        if expected != summary:
            raise ValueError("A condition's raw history differs from its independently bound coverage row")
        rechecked.append(expected)
    with_history = sum(row["eligible_rows"] > 0 for row in rechecked)
    both = sum(len(row["eligible_rows_by_token"]) == 2 for row in rechecked)
    if with_history != audit["conditions_with_eligible_messages"] or both != audit["conditions_with_both_tokens_observed"]:
        raise ValueError("Condition coverage totals differ from the source receipt")
    return {"condition_count": len(contracts), "observation_count": len(rows),
            "conditions_with_observations": with_history, "conditions_with_both_tokens_observed": both,
            "conditions_without_observations": [row["condition_id"] for row in rechecked if row["eligible_rows"] == 0]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(f"Refusing to overwrite {args.output}")
    audit, roster, manifests, (rows, coverage, checks), bindings, code_hashes = read_inputs()
    contracts = roster_for_event(roster)
    hours, expected_counts = bind_hours(manifests, checks, audit)
    if check_observations(rows, contracts, hours) != expected_counts:
        raise ValueError("The exported trade counts do not match every hour/part projection")
    totals = reconcile_coverage(contracts, rows, coverage, audit)
    packet = {"schema": SCHEMA, "event_date_et": DAY, "event_group": EVENT,
              "start_inclusive_utc": START.isoformat(), "decision_time_utc": CUTOFF.isoformat(),
              "conditions": contracts, "observations": rows}
    body = canonical(packet)
    if canonical(json.loads(body)) != body:
        raise ValueError("The shared packet cannot be restored to identical canonical bytes")
    destination = args.output / "common_market_input.json"
    runner = Path(__file__).resolve()
    receipt = {
        "state": "canonical_development_market_input_exported", "recorded_at_utc": datetime.now(UTC).isoformat(),
        "development_only": True, "schema": SCHEMA, "packet_path": str(destination.resolve()),
        "packet_sha256": digest(body), "packet_bytes": len(body), "files_sha256": {destination.name: digest(body)},
        "canonical_serialization": "UTF-8, sorted JSON keys, compact separators and final newline",
        "ordering": "Collector receive time, UTC archive hour, physical row ordinal; ties need not reflect exchange sequence.",
        "cutoff_validation": "Both UTC clocks inside the six-hour scope; venue time plus recorded lag equals receive time strictly before decision time.",
        "verified_archive_hours": len(hours), **totals,
        "source_files_sha256": bindings, "producer_code_sha256": code_hashes,
        "runner_path": str(runner), "runner_sha256": digest(runner.read_bytes()),
        "limitations": ["The six source hours have matching complete projections, not verified capture continuity.",
                        "The raw BUY/SELL field is preserved without converting it to independently authenticated taker flow.",
                        "Zero observed messages for a condition is retained as missing history, not zero market activity.",
                        "Third-party collection time is not the researcher's original receipt or trading availability."],
        "network_calls": 0, "outcome_fields_read": False, "forecasts_generated": False, "models_run": 0,
        "orders_placed": 0, "returns_computed": False, "formal_evaluation_selected": False,
    }
    args.output.mkdir(parents=True, exist_ok=False)
    destination.write_bytes(body)
    if digest(destination.read_bytes()) != receipt["packet_sha256"]:
        raise ValueError("Saved packet differs from the canonical payload")
    (args.output / "completion.json").write_bytes(canonical(receipt))
    print(f"{len(contracts)} conditions, {len(rows)} exact pre-cutoff observations, SHA-256 {receipt['packet_sha256']}")


if __name__ == "__main__":
    main()
