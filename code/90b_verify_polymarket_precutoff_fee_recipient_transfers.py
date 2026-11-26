import argparse
from collections import Counter
from datetime import UTC, datetime
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
BASE_PATH = HERE / "90_audit_polymarket_nov21_23_precutoff_taker_fees.py"
BASE = runpy.run_path(str(BASE_PATH))
FEE = BASE["FEE"]
FLOW, TRADE, AMOUNTS = (FEE[key] for key in ("FLOW", "TRADE", "AMOUNTS"))
ROOT = BASE["ROOT"]
SOURCE = BASE["OUTPUT"]
OUTPUT = ROOT / "polymarket_nov21_23_precutoff_fee_transfers_20261126"
CANONICAL = BASE["canonical"]
DIGEST = BASE["digest"]


def fee_flow(row, receipt):
    if not row["chain_exact_match_to_single_archived_print"] or row["taker_side"] != "BUY" or row["collateral_decimals"] != 6:
        raise ValueError("This supplemental test is confined to the three exact native BUY prints")
    tx = row["transaction_hash"]
    block = row["block_number"]
    block_hash = row["block_hash"]
    logs = receipt["logs"]
    if (receipt["transactionHash"].lower() != tx or receipt["blockHash"].lower() != block_hash
            or int(receipt["blockNumber"], 16) != block or receipt["status"] != "0x1"
            or len({log["logIndex"] for log in logs}) != len(logs)
            or any(log["transactionHash"].lower() != tx or log["blockHash"].lower() != block_hash
                   or int(log["blockNumber"], 16) != block or log["transactionIndex"] != receipt["transactionIndex"]
                   or log.get("removed", False) for log in logs)):
        raise ValueError("Receipt or retained log identity differs from the canonical anchor")
    matches = TRADE["find_taker_logs"](receipt)
    valid, = [key for key, index in matches if index == row["taker_fill_log_index"] and str(key[3]) == row["asset_id"]]
    if valid[2] != 0 or valid[4] != int(row["gross_collateral_units"]) or valid[5] != int(row["shares_units"]):
        raise ValueError("The exact canonical aggregate taker amounts or side changed")
    filled_topic = TRADE["ORDER_FILLED"]
    fills = [FEE["FEES"]["decode_fill"](log) for log in logs if log["topics"][0].lower() == filled_topic
             and log["address"].lower() == FLOW["EXCHANGE"]]
    fill, = [fill for fill in fills if fill["log_index"] == row["taker_fill_log_index"] and fill["order_hash"] == row["order_hash"]]
    maker_fills = [leg for leg in fills if leg["log_index"] < fill["log_index"] and leg["taker"] == fill["maker"]]
    fee = fill["fee"]
    if (fee <= 0 or fee != int(row["fee_collateral_units"]) or fill["builder"] or fill["metadata"]
            or len(fills) != 1 + len(maker_fills) or not maker_fills
            or any(leg["fee"] or leg["builder"] or leg["metadata"] for leg in maker_fills)):
        raise ValueError("Observed fee cannot be isolated to this direct or mixed aggregate taker group")
    charges = [log for log in logs if log["address"].lower() == FLOW["EXCHANGE"]
               and log["topics"][0].lower() == FLOW["FEE_CHARGED"]]
    charge, = charges
    if FLOW["event_amount"](charge, FLOW["EXCHANGE"], FLOW["FEE_CHARGED"], 2) != fee:
        raise ValueError("Unique FeeCharged amount does not equal the aggregate OrderFilled field")
    receiver = FLOW["address_topic"](charge["topics"][1])
    taker, exchange = fill["maker"], FLOW["EXCHANGE"]
    if receiver in {taker, exchange, *(leg["maker"] for leg in maker_fills)}:
        raise ValueError("The fee receiver is not distinct from execution roles")
    transfers = [
        {"log_index": int(log["logIndex"], 16), "from": FLOW["address_topic"](log["topics"][1]),
         "to": FLOW["address_topic"](log["topics"][2]),
         "amount": FLOW["event_amount"](log, FLOW["COLLATERAL"], FLOW["TRANSFER"], 3)}
        for log in logs if log["address"].lower() == FLOW["COLLATERAL"] and log["topics"][0].lower() == FLOW["TRANSFER"]
    ]
    receiver_in, = [item for item in transfers if item["to"] == receiver]
    allowed = {taker: "direct_taker_to_fee_receiver", exchange: "exchange_to_fee_receiver"}
    sender = receiver_in["from"]
    taker_out = sum(item["amount"] for item in transfers if item["from"] == taker)
    taker_in = sum(item["amount"] for item in transfers if item["to"] == taker)
    if (receiver_in["amount"] != fee or sender not in allowed or taker_in
            or taker_out != int(row["gross_collateral_units"]) + fee
            or any(item["from"] == receiver for item in transfers)
            or receiver_in["log_index"] <= int(charge["logIndex"], 16)):
        raise ValueError("The exact fee-receiver and aggregate taker cash flows are not established")
    if sender == exchange:
        funding, = [item for item in transfers if item["from"] == taker]
        if funding["to"] != exchange or funding["amount"] != taker_out or funding["log_index"] >= receiver_in["log_index"]:
            raise ValueError("The taker's exact gross-plus-fee transfer into the exchange was not identified")
    arithmetic = FEE["FEES"]["compare_fee"](int(row["shares_units"]), int(row["gross_collateral_units"]),
                                           fee, FEE["RATES"]["0.01"])
    return {key: row[key] for key in ("event_date_et", "condition_id", "asset_id", "transaction_hash",
                                      "block_number", "block_hash", "taker_fill_log_index", "fee_collateral_decimal",
                                      "fee_collateral_units", "shares_units", "gross_collateral_units")} | {
        "aggregate_maker_fill_count": len(maker_fills),
        "maker_legs_match_target_token": [str(leg["token"]) == row["asset_id"] for leg in maker_fills],
        "unique_fee_charged_log_index": int(charge["logIndex"], 16),
        "unique_fee_recipient_collateral_transfer_log_index": receiver_in["log_index"],
        "fee_transfer_route": allowed[sender],
        "fee_recipient_collateral_inflow_units": str(receiver_in["amount"]),
        "taker_total_collateral_outflow_units": str(taker_out),
        "observed_aggregate_fee_and_taker_cash_debit_verified": True,
        "published_0_01_exponent_one_exact_aggregate_arithmetic": arithmetic,
        "full_multi_leg_flow_decomposition_verified": False,
    }


