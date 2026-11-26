import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
DECODER_PATH = HERE / "48_check_polymarket_fee_regime_samples.py"
DECODER = runpy.run_path(str(DECODER_PATH))
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
OUTPUT = ROOT / "polymarket_nov21_24_fee_arithmetic_20261126"
FEE_LOGS = ROOT / "polymarket_nov21_23_precutoff_taker_fees_20261126"
CASH = ROOT / "polymarket_nov21_23_precutoff_fee_transfers_20261126"
NOV24 = ROOT / "polymarket_post_fee_taker_sample_20261126"
QUOTE = ROOT / "polymarket_nov24_prior_quote_fill_check_20261126"
RULES = ROOT / "polymarket_post_fee_threshold_identity_20261126"
BASES = ("aggregate_vwap", "sum_exact_legs_then_round", "round_each_leg_then_sum")


@dataclass(frozen=True)
class FillAtoms:
    shares_atoms: int
    collateral_atoms: int


@dataclass(frozen=True, kw_only=True)
class FeeConvention:
    rate: Decimal | Fraction
    exponent: int
    rounding: str
    rounding_decimal_places: int
    aggregation: str
    share_decimals: int
    collateral_decimals: int


def fraction_record(value):
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def exact_round(amount, scale, rounding):
    scaled = amount * 10**scale
    whole, remainder = divmod(scaled.numerator, scaled.denominator)
    if rounding == "nearest_half_up":
        whole += int(2 * remainder >= scaled.denominator)
    elif rounding == "ceiling":
        whole += int(remainder > 0)
    return Fraction(whole, 10**scale)


def estimate_fee(fills, convention):
    require(isinstance(convention.rate, (Decimal, Fraction))
            and (not isinstance(convention.rate, Decimal) or convention.rate.is_finite())
            and 0 <= convention.rate < 1, "Use an explicit finite decimal or rational rate in [0,1)")
    scales = (convention.rounding_decimal_places, convention.share_decimals, convention.collateral_decimals)
    require(all(type(scale) is int and 0 <= scale <= 18 for scale in scales)
            and convention.rounding_decimal_places <= convention.collateral_decimals
            and type(convention.exponent) is int and 0 <= convention.exponent <= 12
            and convention.rounding in {"floor", "nearest_half_up", "ceiling"}
            and convention.aggregation in BASES, "Use explicitly supported aggregation, rounding and unit conventions")
    fills = tuple(fills)
    require(bool(fills) and all(isinstance(fill, FillAtoms)
                               and type(fill.shares_atoms) is int and type(fill.collateral_atoms) is int
                               and fill.shares_atoms > 0 and fill.collateral_atoms > 0 for fill in fills),
            "Use at least one identified fill with exact positive integer shares and collateral atoms")
    aggregate = FillAtoms(sum(fill.shares_atoms for fill in fills), sum(fill.collateral_atoms for fill in fills))
    used = (aggregate,) if convention.aggregation == BASES[0] else fills
    rate = Fraction(convention.rate)

    def unrounded(fill):
        shares = Fraction(fill.shares_atoms, 10**convention.share_decimals)
        price = Fraction(fill.collateral_atoms, 10**convention.collateral_decimals) / shares
        require(0 < price < 1, "Each arithmetic input must have price strictly between zero and one")
        return rate * shares * (price * (1 - price)) ** convention.exponent

    amounts = tuple(unrounded(fill) for fill in used)
    total_unrounded = sum(amounts, Fraction(0))
    round_one = lambda amount: exact_round(amount, convention.rounding_decimal_places, convention.rounding)
    rounded = (sum(map(round_one, amounts), Fraction(0))
               if convention.aggregation == BASES[2] else round_one(total_unrounded))
    atoms = rounded * 10**convention.collateral_decimals
    require(atoms.denominator == 1, "Rounded fee cannot be represented in the chosen collateral units")
    return {"unrounded_fee": fraction_record(total_unrounded), "rounded_fee_collateral_atoms": atoms.numerator}


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode()


