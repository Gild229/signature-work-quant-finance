import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy


EXCHANGE = "0xe111180000d2663c0091e4f400237545b87b996b"
COLLATERAL = "0xc011a7e12a19f7b1f670d46f03b03f3342e82dfb"
FILLED = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"
FEE_CHARGED = "0x55bb3cade9d43b798a4fe5ffdd05024b2d7870df53920673bfc7e68047cd0ab1"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
PINS = {
    "fee_completion": "114b5402793128977dd6628ef0f4c85ab237e1d835ae5ecd82312a63d0e50c0e",
    "subset_completion": "913f7a4ba93045880b495dc506e997e53e5c5b72ae553961cac4fd0e467c10f3",
    "subset_runner": "f33209d8967d5b82c32c8df1844eb5ea6e7c85df2d9687dc724d17d378884161",
}


def require(value, message):
    if not value:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def save(path, value):
    with path.open("xb") as handle:
        handle.write(canonical(value) + b"\n")


def pinned_json(path, expected, bindings):
    actual = digest(path)
    require(actual == expected, "Source hash mismatch: " + str(path))
    bindings[str(path.resolve())] = actual
    return json.loads(path.read_bytes())


def address_topic(value):
    require(re.fullmatch(r"0x[0-9a-fA-F]{64}", value) is not None
            and int(value[2:26], 16) == 0, "Invalid indexed address")
    return "0x" + value[-40:].lower()


def event_amount(log, emitter, topic, topic_count):
    require(log["address"].lower() == emitter and len(log["topics"]) == topic_count
            and log["topics"][0].lower() == topic and re.fullmatch(r"0x[0-9a-fA-F]{64}", log["data"]),
            "Event emitter, topic, layout or amount differs")
    return int(log["data"], 16)


def reconcile(side, roles, gross, fee, transfers):
    require(side in ("BUY", "SELL") and gross > 0 and fee > 0, "Unexpected fee-flow domain")
    require(set(roles) == {"taker_owner", "maker_owner", "exchange", "fee_receiver"}
            and len(set(roles.values())) == 4, "Custody roles are ambiguous")
    taker, maker, exchange, receiver = (roles[key] for key in ("taker_owner", "maker_owner", "exchange", "fee_receiver"))
    if side == "BUY":
        expected = [(taker, maker, gross), (taker, receiver, fee)]
        net = {taker: -gross - fee, maker: gross, exchange: 0, receiver: fee}
    else:
        require(fee < gross, "Sell fee consumes all proceeds")
        expected = [(maker, exchange, gross), (exchange, taker, gross - fee), (exchange, receiver, fee)]
        net = {taker: gross - fee, maker: -gross, exchange: 0, receiver: fee}
    observed = [(row["from"], row["to"], row["amount_units"]) for row in transfers]
    require(Counter(observed) == Counter(expected), "Collateral transfer edges differ from the strict fee-flow pattern")
    actual = dict.fromkeys(roles.values(), 0)
    for sender, recipient, amount in observed:
        require(amount > 0 and sender in actual and recipient in actual, "Unexpected collateral transfer")
        actual[sender] -= amount
        actual[recipient] += amount
    require(actual == net and sum(actual.values()) == 0, "Collateral flow does not reconcile")
    return {name: str(actual[account]) for name, account in roles.items()}


