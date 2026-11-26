import argparse
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess


HERE = Path(__file__).resolve().parent
DECODER = HERE / "67_audit_polymarket_post_fee_taker_sample.py"
FEE = runpy.run_path(str(DECODER))
ROOT = FEE["ROOT"]
SOURCE = ROOT / "polymarket_nov21_23_precutoff_trade_inputs_20261126"
INDEX = ROOT / "polymarket_nov21_24_shared_development_events_20261126"
BASELINE = ROOT / "polymarket_post_fee_taker_sample_20261126"
DOCS = ROOT / "polymarket_dated_fee_documents_20261126"
OUTPUT = ROOT / "polymarket_nov21_23_precutoff_taker_fees_20261126"
DATE_SCOPE = ("2026-11-21", "2026-11-22", "2026-11-23")
RPC = FEE["RPC"]
SELECTOR = "One per ET event day: earliest UTC collector receipt among all archived native pre-cutoff prints, tie by UTC hour, physical ordinal, then archive part. No substitutions after selecting."
DOCUMENTED_RATE = "0.01"


def digest(blob):
    return sha256(blob).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode()


def read_file(path, hashes, expected=None):
    raw = path.read_bytes()
    actual = digest(raw)
    if expected is not None and expected != actual:
        raise ValueError(f"Receipt SHA-256 mismatch: {path.name}")
    hashes[str(path)] = actual
    return raw


def read_bound(folder, name, hashes, hash_key="files_sha256"):
    receipt = json.loads(read_file(folder / "completion.json", hashes))
    return receipt, read_file(folder / name, hashes, receipt[hash_key][name])