def read_bound(folder, name, bindings):
    receipt_path, path = folder / "completion.json", folder / name
    raw, proof = path.read_bytes(), receipt_path.read_bytes()
    receipt = json.loads(proof)
    require(digest(raw) == receipt["files_sha256"][name], f"Receipt hash mismatch: {name}")
    bindings.update({str(path): digest(raw), str(receipt_path): digest(proof)})
    return receipt, json.loads(raw)


def units(row):
    return FillAtoms(int(row["shares_units"]), int(row["gross_collateral_units"]))


def row_identity(row):
    return tuple(row[key] for key in ("event_date_et", "condition_id", "asset_id", "transaction_hash"))


def receipt_fills(row, receipt):
    tx = row["transaction_hash"]
    require(receipt["transactionHash"].lower() == tx and receipt["status"] == "0x1"
            and int(receipt["blockNumber"], 16) == row["block_number"] and receipt["blockHash"].lower() == row["block_hash"],
            "Retained on-chain receipt differs from the verified trade")
    logs = [log for log in receipt["logs"] if log["address"].lower() == DECODER["EXCHANGE"]]
    topics = lambda log: log["topics"][0].lower()
    require(all(log["transactionHash"].lower() == tx and log["blockHash"].lower() == row["block_hash"]
                and int(log["blockNumber"], 16) == row["block_number"] and not log.get("removed", False) for log in logs),
            "Retained exchange log differs from the validated receipt")
    fills = [DECODER["decode_fill"](log) for log in logs if topics(log) == DECODER["FILLED"]]
    taker, = [fill for fill in fills if fill["log_index"] == row["taker_fill_log_index"]]
    coordinate = int(row["asset_id"]), int(row["gross_collateral_units"]), int(row["shares_units"])
    require((taker["token"], taker["maker_amount"], taker["taker_amount"]) == coordinate
            and taker["fee"] == int(row["fee_collateral_units"]) and taker["side"] == 0
            and taker["taker"] == DECODER["EXCHANGE"] and not taker["builder"] and not taker["metadata"],
            "The retained aggregate BUY log is incompatible with the arithmetic input")
    matches, = [log for log in logs if topics(log) == DECODER["MATCHED"]]
    require(matches["topics"][1].lower() == taker["order_hash"]
            and DECODER["address"](matches["topics"][2]) == taker["maker"]
            and DECODER["words"](matches["data"], 4) == [0, *coordinate]
            and int(matches["logIndex"], 16) > taker["log_index"], "OrdersMatched does not bind the aggregate BUY")
    makers = [fill for fill in fills if fill["log_index"] < taker["log_index"] and fill["taker"] == taker["maker"]]
    require(len(makers) == len(fills) - 1 and len({fill["log_index"] for fill in fills}) == len(fills)
            and all(not fill["fee"] and not fill["builder"] and not fill["metadata"] for fill in makers),
            "Maker groups or attribution cannot be separated in the retained receipt")
    return taker, makers


