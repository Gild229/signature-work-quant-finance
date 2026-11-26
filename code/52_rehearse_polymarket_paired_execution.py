import argparse
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
LIBRARIES = {name: HERE / filename for name, filename in (
    ("paper", "45_rehearse_polymarket_paper_execution.py"),
    ("replay", "50_rehearse_polymarket_book_replay.py"),
    ("metrics", "18_polymarket_paired_endpoint_metrics.py"),
)}
PAPER = runpy.run_path(str(LIBRARIES["paper"]))
REPLAY = runpy.run_path(str(LIBRARIES["replay"]))
METRICS = runpy.run_path(str(LIBRARIES["metrics"]))
ZERO = Decimal("0")
PROTOCOL = "synthetic_paired_event_cash_accounts_v1"


@dataclass(frozen=True)
class Clock:
    cutoff: datetime
    output_ready: datetime
    arrival: datetime
    redeemable: datetime
    account_as_of: datetime


@dataclass(frozen=True)
class Decision:
    condition: str
    issued_at: datetime
    status: str
    asset: str | None = None
    shares: Decimal | None = None
    limit: Decimal | None = None


@dataclass(frozen=True)
class Event:
    key: str
    clock: Clock
    roster: tuple
    feeds: dict
    winners: dict


def common_books(event, rules):
    clock = event.clock
    times = (clock.cutoff, clock.output_ready, clock.arrival, clock.redeemable, clock.account_as_of)
    if (not all(REPLAY["is_utc"](time) for time in times)
            or not clock.cutoff <= clock.output_ready <= clock.arrival < clock.redeemable or clock.account_as_of < clock.arrival):
        raise ValueError("Invalid artificial execution clocks")
    if not event.roster or len(dict(event.roster)) != len(event.roster):
        raise ValueError("Unique ordered conditions are required")
    condition_by_asset = {}
    for condition, assets in event.roster:
        if len(assets) != 2 or len(set(assets)) != 2 or any(asset in condition_by_asset for asset in assets):
            raise ValueError("Every artificial binary market needs two unique tokens")
        condition_by_asset.update(dict.fromkeys(assets, condition))
    if set(event.feeds) != condition_by_asset.keys():
        raise ValueError("Explicitly represent coverage for each token")

    books, evidence = {}, {}
    for asset, (stream, messages, coverage) in event.feeds.items():
        if stream.asset != asset or stream.condition != condition_by_asset[asset]:
            raise ValueError("Book feed belongs to a different contract or token")
        status, state = REPLAY["replay"](stream, messages, clock.arrival, coverage)
        if state is not None:
            venue = min(state.bid_clocks[0], state.ask_clocks[0])
            capture = max(state.bid_clocks[1], state.ask_clocks[1])
            if clock.arrival - venue > rules.max_book_age:
                status = "stale_fixture_book"
            elif not all(PAPER["valid_levels"](side, rules.tick) for side in (state.bids, state.asks)):
                status = "invalid_fixture_tick_or_depth"
            else:
                books[asset] = PAPER["Book"](asset, venue, capture, state.bids, state.asks, state.evidence_id)
        evidence[asset] = {"status": status, "book_evidence_id": state.evidence_id if state else None}
    return books, evidence


