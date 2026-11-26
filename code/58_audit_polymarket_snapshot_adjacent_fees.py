import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import batched
import json
from pathlib import Path
import re
import runpy
import subprocess

import duckdb


HERE = Path(__file__).resolve().parent
FILES = {number: HERE / name for number, name in (
    (27, "27_audit_polymarket_trade_receipt_timing.py"), (44, "44_verify_polymarket_development_fill_fees.py"),
    (48, "48_check_polymarket_fee_regime_samples.py"), (55, "55_audit_polymarket_remaining_development_books.py"),
)}
TRADE, AMOUNTS, FEE, BOOKS = [runpy.run_path(str(FILES[number])) for number in (27, 44, 48, 55)]
PUBLIC_RPC = "https://polygon.drpc.org"
RADIUS = timedelta(minutes=5)
MAX_PER_HALF = 3
EXPECTED_DATES = ("2026-05-04", "2026-05-09", "2026-05-11")
INPUT_ERRORS = (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, duckdb.Error)


def epoch_ms(point):
    return (point - TRADE["UTC_EPOCH"]) // timedelta(milliseconds=1)


def choose_prints(rows, snapshot, lower_ms, upper_ms):
    groups, rejected = defaultdict(list), Counter()
    for condition, asset, receive, venue, price, size, side, tx in rows:
        if (condition != snapshot["condition_id"] or asset != snapshot["asset_id"]
                or type(receive) is not int or not lower_ms <= receive < upper_ms):
            raise ValueError("Trade event outside the fixed token or receive window")
        if (type(venue) is not int or venue > receive or not isinstance(price, Decimal) or not price.is_finite()
                or not 0 < price < 1 or not isinstance(size, Decimal) or not size.is_finite() or size <= 0 or side not in ("BUY", "SELL")
                or not isinstance(tx, str) or not TRADE["HASH"].fullmatch(tx)):
            rejected["invalid_print_fields_or_clocks"] += 1
            continue
        groups[(condition, asset, tx, side, price, size)].append((receive, venue))

    capture_ms = epoch_ms(datetime.fromisoformat(snapshot["collector_received_at_utc"]))
    candidates = []
    for identity, clocks in groups.items():
        first, venue = min(clocks)
        candidates.append({"identity": identity, "first_receive_ms": first, "exchange_ms": venue,
                           "last_receive_ms": max(receive for receive, _ in clocks), "capture_rows": len(clocks)})
    selected, transactions = [], set()
    for before in (True, False):
        local = [row for row in candidates if (row["first_receive_ms"] < capture_ms) == before]
        local.sort(key=lambda row: (abs(row["first_receive_ms"] - capture_ms), row["identity"]))
        kept = 0
        for row in local:
            tx = row["identity"][2]
            if tx in transactions:
                continue
            selected.append(row)
            transactions.add(tx)
            kept += 1
            if kept == MAX_PER_HALF:
                break
    return selected, {"print_rows": len(rows), "deduplicated_prints": len(candidates), "rejected": dict(rejected)}


def probe(event, source, extension):
    snapshot, = event["snapshots"]
    at = datetime.fromisoformat(snapshot["collector_received_at_utc"])
    cutoff = datetime.fromisoformat(event["cutoff_utc"])
    end = datetime.fromisoformat(event["window_end_utc_exclusive"])
    lower, upper = max(at - RADIUS, cutoff), min(at + RADIUS, end)
    lower_ms, upper_ms = (epoch_ms(point) for point in (lower, upper))
    url, identity = source["archive_url"], source["source_headers"]
    if BOOKS["source_identity"](url) != identity:
        raise ValueError("The public archive object differs from the earlier snapshot check")
    rows = TRADE["db_project"]("""
        SELECT CAST(market AS VARCHAR), asset_id, epoch_ms(timestamp_received), epoch_ms(timestamp),
               price, size, upper(side), lower(transaction_hash)
        FROM read_parquet(?)
        WHERE market = ? AND asset_id = ? AND event_type = 'last_trade_price'
          AND timestamp_received >= ? AND timestamp_received < ?
    """, [url, snapshot["condition_id"].encode(), snapshot["asset_id"], lower, upper], extension)
    if BOOKS["source_identity"](url) != identity:
        raise ValueError("The public archive object changed during the point lookup")
    selected, counts = choose_prints(rows, snapshot, lower_ms, upper_ms)
    return {"source_identity": identity, "archive": url, "event_date_et": event["date_et"],
            "event_group": event["event_group"], "snapshot": snapshot, "receive_range_utc": [lower.isoformat(), upper.isoformat()],
            "counts": counts, "sample": selected, "status": "scoped_trade_print_window_read"}


