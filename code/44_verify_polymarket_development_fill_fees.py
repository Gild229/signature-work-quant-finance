import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import batched
import json
from pathlib import Path
import runpy

import duckdb


HERE = Path(__file__).parent
AUDIT = runpy.run_path(str(HERE / "27_audit_polymarket_trade_receipt_timing.py"))
CHAIN = AUDIT["chain_audit"]
DATES = {"2026-04-30", "2026-05-06", "2026-05-12"}
PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
FIELDS = ("id", "order_hash", "maker", "taker", "timestamp", "maker_direction", "taker_direction",
          "token_asset_id", "token_amount", "usdc_amount", "price", "fee_usdc", "builder", "metadata")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def save(path, value):
    with path.open("xb") as handle:
        handle.write(canonical(value) + b"\n")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def load_targets(source):
    receipt_path = source / "completion.json"
    receipt = json.loads(receipt_path.read_bytes())
    diagnostic_path = source / "trade_clock_diagnostic.json"
    if digest(diagnostic_path) != receipt["files_sha256"][diagnostic_path.name]:
        raise ValueError("Prior development diagnostic differs from its receipt")
    diagnostic = json.loads(diagnostic_path.read_bytes())
    if diagnostic["development_only"] is not True:
        raise ValueError("Only prior development evidence is eligible")
    targets = {}
    observed_dates = set()
    for event in diagnostic["events"]:
        day = event["event_date_et"]
        observed_dates.add(day)
        for row in event["matched_records"]:
            if row["status"] != "confirmed_v2_taker_print":
                continue
            key = row["raw_archive_id"]
            if key in targets or key != f"137_{row['canonical_block']}_{row['log_index']}":
                raise ValueError("Duplicate or inconsistent prior log identity")
            targets[key] = {**row, "event_date_et": day, "event_group": event["event_group"]}
    if observed_dates != DATES or len(targets) != 44:
        raise ValueError("This audit is bounded to the existing 44 matched development logs")
    bindings = {"completion": str(receipt_path), "completion_sha256": digest(receipt_path),
                "diagnostic": str(diagnostic_path), "diagnostic_sha256": digest(diagnostic_path)}
    return targets, bindings


def archive_projection(targets, extension):
    by_day = defaultdict(list)
    for key, row in targets.items():
        by_day[row["event_date_et"]].append(key)
    projections, errors = [], []
    with duckdb.connect(config={"threads": 1}) as connection:
        connection.execute("LOAD '" + str(extension).replace("'", "''") + "'")
        connection.execute("SET http_timeout=25")
        connection.execute("SET http_retries=0")
        connection.execute("SET TimeZone='UTC'")
        for day, ids in sorted(by_day.items()):
            url = f"{AUDIT['POLYMARKET_V2']}/OrderFilled/{day.replace('-', '_')}.parquet"
            try:
                schema = connection.execute("DESCRIBE SELECT * FROM read_parquet(?)", [url]).fetchall()
                types = {row[0]: row[1] for row in schema}
                expected = {name: "VARCHAR" for name in FIELDS}
                expected.update(timestamp="BIGINT", token_amount="DOUBLE", usdc_amount="DOUBLE",
                                price="DOUBLE", fee_usdc="DOUBLE")
                if {name: types.get(name) for name in FIELDS} != expected:
                    raise ValueError("Pinned archive field types differ from the declared projection")
                rows = connection.execute(
                    "SELECT " + ", ".join(FIELDS) + " FROM read_parquet(?) WHERE id = ANY(?) ORDER BY id",
                    [url, sorted(ids)],
                ).fetchall()
                records = [dict(zip(FIELDS, row, strict=True)) for row in rows]
                if Counter(row["id"] for row in records) != Counter(ids):
                    raise ValueError("Projected archive does not contain one row per selected ID")
                for row in records:
                    target = targets[row["id"]]
                    if (row["order_hash"].lower() != target["order_hash"]
                            or row["token_asset_id"] != target["token_id"]
                            or datetime.fromtimestamp(row["timestamp"], UTC).isoformat(timespec="milliseconds")
                            != target["canonical_polygon_block_time_utc"]):
                        raise ValueError("Archive identity differs from the prior canonical match")
                    if row["fee_usdc"] is None or not Decimal(str(row["fee_usdc"])).is_finite() or row["fee_usdc"] < 0:
                        raise ValueError("Archive fee must be a finite nonnegative value")
                projections.append({"event_date_et": day, "source": url, "selected_ids": sorted(ids),
                                    "schema": types, "records": records,
                                    "projection_sha256": sha256(canonical(records)).hexdigest()})
                print(f"{day}: archive fee projection {len(records)} records", flush=True)
            except (duckdb.Error, ValueError) as error:
                errors.append({"event_date_et": day, "source": url, "error_type": type(error).__name__,
                               "error": str(error)})
                print(f"{day}: archive projection unavailable: {type(error).__name__}", flush=True)
    return projections, errors