def action_ledger(event, decisions, books, capital, order_cap, rules, allow_partial):
    ordered = dict(event.roster)
    indexed = {decision.condition: decision for decision in decisions}
    if indexed.keys() != ordered.keys() or len(indexed) != len(decisions):
        raise ValueError("Each arm needs one declared response per common condition")
    actions = []
    missing = {"failed", "abstained", "late_output"}
    for condition, assets in ordered.items():
        decision = indexed[condition]
        issued_at = decision.issued_at
        if not (REPLAY["is_utc"](issued_at) and event.clock.cutoff <= issued_at):
            raise ValueError("Unexpected issue time for the supplied decision")
        if decision.status == "buy":
            if (decision.asset not in assets or decision.shares is None or decision.limit is None
                    or not decision.shares.is_finite() or not decision.limit.is_finite()
                    or decision.shares < rules.min_order_shares or decision.shares % rules.share_step != ZERO
                    or not ZERO < decision.limit < 1 or decision.limit % rules.tick != ZERO):
                raise ValueError("Invalid action or token for the fixture")
        elif (decision.status not in {"intentional_flat", "abstained", "failed"}
              or any(value is not None for value in (decision.asset, decision.shares, decision.limit))):
            raise ValueError("Invalid explicit non-order response")
        status = "late_output" if issued_at > event.clock.output_ready else decision.status
        actions.append({"condition": condition, "status": status, "requested_action": decision.status,
                        "issued_at_utc": issued_at.isoformat(), "asset": decision.asset, "fills": []})

    if len(books) != 2 * len(ordered):
        return {"status": "unavailable_common_book", "ending_equity": None, "actions": actions}
    if any(action["status"] in missing for action in actions):
        return {"status": "incomplete_method_decisions", "ending_equity": None, "actions": actions}

    cash = capital
    for action in actions:
        if action["status"] != "buy":
            continue
        decision = indexed[action["condition"]]
        order = PAPER["Buy"](decision.asset, event.clock.output_ready, event.clock.arrival, decision.shares,
                             decision.limit, min(cash, order_cap), allow_partial)
        result = PAPER["paper_buy"](books[decision.asset], order, rules)
        if result["status"] not in {"filled", "partial", "unfilled"}:
            raise ValueError("Paper order did not consume the previously checked shared book")
        cash -= result["cash_debit"]
        action.update({"status": result["status"], "fills": result["fills"], "reason": result["reason"],
                       "cash_debit": result["cash_debit"]})

    fills = [fill for action in actions for fill in action["fills"]]
    positions = {}
    for fill in fills:
        asset = fill["asset"]
        positions[asset] = positions.get(asset, ZERO) + fill["shares"]
    debits = sum((fill["principal"] + fill["fee"] for fill in fills), ZERO)
    if cash != capital - debits or cash < 0:
        raise ValueError("The artificial ledger did not conserve cash")
    ledger = {"status": "valid_flat", "ending_equity": capital, "actions": actions, "cash_after_entry": cash,
              "cash_from_settlement": ZERO, "positions": positions}
    if not positions:
        return ledger
    if event.clock.account_as_of < event.clock.redeemable:
        return {**ledger, "status": "awaiting_redemption", "ending_equity": None, "cash_from_settlement": None}

    if event.winners.keys() != ordered.keys() or any(event.winners[condition] not in assets for condition, assets in ordered.items()):
        raise ValueError("Use one synthetic winning outcome per binary market")
    payout = {asset: int(event.winners[condition] == asset) for condition, assets in ordered.items() for asset in assets}
    settlement = PAPER["synthetic_settlement"](fills, payout, capital)
    if (settlement["cash_after_execution"] != cash or settlement["ending_equity_net"] < ZERO
            or settlement["cash_from_settlement"] != sum((amount * payout[asset] for asset, amount in positions.items()), ZERO)):
        raise ValueError("The artificial settlement did not reconcile")
    return {**ledger, "status": "traded", "ending_equity": settlement["ending_equity_net"],
            "cash_from_settlement": settlement["cash_from_settlement"]}


def compare_fixtures(scenarios, capital, cap, rules):
    if not (capital.is_finite() and cap.is_finite() and capital > 0 and cap > 0):
        raise ValueError("Use positive finite artificial account capital and order cap")
    output, coordinates = {}, {"agent": [], "quant": []}
    for event, method_rows in scenarios:
        if not event.key or event.key in output or set(method_rows) != coordinates.keys():
            raise ValueError("Use distinct shared events and exactly two artificial methods")
        books, evidence = common_books(event, rules)
        legs = {arm: action_ledger(event, method_rows[arm], books, capital, cap, rules, True) for arm in coordinates}
        output[event.key] = {"common_book_evidence": evidence, "accounts": legs}
        for arm, ledger in legs.items():
            status, ending = ledger["status"], ledger["ending_equity"]
            coordinates[arm].append({"event_group": event.key, "execution_protocol_id": PROTOCOL,
                                     "status": status if ending is not None else "failed", "starting_equity": float(capital),
                                     "ending_equity_net": None if ending is None else float(ending)})
    paired = METRICS["paired_event_net_equity"](list(output), coordinates["agent"], coordinates["quant"],
                                                execution_protocol_id=PROTOCOL)
    for row in paired["events"]:
        accounts = output[row["event_group"]]["accounts"]
        ending = accounts["agent"]["ending_equity"], accounts["quant"]["ending_equity"]
        output[row["event_group"]]["exact_paired_difference"] = (
            (ending[0] - ending[1]) / capital if None not in ending else None
        )
    return output, paired