def freeze_inputs():
    bindings = {}
    archive, raw_body = read_bound(SOURCE, "archive_trade_rows.jsonl", bindings)
    index, index_body = read_bound(INDEX, "event_index.json", bindings)
    previous, previous_body = read_bound(BASELINE, "observed_taker_fees.json", bindings)
    _, docs_body = read_bound(DOCS, "source_facts.json", bindings, "artifact_files_sha256")
    if (archive["status"] != "completed" or archive["fixed_dates_et"] != list(DATE_SCOPE) or archive["settlement_outcomes_read"]
            or archive["requested_hours"] != archive["verified_hours"] or archive["verified_hours"] != 18
            or not archive["development_only"] or index["outcome_fields_read"] or index["models_run"]
            or not index["development_only"] or not all(date in index["complete_packet_dates_et"] for date in DATE_SCOPE)
            or previous["outcome_labels_read"] or not previous["development_only"]):
        raise ValueError("Source receipts do not establish the expected development-only scope")
    for path in (SOURCE / "completion.json", SOURCE / "archive_trade_rows.jsonl"):
        if index["source_files_sha256"][str(path)] != bindings[str(path)]:
            raise ValueError("The cross-date index is bound to another archive source")
    paths = {str(DECODER): previous["runner_sha256"], **previous["dependency_sha256"]}
    for path, expected in paths.items():
        read_file(Path(path), bindings, expected)
    docs = json.loads(docs_body)["current_fee_pages"]
    if docs["current_crypto_other_coefficient"] != DOCUMENTED_RATE:
        raise ValueError("The receipt-bound fee documentation has a different category coefficient")
    rows = [json.loads(line) for line in raw_body.splitlines()]
    if len(rows) != archive["eligible_trade_messages"] or set(row["event_date_et"] for row in rows) != set(DATE_SCOPE):
        raise ValueError("The projected archive row counts or dates changed")
    index_events = {row["event_date_et"]: row for row in json.loads(index_body)["events"]}
    points = []
    for date in DATE_SCOPE:
        day = index_events[date]
        path = Path(day["packet_path"])
        packet = json.loads(read_file(path, bindings, day["packet_sha256"]))
        if day["precutoff_status"] != "complete_projection" or packet["event_date_et"] != date:
            raise ValueError("An event lacks its exact archive print packet")
        date_rows = [row for row in rows if row["event_date_et"] == date]
        if len(date_rows) != day["observed_trade_rows"] or len(date_rows) != len(packet["observations"]):
            raise ValueError("Archive and shared packet do not contain the same number of prints")
        order = lambda row: (datetime.fromisoformat(row["received_at_utc"]), row["hour_utc"],
                             row["row_ordinal"], row["archive_file"])
        first = min(date_rows, key=order)
        if any(value != first[key] for key, value in min(packet["observations"], key=order).items()):
            raise ValueError("Earliest archive row disagrees with shared input packet")
        condition, = [row for row in packet["conditions"] if row["condition_id"] == first["condition_id"]]
        venue = datetime.fromisoformat(first["venue_at_utc"])
        receive = datetime.fromisoformat(first["received_at_utc"])
        cutoff = datetime.fromisoformat(packet["decision_time_utc"])
        if (first["asset_id"] != condition[f"{first['token_side']}_asset_id"]
                or not FEE["CHANGE"] < datetime.fromisoformat(packet["start_inclusive_utc"]) <= venue <= receive < cutoff
                or receive - venue != datetime.resolution * (first["recv_lag_ms"] * 1000)):
            raise ValueError("Selected archive print lacks exact roster identity or valid pre-cutoff clocks")
        same_tx = [row for row in date_rows if row["transaction_hash"] == first["transaction_hash"]]
        points.append({**first, "event_group": day["event_group"], "cutoff_exclusive_utc": cutoff.isoformat(),
                       "archive_rows_scanned_in_date": len(date_rows), "archive_rows_for_transaction": len(same_tx),
                       "conflicting_archive_token_identity": len({(row["condition_id"], row["asset_id"]) for row in same_tx}) > 1})
    if len({row["transaction_hash"] for row in points}) != len(DATE_SCOPE):
        raise ValueError("The fixed sample contains repeated transaction hashes across dates")
    prior_rows = json.loads(previous_body)
    verified_prior = [row for row in prior_rows if row["fee_charged_and_collateral_transfers_verified"]]
    prior, = verified_prior
    if prior["event_date_et"] != "2026-11-24":
        raise ValueError("Expected exactly one earlier Nov24 strict transfer-flow validation")
    return {"selector": SELECTOR, "development_only": True, "dates_et": DATE_SCOPE, "points": points,
            "local_bindings_sha256": bindings,
            "documented_current_crypto_other_coefficient": DOCUMENTED_RATE, "official_current_fee_page": docs["documentation_url"],
            "prior_nov24_separate_strict_case": {
                field: prior[field] for field in ("transaction_hash", "condition_id", "fee_collateral_decimal", "fee_rate_arithmetic")
            }}


def freeze(output):
    selection = freeze_inputs()
    raw = canonical(selection)
    output.mkdir(parents=True, exist_ok=False)
    (output / "selection.json").write_bytes(raw)
    receipt = {"selection_sha256": digest(raw), "runner_sha256": digest(Path(__file__).read_bytes()),
               "frozen_before_rpc_at_utc": datetime.now(UTC).isoformat(), "network_requests": 0,
               "selected_transactions": len(selection["points"]), "selected_condition_ids": len({p["condition_id"] for p in selection["points"]})}
    (output / "selection_completion.json").write_bytes(canonical(receipt))
    print(f"Froze {len(selection['points'])} transactions with no RPC: {receipt['selection_sha256']}")


def block_key(receipt):
    return str(int(receipt["blockNumber"], 16))