def export(output):
    bindings = {}
    receipt, observed = BASE["read_bound"](SOURCE, "observed_taker_fees.json", bindings)
    _, proof = BASE["read_bound"](SOURCE, "polygon_fee_proof.json", bindings)
    if (receipt["code_sha256"] != DIGEST(BASE_PATH.read_bytes())
            or receipt["state"] != "prefrozen_development_fee_audit_complete"
            or receipt["canonical_taker_fee_logs"] != 3 or receipt["full_archive_print_matches"] != 3):
        raise ValueError("The indispensable first-stage fee audit changed or lacks completed print matches")
    observed, proof = json.loads(observed), json.loads(proof)
    if len(observed) != 3 or {row["event_date_et"] for row in observed} != set(BASE["DATE_SCOPE"]):
        raise ValueError("Unexpected date scope or sample count")
    chain_logs = proof["receipt_exchange_and_collateral_logs"]
    if chain_logs.keys() != {row["transaction_hash"] for row in observed}:
        raise ValueError("Restricted RPC proof does not bind precisely the three prefrozen prints")
    records = [fee_flow(row, chain_logs[row["transaction_hash"]]) for row in observed]
    output.mkdir(parents=True, exist_ok=False)
    body = CANONICAL(records)
    (output / "verified_aggregate_fee_transfers.json").write_bytes(body)
    result = {"state": "aggregate_11_21_to_23_fee_recipient_evidence_verified", "development_only": True,
              "recorded_at_utc": datetime.now(UTC).isoformat(), "scope_et": BASE["DATE_SCOPE"], "records": len(records),
              "verified_fee_receiver_and_taker_cash_debit": len(records), "distinct_conditions": len({r["condition_id"] for r in records}),
              "route_counts": dict(Counter(row["fee_transfer_route"] for row in records)),
              "exact_aggregate_0_01_5dp_floor_matches": sum(
                  row["published_0_01_exponent_one_exact_aggregate_arithmetic"]["exact_floor_5dp_match"] for row in records
              ),
              "exact_aggregate_0_01_5dp_nearest_matches": sum(
                  row["published_0_01_exponent_one_exact_aggregate_arithmetic"]["exact_nearest_half_up_5dp_match"] for row in records
              ),
              "source_files_sha256": bindings, "decoder_sha256": DIGEST(BASE_PATH.read_bytes()),
              "runner_sha256": DIGEST(Path(__file__).read_bytes()), "files_sha256": {"verified_aggregate_fee_transfers.json": DIGEST(body)},
              "network_calls": 0, "outcomes_read": False, "models_run": 0, "orders_placed": 0, "returns_computed": False,
              "universally_applicable_fee_schedule_established": False,
              "limitations": ["This verifies receipt-level recipient inflow and the taker's gross-plus-fee outflow for three multi-maker BUY matches. It does not reconcile every maker-side transfer or token lifecycle.",
                              "The same aggregate floor arithmetic matches all three samples. Aggregate versus per-leg rounding, zero minimums, rebates and bounties remain unverified.",
                              "These observed trade payments do not assign a tariff to other execution times, sizes, market types or hypothetical strategies."]}
    (output / "completion.json").write_bytes(CANONICAL(result))
    print(f"{len(records)} aggregate fee-recipient transfers and taker cash debits verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    export(parser.parse_args().output)