def check_artificial():
    t = datetime(2000, 1, 1, tzinfo=UTC)
    cutoff, captured, ready, arrival, redeemable = (t + timedelta(seconds=i) for i in range(5))
    clock = Clock(cutoff, ready, arrival, redeemable, redeemable)
    rules = PAPER["Rules"](Decimal("0.01"), Decimal("1"), Decimal("1"), Decimal("0.07"), timedelta(seconds=3))
    capital, cap = Decimal("5"), Decimal("4")

    def feed(condition, asset, levels, updates=()):
        stream = REPLAY["Stream"]("fixture", "fixture_session", condition, asset)
        snapshot = REPLAY["Message"](stream, 1, captured, captured, "snapshot", REPLAY["fixture_levels"](*levels),
                                      sha256(asset.encode()).hexdigest())
        messages = (snapshot,)
        if updates:
            messages += (REPLAY["Message"](stream, 2, ready, ready, "size_updates", REPLAY["fixture_levels"](*updates),
                                           sha256((asset + "_update").encode()).hexdigest()),)
        coverage = REPLAY["Coverage"](stream, cutoff, arrival, 1, len(messages), "a" * 64, REPLAY["payload_digest"](messages))
        return stream, messages, coverage

    roster = (("A", ("A_yes", "A_no")), ("B", ("B_yes", "B_no")))
    feeds = {
        "A_yes": feed("A", "A_yes", (("bids", "0.40", "8"), ("asks", "0.46", "6"), ("asks", "0.52", "6")),
                      (("asks", "0.46", "0"), ("asks", "0.45", "3"))),
        "A_no": feed("A", "A_no", (("bids", "0.55", "3"), ("asks", "0.60", "8"))),
        "B_yes": feed("B", "B_yes", (("bids", "0.61", "2"), ("asks", "0.65", "8"))),
        "B_no": feed("B", "B_no", (("bids", "0.35", "8"), ("asks", "0.39", "2"))),
    }
    event = Event("fixture_traded", clock, roster, feeds, {"A": "A_yes", "B": "B_yes"})
    a_buy = Decision("A", ready, "buy", "A_yes", Decimal("3"), Decimal("0.60"))
    b_buy = Decision("B", ready, "buy", "B_no", Decimal("20"), Decimal("0.39"))
    flat = (Decision("A", ready, "intentional_flat"), Decision("B", ready, "intentional_flat"))
    actions = {"agent": (b_buy, a_buy), "quant": (replace(a_buy, shares=Decimal("4")), flat[1])}
    gap = {**feeds, "B_no": (*feeds["B_no"][:2], None)}
    report, paired = compare_fixtures([
        (event, actions),
        (replace(event, key="fixture_flat"), {"agent": flat, "quant": flat}),
        (replace(event, key="fixture_zero_fill"),
         {"agent": (replace(a_buy, limit=Decimal("0.44")), flat[1]), "quant": flat}),
        (replace(event, key="fixture_capture_gap", feeds=gap), {"agent": flat, "quant": flat}),
        (replace(event, key="fixture_pending", clock=replace(clock, account_as_of=arrival)), actions),
        (replace(event, key="fixture_method_abstains"),
         {"agent": (replace(flat[0], status="abstained"), flat[1]), "quant": flat}),
        (replace(event, key="fixture_late"), {"agent": (replace(a_buy, issued_at=arrival), flat[1]), "quant": flat}),
    ], capital, cap, rules)
    trading = report["fixture_traded"]["accounts"]
    assert [row["price"] for row in trading["quant"]["actions"][0]["fills"]] == [Decimal("0.45"), Decimal("0.52")]
    assert [(row["condition"], row["status"]) for row in trading["agent"]["actions"]] == [("A", "filled"), ("B", "partial")]
    assert [row["shares"] for row in trading["quant"]["actions"][0]["fills"]] == [Decimal("3"), Decimal("1")]
    assert trading["agent"]["ending_equity"] == Decimal("5.784719")
    assert trading["quant"]["ending_equity"] == Decimal("7.060553")
    assert report["fixture_traded"]["exact_paired_difference"] == Decimal("-0.2551668")
    assert report["fixture_flat"]["accounts"]["agent"]["actions"][0]["status"] == "intentional_flat"
    assert report["fixture_zero_fill"]["accounts"]["agent"]["actions"][0]["status"] == "unfilled"
    assert report["fixture_zero_fill"]["exact_paired_difference"] == 0
    assert report["fixture_capture_gap"]["accounts"]["agent"]["status"] == "unavailable_common_book"
    assert report["fixture_capture_gap"]["exact_paired_difference"] is None
    assert report["fixture_pending"]["accounts"]["agent"]["cash_from_settlement"] is None
    assert report["fixture_method_abstains"]["accounts"]["agent"]["actions"][0]["status"] == "abstained"
    assert report["fixture_late"]["accounts"]["agent"]["actions"][0]["status"] == "late_output"
    assert report["fixture_late"]["accounts"]["quant"]["status"] == "valid_flat"
    assert paired["expected_events"] == 7 and paired["matched_events"] == 3
    assert abs(paired["paired_events_only_mean_difference"] - float(Decimal("-0.2551668") / 3)) < 1e-12
    reversed_report, _ = compare_fixtures([(event, {"agent": actions["quant"], "quant": actions["agent"]})], capital, cap, rules)
    assert reversed_report[event.key]["exact_paired_difference"] == -report[event.key]["exact_paired_difference"]
    constrained_report, _ = compare_fixtures([(event, {"agent": actions["agent"], "quant": flat})], Decimal("1.60"), cap, rules)
    constrained = constrained_report[event.key]["accounts"]["agent"]
    assert constrained["actions"][0]["status"] == "filled" and constrained["actions"][1]["status"] == "unfilled"
    assert constrained["cash_after_entry"] == Decimal("0.198025")
    for invalid in ((replace(a_buy, asset="B_no"), flat[1]), (a_buy,), (a_buy, a_buy, flat[1])):
        try:
            compare_fixtures([(event, {"agent": invalid, "quant": flat})], capital, cap, rules)
        except ValueError:
            continue
        raise AssertionError("Accepted outside-token or incomplete or repeated condition decisions")
    return report, paired, ["shared_roster_order", "execute_against_replayed_size_updates", "independent_counterfactual_depth",
                            "partial_fill", "exact_cash_fees_and_payouts",
                            "exact_paired_difference", "explicit_flat", "verified_zero_fill", "retain_shared_book_gap",
                            "do_not_redeem_early", "preserve_abstention", "preserve_late_response", "preserve_all_paired_rows",
                            "common_metrics_adapter", "swap_arms_reverses_difference", "cash_constrained_second_order",
                            "validate_token_and_every_decision"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    events, paired, checks = check_artificial()
    now = datetime.now(UTC)
    args.output.mkdir()
    payload = {"evidence_class": "artificial_fixture_only", "events": events, "paired_arithmetic_fixture": paired}
    ledger_path = args.output / "artificial_accounts.json"
    ledger_path.write_text(json.dumps(payload, default=str, indent=2, allow_nan=False) + "\n")
    receipt = {
        "state": "paired_synthetic_execution_path_rehearsed", "recorded_at_utc": now.isoformat(),
        "runner": str(Path(__file__).resolve()), "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "libraries_sha256": {str(path): sha256(path.read_bytes()).hexdigest() for path in LIBRARIES.values()},
        "files_sha256": {ledger_path.name: sha256(ledger_path.read_bytes()).hexdigest()},
        "artificial_checks": checks, "artificial_checks_passed": len(checks),
        "artificial_event_rows": paired["expected_events"], "artificial_complete_pairs": paired["matched_events"],
        "fixture_parameters": "Independent event cash accounts, fixed roster priority, one common arrival, one buy or flat per binary contract, buy-only hold to redeemability, illustrative fee and book clock rule.",
        "observed_arm_outputs_read": False, "market_data_read": False, "historical_outcomes_read": False,
        "formal_protocol_frozen": False, "market_orders_simulated": 0, "strategy_returns_computed": False,
    }
    (args.output / "completion.json").write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")
    print(f'{len(checks)} checks across {paired["expected_events"]} artificial paired events')


if __name__ == "__main__":
    main()