def read_rpc(method, inputs, messages):
    output = {}
    for chunk in batched(inputs, 4):
        requested = {str(key): (method, args) for key, args in chunk}
        response, error = TRADE["chain_audit"]["rpc_batch"](PUBLIC_RPC, {"chain_check": ("eth_chainId", []), **requested})
        chain = response.pop("chain_check", None)
        if chain is not None and int(chain, 16) != 137:
            raise ValueError("Public RPC returned a non-Polygon chain")
        accepted = {key: value for key, value in response.items() if key in requested and value is not None} if chain else {}
        output.update(accepted)
        messages.append({"method": method, "requested": list(requested), "returned": sorted(accepted), "error": error})
        if not accepted:
            break
    return output


def artificial():
    snapshot = {"condition_id": "0x" + "c" * 64, "asset_id": "123", "collector_received_at_utc": "2000-01-01T10:00:05+00:00"}
    moment = epoch_ms(datetime.fromisoformat(snapshot["collector_received_at_utc"]))
    def row(n, offset):
        return (snapshot["condition_id"], snapshot["asset_id"], moment + offset, moment + offset,
                Decimal("0.45"), Decimal("5"), "BUY", f"0x{n:064x}")
    rows = [row(1, -200), row(1, -100), row(2, 100), row(3, -50), row(4, -80), row(5, -90), row(6, 20)]
    selected, counts = choose_prints(rows, snapshot, moment-500, moment+500)
    assert [int(s["identity"][2], 16) for s in selected] == [3, 4, 5, 6, 2]
    assert counts["deduplicated_prints"] == 6 and counts["print_rows"] == 7
    assert choose_prints([], snapshot, moment-500, moment+500)[0] == []
    return ["deduplicate_and_keep_only_nearest_transactions_per_half", "separate_empty_window"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", type=Path, required=True)
    parser.add_argument("--extension", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    bindings = {}
    root = args.evidence_root.resolve()
    identity = BOOKS["bound"](root / "polymarket_remaining_depth_token_identity_20261126", "snapshot_token_identities.json", bindings)
    books = BOOKS["bound"](root / "polymarket_remaining_development_books_20261126", "post_cutoff_remaining_windows.json", bindings)
    cases = [event for event in identity["results"] if event["snapshots"]]
    if tuple(event["date_et"] for event in cases) != EXPECTED_DATES:
        raise ValueError("Use only the three new, previously observed snapshot-positive dates")
    source_by_date = {event["date_et"]: event for event in books}
    checks = artificial()
    args.output.mkdir()
    samples, access_blocked = [], False
    for event in cases:
        snapshot, = event["snapshots"]
        base = {"event_date_et": event["date_et"], "event_group": event["event_group"], "snapshot": snapshot, "sample": []}
        try:
            row = ({**base, "status": "not_attempted_after_access_limit"} if access_blocked
                   else probe(event, source_by_date[event["date_et"]], args.extension))
        except INPUT_ERRORS as error:
            detail = str(error)
            access_blocked = bool(re.search(r"(?:HTTP|status|error)\D{0,16}(?:401|403|429)\b", detail, flags=re.I))
            row = {**base, "status": "scoped_trade_print_window_unverified", "error": detail[:500]}
        samples.append(row)
        print(row["event_date_et"], row["status"], len(row["sample"]), flush=True)

    attempts = []
    transactions = sorted({row["identity"][2] for day in samples for row in day["sample"]})
    receipts = read_rpc("eth_getTransactionReceipt", [(tx, [tx]) for tx in transactions], attempts)
    blocks = sorted({int(row["blockNumber"], 16) for row in receipts.values()})
    headers = read_rpc("eth_getBlockByNumber", [(block, [hex(block), False]) for block in blocks], attempts)
    bounds = sorted(set(blocks[:1] + blocks[-1:]))
    decimals = read_rpc("eth_call", [(block, [{"to": AMOUNTS["PUSD"], "data": "0x313ce567"}, hex(block)])
                                    for block in bounds], attempts)
    scale = bool(bounds) and len(decimals) == len(bounds) and all(int(value, 16) == 6 for value in decimals.values())
    canonical = []
    for day in samples:
        for row in day["sample"]:
            tx = row["identity"][2]
            at = datetime.fromisoformat(day["snapshot"]["collector_received_at_utc"])
            try:
                match = TRADE["match_candidate"](row, receipts.get(tx), headers, epoch_ms(at))
            except (ValueError, KeyError, TypeError) as error:
                match = {"transaction_hash": tx, "status": "receipt_fields_unverified", "reason": str(error)[:200]}
            canonical.append({**match, "event_date_et": day["event_date_et"], "event_group": day["event_group"]})
    targets = {row["raw_archive_id"]: row for row in canonical if row["status"] == "confirmed_v2_taker_print"}
    if len(targets) != sum(row["status"] == "confirmed_v2_taker_print" for row in canonical):
        raise ValueError("Duplicated canonical trade event after matching")
    projections, archive_errors = AMOUNTS["archive_projection"](targets, args.extension)
    archive = {row["id"]: row for day in projections for row in day["records"]}
    proof = {"rpc_url": PUBLIC_RPC, "attempts": attempts, "receipts": receipts, "headers": headers,
             "decimals_at_bounds": decimals, "archive_projection_errors": archive_errors}
    verified = []
    for key, target in targets.items():
        row = AMOUNTS["verify_one"](target, receipts[target["transaction_hash"]], headers[str(target["canonical_block"])],
                                     archive.get(key), scale)
        result = {"canonical": row, "strict_fee_comparison": None}
        if row["archive_fee_exact_decimal_match"] is True:
            try:
                result["strict_fee_comparison"] = FEE["inspect_row"](row, target, proof)
            except (ValueError, KeyError, TypeError) as error:
                result["strict_comparison_exclusion"] = str(error)[:200]
        verified.append(result)
    strict = [row["strict_fee_comparison"] for row in verified if row["strict_fee_comparison"]
              and row["strict_fee_comparison"]["strict_subset"]]
    files = {}
    for name, data in (("sample_selection.json", samples), ("fee_records.json", {"candidate_matches": canonical, "verified": verified}),
                       ("public_chain_proof.json", proof)):
        payload = (json.dumps(data, default=str, indent=2, allow_nan=False) + "\n").encode()
        (args.output / name).write_bytes(payload)
        files[name] = sha256(payload).hexdigest()
    done = {"state": "development_snapshot_adjacent_actual_fee_sample_checked",
            "recorded_at_utc": datetime.now(UTC).isoformat(), "runner": str(Path(__file__).resolve()),
            "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(), "files_sha256": files,
            "input_files_sha256": bindings,
            "dependency_sha256": {str(p): sha256(p.read_bytes()).hexdigest() for p in (*FILES.values(), args.extension)},
            "artificial_checks": checks, "windows_checked": len(samples),
            "probe_statuses": dict(Counter(row["status"] for row in samples)), "selected_transactions": len(transactions),
            "canonical_fee_records": len(verified), "exact_archive_fee_matches": sum(row["canonical"]["archive_fee_exact_decimal_match"] is True for row in verified),
            "strict_subset": len(strict), "strict_rate_arithmetic_matches_by_date": {
                day: {rate: sum(row["event_date_et"] == day and row["candidate_comparisons"][rate]["exact_floor_5dp_match"]
                                for row in strict) for rate in FEE["RATES"]} for day in EXPECTED_DATES},
            "selection": "Exact No token for each newly observed book, nearest distinct transactions within five minutes on each side of collection, at most three per side, clipped to the existing post-cutoff window.",
            "limits": "Tests actual fee amounts on selected observed transactions. Capture vicinity does not prove executable counterfactual depth, fee-tariff coverage, an effective rate change point, or actual investor receipt.",
            "historical_tariff_verified": False, "strategy_returns_computed": False,
            "formal_protocol_frozen": False, "outcome_labels_read": False, "orders_submitted": 0, "paid_api_calls": 0}
    (args.output / "completion.json").write_text(json.dumps(done, indent=2, allow_nan=False) + "\n")
    print({key: done[key] for key in ("selected_transactions", "canonical_fee_records", "exact_archive_fee_matches", "strict_subset")}, flush=True)


if __name__ == "__main__":
    main()