def analyze(point, receipt, header, decimals):
    row = FEE["verify_candidate"](point, receipt, header, decimals)
    if row["status"] != "verified_taker_fee_log":
        return row
    shares = int(row["shares_units"])
    gross = int(row["gross_collateral_units"])
    fee = int(row["fee_collateral_units"])
    with localcontext() as context:
        context.prec = 72
        chain_price = Decimal(gross) / Decimal(shares)
        rounded = chain_price.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    quantity_equal = (Decimal(shares).scaleb(-6) == Decimal(point["reported_token_size"])) if decimals == 6 else None
    price_equal = rounded == Decimal(point["reported_token_price"])
    side_equal = row["taker_side"] == point["reported_side"]
    block = datetime.fromisoformat(row["block_time_utc"])
    venue = datetime.fromisoformat(point["venue_at_utc"])
    receive = datetime.fromisoformat(point["received_at_utc"])
    cutoff = datetime.fromisoformat(point["cutoff_exclusive_utc"])
    rate = row["fee_rate_arithmetic"][DOCUMENTED_RATE] if row["fee_rate_arithmetic"] else None
    exact_print = side_equal and price_equal and quantity_equal is True and point["archive_rows_for_transaction"] == 1
    if fee == 0:
        charge_status = "zero_fee_in_taker_log_only"
    elif row["fee_charged_and_collateral_transfers_verified"]:
        charge_status = "positive_fee_charge_and_strict_collateral_transfer"
    else:
        charge_status = "positive_fee_in_taker_log_only"
    return {**row, "archive_side_equals_canonical_taker_side": side_equal,
            "archive_price_equals_chain_price_rounded_to_archive_4dp": price_equal,
            "archive_quantity_equals_chain_taker_shares": quantity_equal,
            "chain_price_in_archive_precision": str(rounded),
            "chain_exact_match_to_single_archived_print": exact_print,
            "chain_inclusion_minus_archive_venue_ms": (block - venue) // (datetime.resolution * 1000),
            "chain_inclusion_minus_archive_collector_ms": (block - receive) // (datetime.resolution * 1000),
            "chain_included_before_decision_cutoff": block < cutoff,
            "fee_charge_status": charge_status,
            "current_category_rate_exponent_one_matches_5dp_floor_or_nearest": (
                (rate["exact_floor_5dp_match"] or rate["exact_nearest_half_up_5dp_match"]) if rate else None
            )}


def rpc_observations(points, attempts, output):
    query = FEE["rpc_batch"]
    txs = [point["transaction_hash"] for point in points]
    receipts = query("eth_getTransactionReceipt", [(tx, ("eth_getTransactionReceipt", [tx])) for tx in txs], attempts)
    blocks = sorted({int(block_key(receipt)) for receipt in receipts.values()})
    headers = query("eth_getBlockByNumber", [(str(block), ("eth_getBlockByNumber", [hex(block), False]))
                                            for block in blocks], attempts)
    scales = query("eth_call", [(str(block), ("eth_call", [{"to": FEE["AMOUNTS"]["PUSD"], "data": "0x313ce567"}, hex(block)]))
                                for block in blocks if str(block) in headers], attempts)
    if len(attempts) > 3 or sum(len(row["requested_keys"]) + 1 for row in attempts) > 12:
        raise ValueError("Unexpected RPC request budget")
    proof = {"rpc_url": RPC, "attempts": attempts, "collateral_decimals_raw": scales,
             "canonical_headers": {block: {key: header[key] for key in ("number", "hash", "timestamp", "parentHash")}
                                   for block, header in headers.items()}
             }
    topics = {FEE["TRADE"]["ORDER_FILLED"], FEE["TRADE"]["ORDERS_MATCHED"], FEE["FLOW"]["FEE_CHARGED"], FEE["FLOW"]["TRANSFER"]}
    emitters = {FEE["TRADE"]["STANDARD_EXCHANGE"], FEE["FLOW"]["COLLATERAL"]}
    proof["receipt_exchange_and_collateral_logs"] = {
        tx: {**{key: receipt[key] for key in ("blockNumber", "blockHash", "transactionHash", "transactionIndex", "status")},
             "logs": [log for log in receipt["logs"] if log["topics"] and log["topics"][0].lower() in topics
                      and log["address"].lower() in emitters]} for tx, receipt in receipts.items()
    }
    (output / "polygon_fee_proof.json").write_bytes(canonical(proof))
    return receipts, headers, scales


