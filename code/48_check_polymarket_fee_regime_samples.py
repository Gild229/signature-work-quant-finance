import argparse
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path


EXCHANGE = "0xe111180000d2663c0091e4f400237545b87b996b"
FILLED = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"
MATCHED = "0x174b3811690657c217184f89418266767c87e4805d09680c39fc9c031c0cab7c"
DATES = {"2026-04-30", "2026-05-06", "2026-05-12"}
RATES = {"0.072": Fraction(72, 1000), "0.07": Fraction(7, 100)}
INPUT_HASHES = {
    "selected_targets.json": "eaff2da459ec992642393c9b1fb5e18f2b7fd2d637a977b672cb0d6d91a4fba6",
    "verified_development_fill_fees.json": "db0ddfb1466a6e72be8ce0c0626ccf907c6b551b2cbcb864d80d5f28ec6c4d05",
    "public_chain_evidence.json": "16c4907659114df4954b8af83897020358accb326ef7bcc6ec22c1f34f7f721e",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def save(path, value):
    with path.open("xb") as handle:
        handle.write(canonical(value) + b"\n")


def words(data, count):
    require(isinstance(data, str) and data.startswith("0x") and len(data) == 2 + 64 * count,
            "Unexpected ABI data length")
    return [int(data[offset:offset + 64], 16) for offset in range(2, len(data), 64)]


def address(topic):
    require(len(topic) == 66 and int(topic[2:26], 16) == 0, "Malformed indexed address")
    return "0x" + topic[-40:].lower()


def decode_fill(log):
    require(len(log["topics"]) == 4 and log["topics"][0].lower() == FILLED, "Not a V2 fill")
    values = words(log["data"], 7)
    require(values[0] in (0, 1), "Unknown order side")
    return {
        "log_index": int(log["logIndex"], 16), "order_hash": log["topics"][1].lower(),
        "maker": address(log["topics"][2]), "taker": address(log["topics"][3]),
        **dict(zip(("side", "token", "maker_amount", "taker_amount", "fee", "builder", "metadata"), values)),
    }


def classify(taker, makers):
    if len(makers) != 1:
        return "multiple_maker_legs_excluded"
    maker = makers[0]
    if (maker["token"] == taker["token"] and maker["side"] == 1 - taker["side"]
            and maker["maker_amount"] == taker["taker_amount"]
            and maker["taker_amount"] == taker["maker_amount"]):
        return "single_same_token_opposite_side_exact_amounts"
    if maker["token"] != taker["token"] and maker["side"] == taker["side"]:
        return "single_other_token_same_side_excluded"
    return "single_other_pattern_excluded"


def fraction_record(value):
    with localcontext() as context:
        context.prec = 60
        readable = str(Decimal(value.numerator) / Decimal(value.denominator))
    return {"numerator": str(value.numerator), "denominator": str(value.denominator),
            "decimal_display_only": readable}


def compare_fee(shares_units, collateral_units, fee_units, rate):
    require(shares_units > 0 and 0 < collateral_units < shares_units and fee_units >= 0,
            "Fee comparison requires positive shares and a price strictly between zero and one")
    shares = Fraction(shares_units, 10**6)
    price = Fraction(collateral_units, shares_units)
    observed = Fraction(fee_units, 10**6)
    expected = rate * shares * price * (1 - price)
    floor_units = 10 * (expected * 10**5).__floor__()
    nearest_units = 10 * (expected * 10**5 + Fraction(1, 2)).__floor__()
    residual = observed - expected
    return {"expected_unrounded_collateral": fraction_record(expected),
            "observed_minus_expected_collateral": fraction_record(residual),
            "floor_5dp_fee_collateral_units": str(floor_units),
            "exact_floor_5dp_match": fee_units == floor_units,
            "nearest_half_up_5dp_fee_collateral_units": str(nearest_units),
            "exact_nearest_half_up_5dp_match": fee_units == nearest_units,
            "absolute_residual_less_than_one_5dp_unit": abs(residual) < Fraction(1, 10**5)}


def inspect_row(row, target, chain):
    require(row["status"] == "canonical_fee_log_verified" and row["archive_fee_exact_decimal_match"] is True,
            "Source row is not a verified fee")
    for key in ("raw_archive_id", "event_date_et", "event_group", "condition_id", "token_id",
                "transaction_hash", "canonical_block", "block_hash", "log_index", "order_hash"):
        require(row[key] == target[key], "Verified row differs from its selected target: " + key)
    receipt = chain["receipts"][row["transaction_hash"]]
    header = chain["headers"][str(row["canonical_block"])]
    require(sha256(canonical(receipt)).hexdigest() == row["receipt_sha256"], "Receipt digest differs")
    require(sha256(canonical(header)).hexdigest() == row["header_sha256"], "Header digest differs")
    require(receipt["status"] == "0x1" and receipt["transactionHash"].lower() == row["transaction_hash"]
            and int(receipt["blockNumber"], 16) == row["canonical_block"]
            and int(header["number"], 16) == row["canonical_block"]
            and receipt["blockHash"].lower() == row["block_hash"] == header["hash"].lower(),
            "Canonical receipt identity differs")
    stamp = datetime.fromtimestamp(int(header["timestamp"], 16), UTC).isoformat(timespec="milliseconds")
    require(stamp == target["canonical_polygon_block_time_utc"], "Recorded block time differs")
    logs = sorted([log for log in receipt["logs"] if log["address"].lower() == EXCHANGE
                   and log["topics"][0].lower() in (FILLED, MATCHED)],
                  key=lambda log: int(log["logIndex"], 16))
    require(len({int(log["logIndex"], 16) for log in logs}) == len(logs), "Duplicate log index")
    require(all(log.get("removed", False) is False and log["transactionHash"].lower() == row["transaction_hash"]
                and log["blockHash"].lower() == row["block_hash"] for log in logs), "Unsafe log binding")
    matched = [log for log in logs if log["topics"][0].lower() == MATCHED]
    require(len(matched) == 1, "This bounded sample must have exactly one match group per transaction")
    fills = [decode_fill(log) for log in logs if log["topics"][0].lower() == FILLED]
    selected = [fill for fill in fills if fill["log_index"] == row["log_index"]]
    require(len(selected) == 1, "Missing unique selected taker fill")
    taker = selected[0]
    match = matched[0]
    require(len(match["topics"]) == 3 and taker["taker"] == EXCHANGE
            and match["topics"][1].lower() == taker["order_hash"] == row["order_hash"]
            and address(match["topics"][2]) == taker["maker"]
            and words(match["data"], 4) == [taker[key] for key in ("side", "token", "maker_amount", "taker_amount")]
            and int(match["logIndex"], 16) > taker["log_index"], "OrdersMatched does not corroborate taker fill")
    makers = [fill for fill in fills if fill["log_index"] < taker["log_index"]]
    require(len(makers) >= 1 and len(makers) == len(fills) - 1
            and all(fill["taker"] == taker["maker"] for fill in makers), "Ambiguous maker-leg grouping")
    shares, collateral = ((taker["taker_amount"], taker["maker_amount"]) if taker["side"] == 0
                          else (taker["maker_amount"], taker["taker_amount"]))
    require(str(shares) == row["shares_units"] and str(collateral) == row["gross_collateral_units"]
            and str(taker["fee"]) == row["fee_collateral_units"] and str(taker["token"]) == row["token_id"]
            and row["side"] == ("BUY" if taker["side"] == 0 else "SELL"), "Decoded amounts differ from fee row")
    kind = classify(taker, makers)
    strict = kind == "single_same_token_opposite_side_exact_amounts"
    result = {key: row[key] for key in ("raw_archive_id", "event_date_et", "event_group", "condition_id",
                                      "token_id", "transaction_hash", "canonical_block", "block_hash", "log_index")}
    result.update({"canonical_block_time_utc": stamp, "classification": kind, "strict_subset": strict,
                   "maker_leg_count": len(makers), "maker_log_indices": [fill["log_index"] for fill in makers],
                   "maker_fee_units": [str(fill["fee"]) for fill in makers],
                   "orders_matched_log_index": int(match["logIndex"], 16), "side": row["side"],
                   "shares_units": str(shares), "gross_collateral_units": str(collateral),
                   "fee_collateral_units": str(taker["fee"]), "builder_nonzero": taker["builder"] != 0,
                   "metadata_nonzero": taker["metadata"] != 0, "receipt_sha256": row["receipt_sha256"],
                   "header_sha256": row["header_sha256"], "candidate_comparisons": None})
    if strict:
        result["price_exact"] = fraction_record(Fraction(collateral, shares))
        result["candidate_comparisons"] = {name: compare_fee(shares, collateral, taker["fee"], rate)
                                           for name, rate in RATES.items()}
    return result


def artificial_checks():
    taker = {"token": 1, "side": 1, "maker_amount": 400000000, "taker_amount": 60000000}
    maker = {"token": 1, "side": 0, "maker_amount": 60000000, "taker_amount": 400000000}
    require(classify(taker, [maker]) == "single_same_token_opposite_side_exact_amounts", "Single-leg fixture failed")
    require(classify(taker, [maker, maker]) == "multiple_maker_legs_excluded", "Multiple legs incorrectly admitted")
    require(classify(taker, [{**maker, "token": 2}]) != "single_same_token_opposite_side_exact_amounts",
            "Different-token fixture incorrectly admitted")
    seventy = compare_fee(400000000, 60000000, 3570000, RATES["0.07"])
    seventy_two = compare_fee(400000000, 60000000, 3570000, RATES["0.072"])
    require(seventy["exact_floor_5dp_match"] and not seventy_two["exact_floor_5dp_match"], "Exact fee fixture failed")
    asymmetric = compare_fee(10100000, 10059600, 2890, RATES["0.072"])
    require(asymmetric["exact_floor_5dp_match"] and not asymmetric["exact_nearest_half_up_5dp_match"],
            "Rounding-asymmetry fixture failed")
    return {"kind": "artificial_algorithm_checks_only", "passed": 5,
            "checks": ["single_leg_accepted", "multiple_legs_excluded", "wrong_token_excluded",
                       "seventy_vs_seventy_two_distinguished", "floor_and_nearest_distinguished"],
            "market_strategy_results": False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(not args.output.exists(), "Output must be a new directory; prior evidence is preserved")
    completion_path = args.source / "completion.json"
    prior = json.loads(completion_path.read_bytes())
    source = {}
    for name, expected in INPUT_HASHES.items():
        path = args.source / name
        require(digest(path) == expected == prior["files_sha256"][name], "Bound source hash differs: " + name)
        source[name] = json.loads(path.read_bytes())
    rows = source["verified_development_fill_fees.json"]
    targets = source["selected_targets.json"]
    chain = source["public_chain_evidence.json"]
    require(len(rows) == len(targets) == 44 and len({row["raw_archive_id"] for row in rows}) == 44
            and {row["raw_archive_id"] for row in rows} == set(targets)
            and {row["event_date_et"] for row in rows} == DATES, "Exact bounded input roster differs")
    require(prior["historical_collateral_decimals_verified_at_bounds"] is True
            and len(chain["decimals"]) == 2 and all(int(value, 16) == 6 for value in chain["decimals"].values()),
            "Source historical collateral scaling is not verified")
    checks = artificial_checks()
    inspected = [inspect_row(row, targets[row["raw_archive_id"]], chain)
                 for row in sorted(rows, key=lambda item: (item["canonical_block"], item["log_index"]))]
    daily = []
    for day in sorted(DATES):
        items = [row for row in inspected if row["event_date_et"] == day]
        strict = [row for row in items if row["strict_subset"]]
        counts = {rate: {"exact_floor_5dp_matches": sum(row["candidate_comparisons"][rate]["exact_floor_5dp_match"] for row in strict),
                         "exact_nearest_half_up_5dp_matches": sum(row["candidate_comparisons"][rate]["exact_nearest_half_up_5dp_match"] for row in strict),
                         "absolute_residual_lt_0_00001": sum(row["candidate_comparisons"][rate]["absolute_residual_less_than_one_5dp_unit"] for row in strict)}
                  for rate in RATES}
        daily.append({"event_date_et": day, "input_fills": len(items),
                      "single_maker_leg_fills": sum(row["maker_leg_count"] == 1 for row in items),
                      "strict_subset_fills": len(strict), "classification_counts": dict(Counter(row["classification"] for row in items)),
                      "strict_subset_ids": [row["raw_archive_id"] for row in strict],
                      "strict_subset_nonzero_maker_fees": sum(any(int(fee) != 0 for fee in row["maker_fee_units"]) for row in strict),
                      "strict_subset_nonzero_builders": sum(row["builder_nonzero"] for row in strict),
                      "strict_subset_nonzero_metadata": sum(row["metadata_nonzero"] for row in strict),
                      "candidate_counts_on_strict_subset": counts})
    args.output.mkdir(parents=True)
    save(args.output / "fill_classifications_and_comparisons.json", inspected)
    save(args.output / "per_date_counts.json", daily)
    save(args.output / "artificial_checks.json", checks)
    artifacts = {path.name: digest(path) for path in sorted(args.output.iterdir())}
    result = {"state": "offline_bounded_fee_candidate_check_completed", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__)),
              "source_completion": str(completion_path.resolve()), "source_completion_sha256": digest(completion_path),
              "source_files_sha256": INPUT_HASHES, "files_sha256": artifacts,
              "input_fills": 44, "strict_subset_fills": sum(row["strict_subset"] for row in inspected),
              "candidate_rates_fixed_before_comparison": list(RATES), "development_only": True,
              "network_calls": 0, "outcome_labels_read": False, "strategy_returns_computed": False,
              "fee_schedule_verified": False, "historical_switch_time_identified": False,
              "rounding_rule_verified_for_unseen_fills": False, "formal_fee_parameter_selected": False,
              "artificial_checks_passed": checks["passed"],
              "limits": ["Exact integer fee amounts are inherited from the bound canonical receipt audit; this offline check makes no fresh chain request.",
                         "Only one-maker-leg, same-token, opposite-side, exactly reversed-amount taker fills are compared; complementary-token and multi-leg fills are excluded.",
                         "The two coefficients and exponent-one formula are candidate arithmetic checks, not a fitted complete fee tariff.",
                         "Floor to five decimal places is a tested asymmetric hypothesis: negative residuals up to one rounding unit are allowed; nearest rounding is reported separately.",
                         "Matching floor arithmetic on these samples does not establish historical rounding at other prices, sizes, zero-fee boundaries, or multi-leg aggregation.",
                         "Different event dates also contain different contracts; sample differences do not locate a change date or separate date effects from market-specific terms.",
                         "No counterfactual execution, rebate, builder charge, net profit, or formal strategy comparison is inferred."]}
    save(args.output / "completion.json", result)
    for name, expected in artifacts.items():
        require(digest(args.output / name) == expected, "Post-write artifact digest differs: " + name)
    require(digest(Path(__file__)) == result["runner_sha256"], "Runner changed during audit")
    print(json.dumps({"state": result["state"], "strict_subset_fills": result["strict_subset_fills"],
                      "per_date_counts": daily, "artifact_hashes_verified": True}, sort_keys=True))


if __name__ == "__main__":
    main()