def verify_one(previous, fee_row, target, chain, subset_audit):
    rechecked = subset_audit["inspect_row"](fee_row, target, chain)
    require(canonical(rechecked) == canonical(previous), "Subset row differs on independent source recheck")
    require(previous["strict_subset"] is True and previous["maker_leg_count"] == 1
            and previous["maker_fee_units"] == ["0"] and not previous["builder_nonzero"]
            and not previous["metadata_nonzero"], "Only the prior unambiguous fee subset is eligible")
    receipt = chain["receipts"][previous["transaction_hash"]]
    require(len({int(log["logIndex"], 16) for log in receipt["logs"]}) == len(receipt["logs"]), "Duplicate receipt log index")
    for log in receipt["logs"]:
        require(log.get("removed", False) is False
                and log["transactionHash"].lower() == receipt["transactionHash"].lower()
                and log["blockHash"].lower() == receipt["blockHash"].lower()
                and int(log["blockNumber"], 16) == int(receipt["blockNumber"], 16)
                and int(log["transactionIndex"], 16) == int(receipt["transactionIndex"], 16),
                "Receipt log identity differs")
    by_index = {int(log["logIndex"], 16): log for log in receipt["logs"]}
    taker_log = by_index[previous["log_index"]]
    maker_log = by_index[previous["maker_log_indices"][0]]
    require(taker_log["address"].lower() == maker_log["address"].lower() == EXCHANGE
            and taker_log["topics"][0].lower() == maker_log["topics"][0].lower() == FILLED,
            "Incorrect exchange fill emitter")
    taker, maker = address_topic(taker_log["topics"][2]), address_topic(maker_log["topics"][2])
    charged = [log for log in receipt["logs"] if log["address"].lower() == EXCHANGE
               and log["topics"][0].lower() == FEE_CHARGED]
    require(len(charged) == 1, "Expected one exchange fee-charge event for the strict one-leg group")
    charge = charged[0]
    fee = event_amount(charge, EXCHANGE, FEE_CHARGED, 2)
    require(fee == int(previous["fee_collateral_units"]) == int(fee_row["fee_collateral_units"]),
            "FeeCharged differs from OrderFilled fee")
    receiver = address_topic(charge["topics"][1])
    transfer_logs = [log for log in receipt["logs"] if log["address"].lower() == COLLATERAL
                     and log["topics"][0].lower() == TRANSFER]
    transfers = [{"log_index": int(log["logIndex"], 16), "from": address_topic(log["topics"][1]),
                  "to": address_topic(log["topics"][2]),
                  "amount_units": event_amount(log, COLLATERAL, TRANSFER, 3)} for log in transfer_logs]
    roles = {"taker_owner": taker, "maker_owner": maker, "exchange": EXCHANGE, "fee_receiver": receiver}
    gross = int(previous["gross_collateral_units"])
    net = reconcile(previous["side"], roles, gross, fee, transfers)
    role_names = {account: name for name, account in roles.items()}
    return {key: previous[key] for key in ("raw_archive_id", "event_date_et", "condition_id", "token_id",
                                         "transaction_hash", "canonical_block", "block_hash", "side",
                                         "receipt_sha256", "header_sha256")} | {
        "status": "receipt_collateral_flow_reconciled", "collateral_address": COLLATERAL,
        "collateral_decimals": 6, "gross_collateral_units": str(gross), "fee_collateral_units": str(fee),
        "taker_fill_log_index": previous["log_index"], "maker_fill_log_index": previous["maker_log_indices"][0],
        "fee_charged_log_index": int(charge["logIndex"], 16), "role_addresses": roles,
        "collateral_transfers": [{"log_index": row["log_index"], "from_role": role_names[row["from"]],
                                   "to_role": role_names[row["to"]], "amount_units": str(row["amount_units"])}
                                  for row in transfers],
        "receipt_transfer_net_change_units": net, "fee_receiver_inflow_equals_fee": True,
        "full_collateral_edge_multiset_matches": True,
    }