def audit(output):
    freeze_receipt_path, selection_path = (output / name for name in ("selection_completion.json", "selection.json"))
    freeze_receipt = json.loads(freeze_receipt_path.read_bytes())
    selection = freeze_inputs()
    raw = canonical(selection)
    if (raw != selection_path.read_bytes() or digest(raw) != freeze_receipt["selection_sha256"]
            or digest(Path(__file__).read_bytes()) != freeze_receipt["runner_sha256"] or freeze_receipt["network_requests"] != 0):
        raise ValueError("The immutable pre-RPC selector or archive inputs changed")
    with (output / "rpc_attempt_started.json").open("xb") as marker:
        marker.write(canonical({"recorded_at_utc": datetime.now(UTC).isoformat(), "selection_sha256": digest(raw),
                                "rpc_url": RPC, "retries_permitted": 0}))
    attempts, records, rpc_failure = [], [], None
    try:
        receipts, headers, decimals = rpc_observations(selection["points"], attempts, output)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        rpc_failure = f"{type(error).__name__}: {error}"
        receipts, headers, decimals = {}, {}, {}
    for point in selection["points"]:
        receipt = receipts.get(point["transaction_hash"])
        try:
            block = block_key(receipt) if receipt else None
            scale = int(decimals[block], 16) if block in decimals else None
            records.append(analyze(point, receipt, headers.get(block), scale))
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            records.append({**point, "status": "fee_evidence_unverified", "reason": str(error)})
    (output / "observed_taker_fees.json").write_bytes(canonical(records))
    canonical_count = sum(row["status"] == "verified_taker_fee_log" for row in records)
    fully_bound = [row for row in records if row.get("chain_exact_match_to_single_archived_print")
                   and row.get("fee_charged_and_collateral_transfers_verified")]
    report = {"state": "prefrozen_development_fee_audit_complete" if canonical_count == len(records) else "prefrozen_fee_audit_partial",
              "recorded_at_utc": datetime.now(UTC).isoformat(), "selection_sha256": digest(raw),
              "code_sha256": digest(Path(__file__).read_bytes()), "selector": SELECTOR,
              "development_only": True, "fixed_event_dates_et": DATE_SCOPE, "selected_transactions": len(records),
              "canonical_taker_fee_logs": canonical_count,
              "full_archive_print_matches": sum(row.get("chain_exact_match_to_single_archived_print", False) for row in records),
              "strict_collateral_flow_matches": sum(row.get("fee_charged_and_collateral_transfers_verified", False) for row in records),
              "combined_exact_print_and_strict_transfer_matches": len(fully_bound),
              "combined_rows_matching_documented_0_01_formula_at_stated_roundings": sum(
                  row["current_category_rate_exponent_one_matches_5dp_floor_or_nearest"] is True for row in fully_bound
              ),
              "verification_status_counts": dict(Counter(row["status"] for row in records)),
              "rpc_attempts": attempts, "rpc_failure": rpc_failure, "maximum_rpc_batch_posts": 3, "rpc_retries": 0,
              "paid_calls": 0, "settlement_outcomes_used": False, "models_run": 0, "orders_placed": 0,
              "formal_protocol_frozen": False, "strategy_net_returns_calculated": False,
              "official_category_fee_coefficient": selection["documented_current_crypto_other_coefficient"],
              "official_fee_page": selection["official_current_fee_page"],
              "limitations": [
                  "The category coefficient is a benchmark from receipt-bound current documentation. One observed match does not authenticate a historical schedule, rounding rule, or universal strategy deduction.",
                  "A zero in OrderFilled is a reported zero for that taker leg. A missing charge or unmatched receipt is unverified, not inferred zero. Maker rebates, bounties, subsidies and separate transfers are not estimated.",
                  "Receipt and header clocks measure inclusion at one-second resolution. Collector and venue stamps use millisecond precision and do not establish trade execution or local strategy availability.",
                  "Price, exact share amount and side are compared to the unique aggregate taker log without using them to select transactions. Multi-leg logs alone are weaker than exact collateral transfer proof.",
              ]}
    report["files_sha256"] = {path.name: digest(path.read_bytes()) for path in output.iterdir()}
    with (output / "completion.json").open("xb") as file:
        file.write(canonical(report))
    print(f"{canonical_count}/{len(records)} canonical taker fee logs; {len(fully_bound)} exact print plus strict transfer matches")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--freeze", action="store_true")
    args = parser.parse_args()
    (freeze if args.freeze else audit)(args.output)
