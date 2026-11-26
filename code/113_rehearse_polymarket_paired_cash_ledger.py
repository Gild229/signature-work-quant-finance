from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
SOURCES = {key: HERE / name for key, name in (
    ("book", "52_rehearse_polymarket_paired_execution.py"),
    ("action", "99_gate_polymarket_method_action_commitments.py"),
    ("fee", "104_check_polymarket_fee_arithmetic.py"),
    ("payout", "102_rehearse_polymarket_ctf_payout_intake.py"),
)}
BOOK, ACTION, FEE, PAYOUT = (runpy.run_path(str(path)) for path in SOURCES.values())
REPLAY = BOOK["REPLAY"]
ROOT = ACTION["ROOT"]
OUTPUT = ROOT / "polymarket_paired_cash_ledger_rehearsal_20261126"
ARMS = ("agent", "kalman")
UNIT = 10**6
PUSD = "0xc011a7e12a19f7b1f670d46f03b03f3342e82dfb"


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(body):
    return sha256(body).hexdigest()


def quantity_atoms(value):
    exact = Fraction(value) * UNIT
    require(exact.denominator == 1, "Quantity cannot be represented in exact share atoms")
    return exact.numerator


def order_fee(fills, convention):
    return FEE["estimate_fee"](fills, convention)["rounded_fee_collateral_atoms"] if fills else 0


