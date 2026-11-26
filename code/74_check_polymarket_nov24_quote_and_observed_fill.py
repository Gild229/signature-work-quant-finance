from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path


ROOT = Path("/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009")
OUTPUT = ROOT / "polymarket_nov24_prior_quote_fill_check_20261126"


def read_bound(directory, filename, bindings):
    folder = ROOT / directory
    receipt_path, path = folder / "completion.json", folder / filename
    receipt_data, file_data = receipt_path.read_bytes(), path.read_bytes()
    receipt = json.loads(receipt_data)
    file_hash = sha256(file_data).hexdigest()
    if receipt["files_sha256"][filename] != file_hash:
        raise ValueError(f"Receipt mismatch for {path}")
    bindings.update({str(receipt_path): sha256(receipt_data).hexdigest(), str(path): file_hash})
    return receipt, json.loads(file_data)


def quote_check():
    bindings = {}
    witness_receipt, witness = read_bound("polymarket_nov24_fee_book_witness_20261126",
                                          "fee_book_witness_pair.json", bindings)
    _, depths = read_bound("polymarket_nov21_24_v31_depth_20261126", "snapshot_depth_summary.json", bindings)
    _, fees = read_bound("polymarket_post_fee_taker_sample_20261126", "observed_taker_fees.json", bindings)
    point = witness["point"]
    book_record = witness["records"]["book"]
    trade_record = witness["records"]["last_trade_price"]
    identity = (point["event_date_et"], point["condition_id"], point["asset_id"])
    book, = (row for row in depths if (row["event_date_et"], row["condition_id"], row["asset_id"]) == identity
             and row["archive_partition"] == book_record["archive_part"]
             and datetime.fromisoformat(row["collector_time_utc"]) ==
             datetime.fromisoformat(book_record["collector_received_at_utc"])
             and datetime.fromisoformat(row["venue_time_utc"]) == datetime.fromisoformat(book_record["venue_at_utc"]))
    fill, = (row for row in fees if (row["event_date_et"], row["condition_id"], row["asset_id"]) == identity
             and row["transaction_hash"] == point["transaction_hash"]
             and datetime.fromisoformat(row["collector_received_at_utc"]) ==
             datetime.fromisoformat(trade_record["collector_received_at_utc"]))
    if (not witness_receipt["same_retained_witness"] or not witness_receipt["shared_primary_sequence_order"]
            or book["result"] != "valid_uncrossed_two_sided_depth" or not fill["strict_single_maker_group"]
            or not fill["fee_charged_and_collateral_transfers_verified"] or fill["taker_side"] != "BUY"):
        raise ValueError("The retained observation is not a strict, time-ordered buy-side diagnostic")
    ask, ask_size = Decimal(book["best_ask"]), Decimal(book["best_ask_size"])
    units = Decimal(10) ** fill["collateral_decimals"]
    gross, fee, shares = (Decimal(fill[key]) / units
                          for key in ("gross_collateral_units", "fee_collateral_units", "shares_units"))
    if not all(value.is_finite() and value > 0 for value in (ask, ask_size, gross, fee, shares)):
        raise ValueError("Unexpected non-positive or non-finite quote or fill amounts")
    if gross + fee != -Decimal(fill["net_collateral_changes_units"]["taker_owner"]) / units:
        raise ValueError("Observed cost does not reconcile to the retained collateral transfers")
    return {"condition_id": point["condition_id"], "asset_id": point["asset_id"],
            "transaction_hash": point["transaction_hash"], "token_side": book["outcome_token_side"],
            "strike_usdt": fill["strike_usdt"], "taker_side": fill["taker_side"],
            "quote_to_trade_received_ms": witness["archive_collector_difference_ms"],
            "prior_best_ask_price_pusd": str(ask), "prior_best_ask_shares": str(ask_size),
            "observed_fill_shares": str(shares), "observed_fill_price_pusd": str(gross / shares),
            "observed_gross_cost_pusd": str(gross), "observed_taker_fee_pusd": str(fee),
            "observed_total_cost_pusd": str(gross + fee),
            "prior_ask_price_equals_fill_price": ask * shares == gross,
            "prior_best_ask_displayed_size_covers_fill_quantity": ask_size >= shares}, bindings


def main():
    result, bindings = quote_check()
    OUTPUT.mkdir()
    output = OUTPUT / "prior_quote_and_observed_fill.json"
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    receipt = {"status": "completed", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "scope": "One observed November 24 trade in a known development date",
               "files_sha256": {output.name: sha256(output.read_bytes()).hexdigest()},
               "input_files_sha256": bindings, "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
               "network_requests": 0, "orders_simulated": 0, "strategy_returns_calculated": False,
               "settlement_outcomes_read": False, "historical_execution_verified": False,
               "limitation": "Agreement with an earlier displayed quote cannot establish continuity or a hypothetical order fill."}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