def map_legs(row, receipt, roster):
    taker, makers = receipt_fills(row, receipt)
    native = int(row["asset_id"])
    pair = int(roster["no_asset_id"] if row["asset_id"] == roster["yes_asset_id"] else roster["yes_asset_id"])
    direct, complements = [], []
    for maker in makers:
        if (maker["token"], maker["side"]) == (native, 1):
            direct.append((maker["log_index"], FillAtoms(maker["maker_amount"], maker["taker_amount"])))
        elif (maker["token"], maker["side"]) == (pair, 0):
            complements.append((maker["log_index"], maker["taker_amount"]))
        else:
            return None, "unidentified_native_maker_leg_type", []
    aggregate = units(row)
    used = FillAtoms(sum(fill.shares_atoms for _, fill in direct), sum(fill.collateral_atoms for _, fill in direct))
    report = [{"maker_log_index": index, "evidence": "direct_same_token_sell_log",
               "shares_atoms": fill.shares_atoms, "collateral_atoms": fill.collateral_atoms}
              for index, fill in direct]
    if not complements:
        require(used == aggregate, "Direct maker legs do not sum to the aggregate taker amounts")
        return tuple(fill for _, fill in direct), "identified_from_exact_same_token_maker_logs", report
    if len(complements) != 1 or not direct:
        return None, "not_identified_multiple_complementary_maker_cash_allocations", report
    index, companion_shares = complements[0]
    residual = FillAtoms(aggregate.shares_atoms - used.shares_atoms, aggregate.collateral_atoms - used.collateral_atoms)
    require(residual.shares_atoms == companion_shares and 0 < residual.collateral_atoms < residual.shares_atoms,
            "Residual target-side shares or collateral cannot be paired with the sole complementary maker")
    report.append({"maker_log_index": index, "evidence": "conditional_residual_under_single_complement_aggregate_partition",
                   "shares_atoms": residual.shares_atoms, "collateral_atoms": residual.collateral_atoms})
    require(sum(item["shares_atoms"] for item in report) == taker["taker_amount"],
            "Found a complementary residual outside the aggregate shares")
    return (*[fill for _, fill in direct], residual), "conditional_residual_with_one_complementary_leg", report


def compare_candidates(row, legs):
    total = units(row)
    expected = int(row["fee_collateral_units"])
    combinations = [(base, rounding, 5) for base in BASES for rounding in ("floor", "nearest_half_up")]
    combinations.append((BASES[0], "ceiling", 6))
    results = []
    for base, rounding, precision in combinations:
        inputs = (total,) if base == BASES[0] else legs
        key = {"aggregation": base, "rounding": rounding, "rounding_decimal_places": precision}
        if inputs is None:
            results.append({**key, "status": "not_identified", "exact_observed_fee_match": None})
            continue
        convention = FeeConvention(rate=Decimal("0.01"), exponent=1, rounding=rounding, rounding_decimal_places=precision,
                                   aggregation=base, share_decimals=6, collateral_decimals=6)
        computed = estimate_fee(inputs, convention)
        results.append({**key, **computed, "status": "compared", "exact_observed_fee_match":
                        computed["rounded_fee_collateral_atoms"] == expected})
    return results