def rpc_evidence(targets):
    transactions = sorted({row["transaction_hash"] for row in targets.values()})
    attempts, receipts, headers = [], {}, {}
    chosen = None
    first = transactions[0]
    for url in CHAIN["RPC_URLS"]:
        result, error = CHAIN["rpc_batch"](url, {"chain": ("eth_chainId", []),
                                                 first: ("eth_getTransactionReceipt", [first])})
        attempts.append({"url": url, "phase": "initial_receipt", "returned_keys": sorted(result), "error": error})
        if result.get("chain") is not None and int(result["chain"], 16) != 137:
            raise ValueError("Public RPC returned a non-Polygon chain")
        if result.get("chain") is not None and result.get(first) is not None:
            chosen = url
            receipts[first] = result[first]
            break
    if chosen is None:
        return {"rpc_url": None, "attempts": attempts, "receipts": {}, "headers": {}, "decimals": {}}

    def request_batch(items):
        requests = dict(items)
        result, error = CHAIN["rpc_batch"](chosen, requests)
        return result, {"url": chosen, "requested_keys": sorted(requests), "returned_keys": sorted(result), "error": error}

    remaining = [(tx, ("eth_getTransactionReceipt", [tx])) for tx in transactions[1:]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        for result, attempt in pool.map(request_batch, batched(remaining, 4)):
            attempt["phase"] = "receipts"
            attempts.append(attempt)
            receipts.update(result)
    blocks = sorted({row["canonical_block"] for row in targets.values() if row["transaction_hash"] in receipts})
    requests = [(str(block), ("eth_getBlockByNumber", [hex(block), False])) for block in blocks]
    with ThreadPoolExecutor(max_workers=2) as pool:
        for result, attempt in pool.map(request_batch, batched(requests, 4)):
            attempt["phase"] = "headers"
            attempts.append(attempt)
            headers.update(result)
    decimals = {}
    if blocks:
        for block in sorted({min(blocks), max(blocks)}):
            result, attempt = request_batch([(str(block), ("eth_call", [{"to": PUSD, "data": "0x313ce567"}, hex(block)]))])
            attempt["phase"] = "historical_collateral_decimals"
            attempts.append(attempt)
            decimals.update(result)
    return {"rpc_url": chosen, "attempts": attempts, "receipts": receipts, "headers": headers,
            "collateral_address": PUSD, "decimals": decimals}


def verify_one(target, receipt, header, archive, scale_verified):
    base = {key: target[key] for key in ("raw_archive_id", "event_date_et", "event_group", "condition_id",
                                        "token_id", "transaction_hash", "canonical_block", "block_hash", "log_index")}
    if receipt is None or header is None:
        return {**base, "status": "archive_only" if archive else "unverified",
                "reason": "canonical_receipt_or_header_unavailable", "archive_fee_usdc": archive["fee_usdc"] if archive else None}
    if (receipt["transactionHash"].lower() != target["transaction_hash"] or receipt["status"] != "0x1"
            or int(receipt["blockNumber"], 16) != target["canonical_block"]
            or receipt["blockHash"].lower() != target["block_hash"]
            or int(header["number"], 16) != target["canonical_block"]
            or header["hash"].lower() != target["block_hash"]
            or datetime.fromtimestamp(int(header["timestamp"], 16), UTC).isoformat(timespec="milliseconds")
            != target["canonical_polygon_block_time_utc"]):
        raise ValueError("Receipt or canonical header changed from the prior verified target")
    matches = [(key, index) for key, index in AUDIT["find_taker_logs"](receipt)
               if index == target["log_index"] and key[0] == target["order_hash"] and str(key[3]) == target["token_id"]]
    if len(matches) != 1:
        raise ValueError("No unique matching V2 taker fill with OrdersMatched corroboration")
    logs = [log for log in receipt["logs"] if int(log["logIndex"], 16) == target["log_index"]]
    if len(logs) != 1:
        raise ValueError("Nonunique target log index")
    side, token, maker_amount, taker_amount, fee, builder, metadata = AUDIT["words"](logs[0]["data"], 7)
    shares, collateral = (taker_amount, maker_amount) if side == 0 else (maker_amount, taker_amount)
    amount = Decimal(fee).scaleb(-6) if scale_verified else None
    price = Decimal(collateral) / Decimal(shares)
    raw_equal = None
    raw_difference = None
    if archive is not None and scale_verified:
        raw_difference = Decimal(str(archive["fee_usdc"])) - amount
        raw_equal = raw_difference == 0
    return {**base, "status": "canonical_fee_log_verified", "side": "BUY" if side == 0 else "SELL",
            "order_hash": target["order_hash"], "maker_amount_units": str(maker_amount),
            "taker_amount_units": str(taker_amount), "shares_units": str(shares),
            "gross_collateral_units": str(collateral), "fee_collateral_units": str(fee),
            "fee_collateral_decimal": str(amount) if amount is not None else None,
            "gross_execution_price": str(price), "archive_fee_usdc": archive["fee_usdc"] if archive else None,
            "archive_fee_exact_decimal_match": raw_equal,
            "archive_minus_canonical_fee": str(raw_difference) if raw_difference is not None else None,
            "raw_fill_log": logs[0], "receipt_sha256": sha256(canonical(receipt)).hexdigest(),
            "header_sha256": sha256(canonical(header)).hexdigest()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prior-audit", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--httpfs-extension", type=Path, required=True)
    args = parser.parse_args()
    targets, bindings = load_targets(args.prior_audit)
    args.output.mkdir(parents=True, exist_ok=False)
    save(args.output / "selected_targets.json", targets)
    projections, archive_errors = archive_projection(targets, args.httpfs_extension)
    save(args.output / "archive_fee_projection.json", {"projections": projections, "errors": archive_errors})
    chain = rpc_evidence(targets)
    save(args.output / "public_chain_evidence.json", chain)
    decimals_values = [int(value, 16) for value in chain["decimals"].values()]
    scale_verified = len(decimals_values) == 2 and decimals_values == [6, 6]
    archive = {row["id"]: row for projection in projections for row in projection["records"]}
    records = []
    for key, target in sorted(targets.items()):
        try:
            record = verify_one(target, chain["receipts"].get(target["transaction_hash"]),
                                chain["headers"].get(str(target["canonical_block"])), archive.get(key), scale_verified)
        except (ValueError, KeyError, TypeError) as error:
            record = {"raw_archive_id": key, "event_date_et": target["event_date_et"],
                      "status": "verification_failed", "error_type": type(error).__name__, "error": str(error)}
        records.append(record)
    save(args.output / "verified_development_fill_fees.json", records)
    statuses = dict(Counter(row["status"] for row in records))
    canonical_rows = [row for row in records if row["status"] == "canonical_fee_log_verified"]
    result = {"recorded_at_utc": datetime.now(UTC).isoformat(), "state": "bounded_development_fee_audit_completed",
              "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__)),
              "input_bindings": bindings, "source_script_sha256": {
                  name: digest(HERE / name) for name in ("27_audit_polymarket_trade_receipt_timing.py",
                  "23_verify_polymarket_v2_development_resolution_clock.py", "19_verify_polymarket_resolution_blocks.py")},
              "source_archive_revision": "5b1b9153fb6505e4345896dea5d5236c5dbbbf09",
              "event_dates_et": sorted(DATES), "selected_fill_ids": len(targets),
              "selected_transactions": len({row["transaction_hash"] for row in targets.values()}),
              "archive_fee_rows": len(archive), "canonical_receipts": len(chain["receipts"]),
              "canonical_headers": len(chain["headers"]), "status_counts": statuses,
              "historical_collateral_decimals_verified_at_bounds": scale_verified,
              "nonzero_canonical_fees": sum(int(row["fee_collateral_units"]) > 0 for row in canonical_rows),
              "zero_canonical_fees": sum(int(row["fee_collateral_units"]) == 0 for row in canonical_rows),
              "archive_fee_exact_decimal_matches": sum(row["archive_fee_exact_decimal_match"] is True for row in canonical_rows),
              "archive_fee_disagreements": sum(row["archive_fee_exact_decimal_match"] is False for row in canonical_rows),
              "fee_schedule_verified": False, "hypothetical_execution_verified": False,
              "outcome_labels_read": False, "strategy_returns_computed": False, "orders_submitted": 0,
              "paid_api_calls": 0, "archive_errors": archive_errors,
              "limits": ["Only the preselected 44 taker fill IDs on three development dates were inspected.",
                         "An actual fee paid by an observed historical order does not verify a counterfactual fill or an entire market fee schedule.",
                         "No inference of category rate or zero fees from WebSocket metadata was made.",
                         "Nominal archive fee_usdc is compared to collateral units only when historical pUSD decimals are verified at sample bounds.",
                         "The fee is attributed once to the corroborated taker summary, without adding its maker legs."],
              "files_sha256": {path.name: digest(path) for path in sorted(args.output.iterdir()) if path.is_file()}}
    save(args.output / "completion.json", result)
    print(json.dumps({k: result[k] for k in ("selected_fill_ids", "archive_fee_rows", "status_counts",
                     "historical_collateral_decimals_verified_at_bounds", "nonzero_canonical_fees",
                     "zero_canonical_fees", "archive_fee_exact_decimal_matches", "archive_fee_disagreements")}), flush=True)


if __name__ == "__main__":
    main()