def quote_walk(book, requested, limit, budget, lot, allow_partial, convention):
    require(type(requested) is int and type(lot) is int and type(budget) is int and type(allow_partial) is bool
            and requested > 0 and lot > 0 and budget >= 0 and requested % lot == 0 and 0 < limit < 1,
            "An order must provide explicit positive size and compatible units and a limit")
    require(convention.share_decimals == 6 and convention.collateral_decimals == 6,
            "This cash accounting uses six-decimal share and collateral quantities")
    require(convention.aggregation != "aggregate_vwap" or convention.exponent in {0, 1},
            "Monotone aggregate affordability is verified only for exponent zero or one")
    levels = [(Fraction(price), Fraction(size)) for price, size in book.asks]
    require(levels == sorted(levels) and len({p for p, _ in levels}) == len(levels)
            and all(0 < price < 1 and size > 0 for price, size in levels),
            "Require a valid ascending unambiguous ask ladder")
    remaining = requested
    fills = []
    basis = 0
    for price, displayed in levels:
        if not remaining or price > limit:
            break
        maximum = min(remaining // lot, (displayed * UNIT) // lot)
        if maximum == 0:
            continue
        per_lot = price * lot
        require(per_lot.denominator == 1, "Lot principal is not exactly representable in collateral atoms")
        per_lot = per_lot.numerator

        def candidate(count):
            return FEE["FillAtoms"](count * lot, count * per_lot)

        lo, hi = 0, maximum
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if basis + mid * per_lot + order_fee((*fills, candidate(mid)), convention) <= budget:
                lo = mid
            else:
                hi = mid - 1
        if lo:
            fills.append(candidate(lo))
            basis += lo * per_lot
            remaining -= lo * lot
        if lo < maximum:
            break
    if remaining and not allow_partial:
        return {"status": "unfilled_fill_or_kill", "filled_atoms": 0, "pUSD_principal_atoms": 0,
                "pUSD_fee_atoms": 0, "pUSD_debit_atoms": 0, "fills": []}
    fee = order_fee(fills, convention)
    total = basis + fee
    require(total <= budget, "Cash or order limit exceeded after fee rounding")
    status = "filled" if not remaining else ("partial" if fills else "unfilled")
    return {"status": status, "filled_atoms": requested - remaining, "pUSD_principal_atoms": basis,
            "pUSD_fee_atoms": fee, "pUSD_debit_atoms": total,
            "fills": [{"share_atoms": fill.shares_atoms, "pUSD_principal_atoms": fill.collateral_atoms} for fill in fills]}


def entitlement_at(source, positions, arrival, horizon):
    proof = source["proof"]
    usable = max(proof["log_available_at_utc"], proof["canonicality_available_at_utc"])
    if usable > horizon:
        return None
    require(arrival < proof["block_timestamp_utc"], "Entry would use already-resolved shares")
    return PAYOUT["verify_payout_intake"](source["raw"], proof, source["preparation"], source["position"],
                                         source["position_sha256"], positions, horizon + timedelta(microseconds=1))


def recognized_credit(credit, entitlement, event_key, arm, horizon, seen):
    if credit is None:
        return None
    redeemed, available = (PAYOUT["strict_utc"](credit[name]) for name in ("redeemed_at_utc", "available_at_utc"))
    usable = PAYOUT["strict_utc"](datetime.fromisoformat(entitlement["resolution_usable_at_utc"]))
    require(usable <= redeemed <= available, "Credit cannot precede observed resolution and redemption")
    if available > horizon:
        return None
    identity = PAYOUT["verify_sha256"](credit["credit_evidence_sha256"])
    source = entitlement["total_entitlement_collateral_base_units"]
    require(credit["event_group"] == event_key and credit["arm"] == arm
            and credit["condition_id"] == entitlement["condition_id"]
            and credit["entitlement_projection_sha256"] == PAYOUT["json_sha"](entitlement)
            and credit["debited_underlying_address"] == entitlement["entitlement_collateral_address"]
            and credit["credited_cash_address"] == PUSD and credit["converted_underlying_atoms"] == source
            and identity not in seen, "Cash credit does not match the unique identified entitlement")
    rate_num, rate_den = credit["conversion_ratio"]
    require(type(rate_num) is int and type(rate_den) is int and rate_num > 0 and rate_den > 0,
            "Require an explicit conversion ratio in base units")
    gross = Fraction(source * rate_num, rate_den)
    fee, cash = (credit[name] for name in ("conversion_fee_pUSD_atoms", "credited_pUSD_atoms"))
    require(gross.denominator == 1 and type(fee) is int and type(cash) is int and fee >= 0 and cash >= 0
            and cash + fee == gross, "Cash credit cannot reconcile to the stated conversion")
    seen.add(identity)
    return cash


def account(event, arm, actions, books, terms, settlement, credits):
    roster = dict(event.roster)
    indexed = {row["condition_id"]: ACTION["verify_action"](row, roster) for row in actions}
    require(len(indexed) == len(actions) and indexed.keys() == roster.keys(), "Every common condition needs one response")
    ordered = {condition: indexed[condition] for condition in roster}
    required = {asset for assets in roster.values() for asset in assets}
    unavailable = any(row["status"] not in ACTION["INTENTS"] or
                      (row["status"] == "buy_intent" and not row["explicit_size_and_limit_present"]) for row in ordered.values())
    capital, cap, lot, minimum = (terms[key] for key in ("capital", "cap", "lot", "min_shares"))
    funds = {"pUSD_starting_atoms": capital, "ending_pUSD_equity_atoms": None, "actions": ordered}
    if set(books) != required or unavailable:
        return {**funds, "status": "unavailable_common_book" if set(books) != required else "incomplete_action"}
    cash, positions, executions = capital, {}, {}
    for condition, row in ordered.items():
        if row["status"] != "buy_intent":
            continue
        requested, limit = quantity_atoms(row["requested_shares"]), Fraction(row["limit_price"])
        require(requested >= minimum and limit % terms["tick"] == 0, "Order violates explicit lot or tick restrictions")
        asset = row["asset_id"]
        report = quote_walk(books[asset], requested, limit, min(cash, cap), lot, terms["allow_partial"], terms["fee"])
        cash -= report["pUSD_debit_atoms"]
        executions[condition] = {**report, "asset_id": asset, "book_evidence_id": books[asset].evidence_id}
        if report["filled_atoms"]:
            positions[condition] = {asset: report["filled_atoms"]}
    require(cash == capital - sum(row["pUSD_debit_atoms"] for row in executions.values()) and cash >= 0,
            "Cash does not reconcile to principal and fee debits")
    require(set(credits) <= set(positions), "A conversion claim has no held position")
    outputs, pending, credited, seen = {}, [], 0, set()
    horizon = event.clock.account_as_of
    for condition, holdings in positions.items():
        source = settlement.get(condition)
        entitlement = None if source is None else entitlement_at(source, holdings, event.clock.arrival, horizon)
        outputs[condition] = entitlement
        if entitlement is None:
            pending.append(condition)
            continue
        require(entitlement["condition_id"] == condition, "Wrong resolution condition for the position")
        credit = credits.get(condition)
        if entitlement["total_entitlement_collateral_base_units"] == 0:
            require(credit is None, "A zero-entitlement position has an unexpected cash claim")
            continue
        amount = recognized_credit(credit, entitlement, event.key, arm, horizon, seen)
        if amount is None:
            pending.append(condition)
        else:
            credited += amount
    available = not pending
    status = "awaiting_settlement_or_cash_credit" if not available else ("traded" if positions else "valid_flat")
    return {**funds, "status": status, "ending_pUSD_equity_atoms": cash + credited if available else None,
            "pUSD_after_entries_atoms": cash, "pUSD_conversion_credits_atoms": credited, "executions": executions,
            "position_atoms_by_condition": positions, "protocol_payout_entitlement_by_condition": outputs,
            "conditions_pending_at_horizon": pending}


def paired(event, methods, books, terms, settlement, credits):
    require(set(methods) == set(credits) == set(ARMS), "Require both independently funded paired arms")
    amounts = tuple(terms[key] for key in ("capital", "cap", "lot", "min_shares"))
    require(all(type(amount) is int and amount > 0 for amount in amounts) and type(terms["allow_partial"]) is bool
            and isinstance(terms["tick"], Fraction) and 0 < terms["tick"] < 1
            and set(settlement) <= set(dict(event.roster)), "Invalid common account or settlement parameters")
    convention = terms["fee"]
    require(convention.share_decimals == convention.collateral_decimals == 6, "Require explicit compatible base units")
    FEE["estimate_fee"]((FEE["FillAtoms"](2 * UNIT, UNIT),), convention)
    accounts = {arm: account(event, arm, methods[arm], books, terms, settlement, credits[arm]) for arm in ARMS}
    equities = [accounts[arm]["ending_pUSD_equity_atoms"] for arm in ARMS]
    difference = None if None in equities else FEE["fraction_record"](Fraction(equities[0] - equities[1], terms["capital"]))
    return {"accounts": accounts, "agent_minus_kalman_exact_net_return": difference}


def artificial_source(t, slot, vector):
    oracle = "0x" + "11" * 20
    question = "0x" + format(slot, "064x")
    condition = PAYOUT["condition_id_for"](oracle, question)
    position = PAYOUT["fixture_row"](condition)
    hash0, hash1 = "0x" + "99" * 32, "0x" + "33" * 32
    words = (2, 64, 2, *vector)
    raw = {"address": PAYOUT["CTF"], "blockNumber": "0xb", "blockHash": hash1, "transactionIndex": "0x2",
           "transactionHash": "0x" + format(slot, "064x"), "logIndex": "0x3", "removed": False,
           "topics": [PAYOUT["RESOLUTION_TOPIC"], condition, "0x" + "0" * 24 + oracle[2:], question],
           "data": "0x" + b"".join(map(PAYOUT["word"], words)).hex()}
    prep = {"condition_id": condition, "oracle": oracle, "question_id": question, "block_hash": hash0,
            "outcome_slot_count": 2, "block_number": 10, "log_index": 1, "block_timestamp_utc": t,
            "preparation_evidence_sha256": digest(b"fixture preparation")}
    proof = {"chain_id": 137, "block_number": 11, "block_hash": hash1, "block_timestamp_utc": t + timedelta(seconds=5),
             "log_available_at_utc": t + timedelta(seconds=6), "canonicality_available_at_utc": t + timedelta(seconds=7),
             "verified_log_projection_sha256": PAYOUT["json_sha"](PAYOUT["normalize_log"](raw))}
    for key in ("canonical_header", "receipt_inclusion", "availability", "raw_log"):
        proof[key + "_evidence_sha256"] = digest(f"artificial {key}".encode())
    return {"raw": raw, "proof": proof, "preparation": prep, "position": position,
            "position_sha256": digest(b"fixture position binding")}


def fixture():
    t = datetime(2000, 1, 1, tzinfo=UTC)
    clock = BOOK["Clock"](t, t + timedelta(seconds=2), t + timedelta(seconds=3),
                          t + timedelta(seconds=8), t + timedelta(seconds=10))
    sources = [artificial_source(t, 1, (1, 0)), artificial_source(t, 2, (1, 1))]
    roster = tuple((s["position"]["condition_id"], (s["position"]["yes_asset_id"], s["position"]["no_asset_id"]))
                   for s in sources)
    (a, (ay, an)), (b, (by, bn)) = roster
    feeds = {}
    for condition, tokens in roster:
        for token in tokens:
            prices = (("asks", "0.20", "1"), ("asks", "0.80", "1")) if token == ay else (("asks", "0.40", "2"),)
            levels = REPLAY["fixture_levels"](("bids", "0.10", "3"), *prices)
            stream = REPLAY["Stream"]("artificial_feed", "same_fixture_session", condition, token)
            time = t + timedelta(seconds=1)
            msg = REPLAY["Message"](stream, 1, time, time, "snapshot", levels, digest(token.encode()))
            coverage = REPLAY["Coverage"](stream, t, clock.arrival, 1, 1, digest(b"artificial complete span"),
                                          REPLAY["payload_digest"]((msg,)))
            feeds[token] = stream, (msg,), coverage
    event = BOOK["Event"]("synthetic_two_conditions", clock, roster, feeds, {})
    rules = BOOK["PAPER"]["Rules"](Decimal("0.01"), Decimal("1"), Decimal("1"), Decimal("0"), timedelta(seconds=3))
    books, book_proof = BOOK["common_books"](event, rules)
    fee = FEE["FeeConvention"](rate=Decimal("0.01"), exponent=1, rounding="floor", rounding_decimal_places=5,
                               aggregation="aggregate_vwap", share_decimals=6, collateral_decimals=6)
    terms = {"capital": 2 * UNIT, "cap": 1_004_000, "lot": UNIT, "min_shares": UNIT, "tick": Fraction("0.01"),
             "allow_partial": True, "fee": fee}
    settlement = {a: sources[0], b: sources[1]}
    def action(condition, asset=None):
        return {"condition_id": condition, "status": "buy_intent" if asset else "intentional_flat", "asset_id": asset,
                "requested_shares": "2" if asset else None, "limit_price": "0.80" if asset else None, "reason_code": None}

    buys, flat = [action(a, ay), action(b)], [action(a), action(b)]
    claim = entitlement_at(sources[0], {ay: UNIT}, clock.arrival, clock.account_as_of)
    def credit(arm):
        return {"event_group": event.key, "arm": arm, "condition_id": a,
                "entitlement_projection_sha256": PAYOUT["json_sha"](claim),
                "credit_evidence_sha256": digest(f"artificial credit {arm}".encode()),
                "debited_underlying_address": claim["entitlement_collateral_address"], "credited_cash_address": PUSD,
                "converted_underlying_atoms": UNIT, "conversion_ratio": [1, 1], "conversion_fee_pUSD_atoms": 10_000,
                "credited_pUSD_atoms": 990_000, "redeemed_at_utc": t + timedelta(seconds=8),
                "available_at_utc": t + timedelta(seconds=9)}

    method = {"agent": buys, "kalman": buys}
    clean = paired(event, method, books, terms, settlement, {arm: {a: credit(arm)} for arm in ARMS})
    one_pending = paired(event, {"agent": buys, "kalman": flat}, books, terms, settlement,
                         {"agent": {a: {**credit("agent"), "available_at_utc": t + timedelta(seconds=11)}}, "kalman": {}})
    expected = clean["accounts"]["agent"]
    no_fill = paired(event, method, books, {**terms, "allow_partial": False}, settlement, {arm: {} for arm in ARMS})
    missing = paired(event, {"agent": [{**flat[0], "status": "not_run", "reason_code": "fixture_missing"}, flat[1]],
                             "kalman": flat}, books, terms, settlement, {arm: {} for arm in ARMS})
    off = paired(event, {"agent": flat, "kalman": flat}, {k: v for k, v in books.items() if k != bn},
                 terms, settlement, {arm: {} for arm in ARMS})
    flipped = paired(event, {"agent": flat, "kalman": buys}, books, terms, settlement,
                      {"agent": {}, "kalman": {a: credit("kalman")}})
    loss = paired(event, {"agent": [action(a, an), action(b)], "kalman": flat}, books, terms, settlement,
                  {arm: {} for arm in ARMS})["accounts"]["agent"]
    series = lambda cash, convention: quote_walk(books[ay], 2 * UNIT, Fraction("0.8"), cash, UNIT, True, convention)
    split = entitlement_at(sources[1], {by: 3, bn: 3}, clock.arrival, clock.account_as_of)
    tests = {"same_common_depth_no_cross_arm_depletion": clean["agent_minus_kalman_exact_net_return"] ==
             {"numerator": "0", "denominator": "1"} and all(row["position_atoms_by_condition"][a] == {ay: UNIT}
                                                              for row in clean["accounts"].values()),
             "explicit_fee_and_credit_reconcile": expected["ending_pUSD_equity_atoms"] == 2_788_400 and
             expected["executions"][a]["pUSD_fee_atoms"] == 1_600 and expected["pUSD_conversion_credits_atoms"] == 990_000,
             "aggregate_fee_changes_affordable_size": series(1_004_000, fee)["filled_atoms"] == UNIT and
             series(1_004_000, replace(fee, aggregation="sum_exact_legs_then_round"))["filled_atoms"] == 2 * UNIT,
             "exact_cap_and_one_atom_under": series(1_005_000, fee)["filled_atoms"] == 2 * UNIT and
             series(1_004_999, fee)["filled_atoms"] == UNIT,
             "fill_or_kill_rolls_back_all_cash": all(row["ending_pUSD_equity_atoms"] == 2 * UNIT and
                 row["executions"][a]["pUSD_fee_atoms"] == 0 for row in no_fill["accounts"].values()),
             "fractional_payout_rounds_each_position": split["entitlement_base_units_in_slot_order"] == [1, 1],
             "late_credit_leaves_pair_unavailable": one_pending["agent_minus_kalman_exact_net_return"] is None and
             one_pending["accounts"]["agent"]["pUSD_conversion_credits_atoms"] == 0 and
             one_pending["accounts"]["kalman"]["ending_pUSD_equity_atoms"] == 2 * UNIT,
             "missing_action_is_not_flat": missing["agent_minus_kalman_exact_net_return"] is None and
             missing["accounts"]["agent"]["status"] == "incomplete_action",
             "missing_common_book_is_not_zero": off["agent_minus_kalman_exact_net_return"] is None,
             "known_zero_entitlement_finalizes_without_credit": loss["status"] == "traded" and
             loss["ending_pUSD_equity_atoms"] == 1_195_200 and loss["pUSD_conversion_credits_atoms"] == 0,
             "pair_difference_has_declared_sign": flipped["agent_minus_kalman_exact_net_return"] ==
             FEE["fraction_record"](Fraction(-788400, 2 * UNIT))}
    for name, change in (("reject_wrong_cash_currency", {"credited_cash_address": claim["entitlement_collateral_address"]}),
                         ("reject_excess_cash_credit", {"credited_pUSD_atoms": 990001}),
                         ("reject_wrong_arm", {"arm": "kalman"}),
                         ("reject_redemption_before_evidence", {"redeemed_at_utc": t + timedelta(seconds=6)})):
        try:
            recognized_credit({**credit("agent"), **change}, claim, event.key, "agent", clock.account_as_of, set())
        except ValueError:
            tests[name] = True
    seen = set()
    recognized_credit(credit("agent"), claim, event.key, "agent", clock.account_as_of, seen)
    for name, call in (
        ("reject_replayed_cash_receipt", lambda: recognized_credit(credit("agent"), claim, event.key, "agent",
                                                                  clock.account_as_of, seen)),
        ("reject_nonrepresentable_principal_atoms", lambda: quote_walk(books[ay], 2, Fraction("0.8"),
                                                                        UNIT, 1, True, fee)),
        ("reject_invalid_even_flat_starting_capital", lambda: paired(event, {arm: flat for arm in ARMS}, books,
            {**terms, "capital": 0}, settlement, {arm: {} for arm in ARMS})),
    ):
        try:
            call()
        except ValueError:
            tests[name] = True
    require(len(tests) == 18 and all(tests.values()), "A paired cash control failed")
    return {"artificial_market": True, "common_book_evidence": book_proof, "checks": tests,
            "matched_account_examples": clean, "late_credit_example": one_pending,
            "flat_versus_traded_example": flipped, "fee_convention_is_fixture_only": True}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    simulated = fixture()
    OUTPUT.mkdir()
    detail = OUTPUT / "artificial_paired_cash_ledger.json"
    detail.write_text(json.dumps(simulated, sort_keys=True, indent=2) + "\n")
    completion = {"state": "paired_cash_ledger_artificial_replay_verified", "recorded_at_utc": datetime.now(UTC).isoformat(),
                  "artificial_checks_passed": len(simulated["checks"]), "actual_market_fills_simulated": 0,
                  "actual_payout_vectors_read": 0, "model_calls": 0, "orders_sent": 0,
                  "market_strategy_returns_computed": False, "formal_protocol_selected": False,
                  "runner_sha256": digest(Path(__file__).read_bytes()),
                  "source_code_sha256": {str(p): digest(p.read_bytes()) for p in SOURCES.values()},
                  "files_sha256": {detail.name: digest(detail.read_bytes())},
                  "limits": "Exact artificial replay and cash accounting. Fixture conventions, caps and clocks are not authenticated historical rules or a frozen study protocol."}
    (OUTPUT / "completion.json").write_text(json.dumps(completion, indent=2, sort_keys=True) + "\n")
    print(f"passed_artificial_checks={completion['artificial_checks_passed']}", flush=True)


if __name__ == "__main__":
    main()