def check_artificial():
    roles = {"taker_owner": "t", "maker_owner": "m", "exchange": "e", "fee_receiver": "r"}
    buy = [{"from": "t", "to": "m", "amount_units": 100}, {"from": "t", "to": "r", "amount_units": 3}]
    sell = [{"from": "m", "to": "e", "amount_units": 100}, {"from": "e", "to": "t", "amount_units": 97},
            {"from": "e", "to": "r", "amount_units": 3}]
    require(reconcile("BUY", roles, 100, 3, buy)["taker_owner"] == "-103", "Buy fixture failed")
    require(reconcile("SELL", roles, 100, 3, sell)["taker_owner"] == "97", "Sell fixture failed")
    failed = 0
    for transfers in ([buy[0], {**buy[1], "from": "m"}],
                      [buy[0], {**buy[1], "amount_units": 4}],
                      buy + [{"from": "r", "to": "t", "amount_units": 3}]):
        try:
            reconcile("BUY", roles, 100, 3, transfers)
        except ValueError:
            failed += 1
    require(failed == 3, "Invalid flow fixture was accepted")
    try:
        event_amount({"address": EXCHANGE, "topics": [TRANSFER, "0x" + "0" * 64, "0x" + "0" * 64],
                      "data": "0x" + "0" * 63 + "3"}, COLLATERAL, TRANSFER, 3)
    except ValueError:
        failed += 1
    require(failed == 4, "Wrong collateral emitter was accepted")
    return {"evidence_class": "artificial_accounting_checks_only", "checks_passed": 6,
            "checks": ["buy_gross_plus_fee", "sell_net_of_fee", "reject_fee_from_wrong_owner",
                       "reject_one_unit_fee_mismatch", "reject_refunded_fee_despite_equal_inflow",
                       "reject_wrong_collateral_emitter"], "strategy_results": False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fee-source", required=True, type=Path)
    parser.add_argument("--subset-source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    require(not args.output.exists(), "Use a new output directory; prior evidence is immutable")
    bindings = {}
    fee_completion = pinned_json(args.fee_source / "completion.json", PINS["fee_completion"], bindings)
    subset_completion = pinned_json(args.subset_source / "completion.json", PINS["subset_completion"], bindings)
    require(subset_completion["source_completion_sha256"] == PINS["fee_completion"], "Fee and subset receipts are not bound")
    subset_runner = Path(__file__).with_name("48_check_polymarket_fee_regime_samples.py")
    require(digest(subset_runner) == subset_completion["runner_sha256"] == PINS["subset_runner"], "Subset audit implementation changed")
    bindings[str(subset_runner.resolve())] = PINS["subset_runner"]
    subset_audit = runpy.run_path(str(subset_runner))
    source = {}
    for name in ("public_chain_evidence.json", "verified_development_fill_fees.json", "selected_targets.json"):
        require(fee_completion["files_sha256"][name] == subset_completion["source_files_sha256"][name], "Source artifact bindings disagree")
        source[name] = pinned_json(args.fee_source / name, fee_completion["files_sha256"][name], bindings)
    subset_rows = pinned_json(args.subset_source / "fill_classifications_and_comparisons.json",
                              subset_completion["files_sha256"]["fill_classifications_and_comparisons.json"], bindings)
    fee_rows = source["verified_development_fill_fees.json"]
    targets = source["selected_targets.json"]
    chain = source["public_chain_evidence.json"]
    require(len(fee_rows) == len(subset_rows) == len(targets) == 44
            and len({row["raw_archive_id"] for row in fee_rows}) == 44
            and len({row["raw_archive_id"] for row in subset_rows}) == 44
            and {row["raw_archive_id"] for row in fee_rows} == {row["raw_archive_id"] for row in subset_rows} == set(targets),
            "Original 44-record scope differs")
    require(chain["collateral_address"].lower() == COLLATERAL
            and fee_completion["historical_collateral_decimals_verified_at_bounds"] is True
            and len(chain["decimals"]) == 2 and all(int(value, 16) == 6 for value in chain["decimals"].values()),
            "Historical collateral identity or scale differs")
    selected = [row for row in subset_rows if row["strict_subset"]]
    require(len(selected) == subset_completion["strict_subset_fills"] == 14, "Strict source subset differs")
    by_id = {row["raw_archive_id"]: row for row in fee_rows}
    checked = [verify_one(row, by_id[row["raw_archive_id"]], targets[row["raw_archive_id"]], chain, subset_audit)
               for row in selected]
    artificial = check_artificial()
    args.output.mkdir(parents=True)
    save(args.output / "fee_transfer_rows.json", checked)
    save(args.output / "artificial_checks.json", artificial)
    files = {path.name: digest(path) for path in sorted(args.output.iterdir())}
    completion = {
        "state": "offline_strict_single_leg_fee_transfers_reconciled", "recorded_at_utc": datetime.now(UTC).isoformat(),
        "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__)),
        "source_files_sha256": bindings, "files_sha256": files,
        "source_roster_fills": 44, "strict_subset_fills": len(checked), "fee_charged_matches": len(checked),
        "exact_collateral_flow_matches": len(checked), "collateral_transfer_logs": sum(len(row["collateral_transfers"]) for row in checked),
        "by_date": dict(sorted(Counter(row["event_date_et"] for row in checked).items())),
        "by_taker_side": dict(sorted(Counter(row["side"] for row in checked).items())),
        "artificial_checks_passed": artificial["checks_passed"], "development_only": True,
        "network_calls": 0, "outcome_labels_read": False, "strategy_returns_computed": False,
        "fee_schedule_verified": False, "historical_balance_state_queried": False, "formal_fee_parameter_selected": False,
        "source_architecture_references": {
            "fee_event_abi": "https://github.com/Polymarket/ctf-exchange-v2/blob/ccc0596074f4dfd62c944fbca4de252893b82b4b/src/exchange/interfaces/IFees.sol",
            "fee_transfer_architecture": "https://github.com/Polymarket/ctf-exchange-v2/blob/ccc0596074f4dfd62c944fbca4de252893b82b4b/src/exchange/mixins/Trading.sol",
            "canonical_contract_addresses": "https://docs.polymarket.com/resources/contracts",
        },
        "limits": ["This audit reads only pre-existing, hash-bound successful receipts and corroborated block headers; no fresh RPC request or canonicality check was made.",
                   "The strict subset has one same-token opposite-side maker leg, exactly corresponding amounts, zero maker fee, and no builder or metadata attribution.",
                   "All collateral Transfer edges in each selected receipt must match the declared BUY or SELL custody pattern; matching receiver inflow alone is insufficient.",
                   "Net changes are reconstructed from emitted Transfer logs, not independently queried account balance states or a deployed-runtime source-code equivalence proof.",
                   "The gross-plus-fee BUY pattern and gross-minus-fee SELL pattern do not establish a full market tariff, rate-change time, future rounding, rebates, or multi-leg execution.",
                   "Observed historical fees and transfers do not establish fills, costs or returns for a hypothetical strategy."],
    }
    save(args.output / "completion.json", completion)
    require(all(digest(args.output / name) == expected for name, expected in files.items()), "Output hashes changed")
    require(all(digest(Path(path)) == expected for path, expected in bindings.items()), "Input hashes changed")
    require(digest(Path(__file__)) == completion["runner_sha256"], "Runner changed")
    print(json.dumps({key: completion[key] for key in ("state", "strict_subset_fills", "fee_charged_matches",
                                                       "exact_collateral_flow_matches", "collateral_transfer_logs",
                                                       "by_date", "by_taker_side", "artificial_checks_passed")}
                     | {"artifact_hashes_verified": True}, sort_keys=True))


if __name__ == "__main__":
    main()