def analyze():
    bindings = {str(DECODER_PATH): digest(DECODER_PATH.read_bytes())}
    historical, earlier_rows = read_bound(FEE_LOGS, "observed_taker_fees.json", bindings)
    _, earlier_proof = read_bound(FEE_LOGS, "polygon_fee_proof.json", bindings)
    cash, paid = read_bound(CASH, "verified_aggregate_fee_transfers.json", bindings)
    prior, latest_rows = read_bound(NOV24, "observed_taker_fees.json", bindings)
    _, latest_proof = read_bound(NOV24, "polygon_fee_proof.json", bindings)
    _, quote = read_bound(QUOTE, "prior_quote_and_observed_fill.json", bindings)
    _, events = read_bound(RULES, "event_rosters.json", bindings)
    require(historical["canonical_taker_fee_logs"] == historical["full_archive_print_matches"] == cash["records"] == 3
            and not historical["settlement_outcomes_used"] and not cash["outcomes_read"] and not prior["outcome_labels_read"]
            and historical["official_category_fee_coefficient"] == "0.01"
            and all(bindings.get(path) == expected for path, expected in cash["source_files_sha256"].items()),
            "Expected the already verified fee and transfer data for exactly three early development days")
    transfer_by_identity = {row_identity(row): row for row in paid}
    market = {(event["event_date_et"], contract["condition_id"]): contract for event in events for contract in event["contracts"]}
    latest, = [row for row in latest_rows if row["transaction_hash"] == quote["transaction_hash"]
               and row["strict_single_maker_group"] and row["fee_charged_and_collateral_transfers_verified"]]
    require(latest["event_date_et"] == "2026-11-24" and latest["condition_id"] == quote["condition_id"]
            and latest["asset_id"] == quote["asset_id"] and quote["observed_taker_fee_pusd"] == "0.00481"
            and Decimal(latest["fee_collateral_decimal"]) == Decimal(quote["observed_taker_fee_pusd"]),
            "Expected the one separate strict Nov24 quote-adjacent fee example")
    observations = []
    for row in (*earlier_rows, latest):
        date, condition, asset, tx = row_identity(row)
        is_prior = date == "2026-11-24"
        receipt = (latest_proof if is_prior else earlier_proof)["receipt_exchange_and_collateral_logs"][tx]
        roster = market[date, condition]
        require(asset in (roster["yes_asset_id"], roster["no_asset_id"]) and row["collateral_decimals"] == 6,
                "Fee row native token or collateral scale differs from its source")
        if not is_prior:
            observed = transfer_by_identity[row_identity(row)]
            require(observed["observed_aggregate_fee_and_taker_cash_debit_verified"]
                    and all(observed[key] == row[key] for key in (
                        "shares_units", "gross_collateral_units", "fee_collateral_units", "taker_fill_log_index")),
                    "The independently checked recipient transfer is not this aggregate taker row")
        legs, status, identified = map_legs(row, receipt, roster)
        observations.append({"event_date_et": date, "condition_id": condition, "asset_id": asset,
                             "transaction_hash": tx, "observed_fee_collateral_atoms": int(row["fee_collateral_units"]),
                             "observed_aggregate_shares_atoms": units(row).shares_atoms,
                             "observed_aggregate_gross_collateral_atoms": units(row).collateral_atoms,
                             "maker_cash_allocation_status": status, "detail": identified,
                             "individual_maker_cash_identified_without_residual_premise": bool(
                                 status == "identified_from_exact_same_token_maker_logs"),
                             "actual_native_order_book_price_level_grouping_identified": False,
                             "effective_maker_prices": [fraction_record(Fraction(fill.collateral_atoms, fill.shares_atoms))
                                                        for fill in legs] if legs is not None else None,
                             "comparisons": compare_candidates(row, legs)})
    require(tuple(row["event_date_et"] for row in observations) == ("2026-11-21", "2026-11-22", "2026-11-23", "2026-11-24"),
            "Fee arithmetic only covers four prespecified development observations")
    return observations, bindings


def fixture_checks():
    def calculate(fills, aggregation, rounding="floor", prec=5, **settings):
        return estimate_fee(fills, FeeConvention(**({"rate": Decimal("0.01"), "exponent": 1, "rounding": rounding,
                                                    "rounding_decimal_places": prec, "aggregation": aggregation,
                                                    "share_decimals": 6, "collateral_decimals": 6} | settings)))

    uneven = (FillAtoms(1_000_000, 100_000), FillAtoms(1_000_000, 900_000))
    equal = (FillAtoms(1_000_000, 100_000), FillAtoms(1_000_000, 100_000))
    round_cross = (FillAtoms(1_000_000, 399_999), FillAtoms(1_000_000, 399_999))
    checks = {
        "heterogeneous_price_aggregate_differs_from_pre_rounding_leg_sum": (
            calculate(uneven, BASES[0])["rounded_fee_collateral_atoms"] == 5000
            and calculate(uneven, BASES[1])["rounded_fee_collateral_atoms"] == 1800
        ),
        "same_price_with_no_rounding_boundary_cannot_distinguish_three_aggregations": len({
            calculate(equal, basis)["rounded_fee_collateral_atoms"] for basis in BASES
        }) == 1,
        "identical_price_and_leg_rounding_can_still_differ": (
            calculate(round_cross, BASES[1])["rounded_fee_collateral_atoms"]
            != calculate(round_cross, BASES[2])["rounded_fee_collateral_atoms"]
        ),
        "half_up_tie_is_exact": exact_round(Fraction(1, 200_000), 5, "nearest_half_up") == Fraction(1, 100_000),
        "floor_tie_preserves_zero": exact_round(Fraction(1, 200_000), 5, "floor") == 0,
        "zero_rate_does_not_infer_minimum_fee": calculate(uneven, BASES[0], rate=Decimal(0))["rounded_fee_collateral_atoms"] == 0,
        "six_decimal_ceil_hypothesis_differs_at_boundary": exact_round(Fraction(481239, 10**8), 6, "ceiling") == Fraction(4813, 10**6),
        "separate_share_and_collateral_scales_are_exact": calculate(
            (FillAtoms(2000, 1_000_000),), BASES[0], share_decimals=3
        )["rounded_fee_collateral_atoms"] == 5000,
    }
    mutations = {"float_rate_rejected": {"rate": 0.01}, "unknown_rounding_rejected": {"rounding": "default"},
                 "sub_atomic_rounding_rejected": {"prec": 7}, "nonfinite_rate_rejected": {"rate": Decimal("NaN")}}
    for name, mutation in mutations.items():
        try:
            calculate(uneven, BASES[0], **mutation)
        except ValueError:
            checks[name] = True
        else:
            checks[name] = False
    require(all(checks.values()), f"Failed artificial fee arithmetic checks: {[k for k, v in checks.items() if not v]}")
    return checks


def export(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    fixtures = fixture_checks()
    observations, bindings = analyze()
    hypothesis = lambda result: f"{result['aggregation']}:{result['rounding']}:{result['rounding_decimal_places']}dp"
    compared, matches = Counter(), Counter()
    for item in observations:
        for candidate in item["comparisons"]:
            key = hypothesis(candidate)
            if candidate["status"] == "compared":
                compared[key] += 1
                matches[key] += candidate["exact_observed_fee_match"]
    content = {"observed_candidate_fee_arithmetic.json": canonical(observations), "artificial_checks.json": canonical(fixtures)}
    report = {"state": "four_development_fee_examples_compared_without_convention_selection",
              "recorded_at_utc": datetime.now(UTC).isoformat(), "development_only": True, "observations": len(observations),
              "candidate_rate": "0.01", "candidate_exponent": 1, "chosen_fee_convention": None,
              "reported_arithmetic_comparison_counts": {key: {"matched": matches[key], "compared": value}
                                                        for key, value in sorted(compared.items())},
              "observed_maker_cash_allocation_status": dict(Counter(item["maker_cash_allocation_status"] for item in observations)),
              "artificial_checks_passed": sum(fixtures.values()), "network_calls": 0, "settlement_outcomes_read": False,
              "model_runs": 0, "orders_placed": 0, "strategy_returns_calculated": False,
              "source_files_sha256": bindings, "files_sha256": {name: digest(body) for name, body in content.items()},
              "runner_sha256": digest(Path(__file__).read_bytes()),
              "limitations": ["No historical or universal tariff, rounding mode, minimum or maker-level charging algorithm is selected.",
                              "The leg-rounding candidates operate on identified or explicitly conditional receipt-level legs. Effective leg prices do not identify native submitted quote-level grouping.",
                              "Multiple complementary makers prevent allocating target-side gross collateral uniquely from retained receipts. A sole complement residual is conditional on the aggregate split.",
                              "The six-decimal ceiling is only an explicit candidate checked against the observed fees and cannot be inherited from an artificial fixture.",
                              "Equality with a candidate in a small sample shows arithmetic agreement only, not a strategy fill, cost or result."]}
    output.mkdir(parents=True, exist_ok=False)
    for name, body in content.items():
        (output / name).write_bytes(body)
    (output / "completion.json").write_bytes(canonical(report))
    print(f"{len(observations)} observed fee records, {len(fixtures)} artificial checks, no selected fee convention")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    export(parser.parse_args().output)
