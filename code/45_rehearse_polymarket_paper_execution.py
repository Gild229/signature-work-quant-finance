import argparse
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from hashlib import sha256
import json
from pathlib import Path
import runpy


ZERO = Decimal("0")
ONE = Decimal("1")
MICRO = Decimal("0.000001")
HERE = Path(__file__).parent


@dataclass(frozen=True)
class Book:
    asset: str
    venue_at: datetime
    captured_at: datetime
    bids: tuple
    asks: tuple
    evidence_id: str


@dataclass(frozen=True)
class Buy:
    asset: str
    ready_at: datetime
    arrives_at: datetime
    shares: Decimal
    max_price: Decimal
    budget: Decimal
    allow_partial: bool


@dataclass(frozen=True)
class Rules:
    tick: Decimal
    share_step: Decimal
    min_order_shares: Decimal
    fee_rate_fixture: Decimal
    max_book_age: timedelta


def money(value):
    return value.quantize(MICRO, rounding=ROUND_CEILING)


def fee(shares, price, rules):
    return money(shares * rules.fee_rate_fixture * price * (ONE - price))


def cash_cost(shares, price, rules):
    return money(shares * price) + fee(shares, price, rules)


def affordable_lots(upper, remaining_cash, price, rules):
    low, high = 0, upper
    while low < high:
        probe = (low + high + 1) // 2
        if cash_cost(probe * rules.share_step, price, rules) <= remaining_cash:
            low = probe
        else:
            high = probe - 1
    return low


def valid_levels(rows, tick):
    return (len({p for p, _ in rows}) == len(rows)
            and all(p.is_finite() and q.is_finite() and ZERO < p < ONE and p % tick == ZERO and q > ZERO
                    for p, q in rows))


def unavailable_reason(book, order, rules):
    if book is None:
        return "missing_book"
    if order.asset != book.asset or not book.evidence_id:
        return "unbound_book"
    if (book.venue_at.utcoffset() != timedelta(0) or book.captured_at.utcoffset() != timedelta(0)
            or not book.venue_at <= book.captured_at <= order.arrives_at):
        return "book_outside_information_clock"
    if order.arrives_at - book.venue_at > rules.max_book_age:
        return "stale_book"
    if (not book.bids or not book.asks or not valid_levels(book.bids, rules.tick)
            or not valid_levels(book.asks, rules.tick)):
        return "unverified_two_sided_depth"
    if max(p for p, _ in book.bids) >= min(p for p, _ in book.asks):
        return "locked_or_crossed_book"
    return None


def paper_buy(book, order, rules):
    values = (rules.tick, rules.share_step, rules.min_order_shares, rules.fee_rate_fixture,
              order.shares, order.max_price, order.budget)
    if (not all(value.is_finite() for value in values) or not order.asset or type(order.allow_partial) is not bool
            or not ZERO < rules.tick < ONE or rules.share_step <= ZERO or rules.min_order_shares <= ZERO
            or not ZERO <= rules.fee_rate_fixture <= ONE or rules.max_book_age <= timedelta(0)
            or order.shares < rules.min_order_shares or order.shares % rules.share_step != ZERO
            or not ZERO < order.max_price < ONE or order.max_price % rules.tick != ZERO
            or order.budget < ZERO or order.arrives_at < order.ready_at
            or order.ready_at.utcoffset() != timedelta(0) or order.arrives_at.utcoffset() != timedelta(0)):
        raise ValueError("Invalid fixture order or rules")
    veto = unavailable_reason(book, order, rules)
    if veto:
        return {"status": "unavailable_book", "reason": veto, "fills": [], "cash_debit": ZERO}

    remaining_lots = int(order.shares / rules.share_step)
    remaining_cash = order.budget
    fills = []
    for price, size in sorted(book.asks):
        if price > order.max_price or not remaining_lots:
            break
        shown_lots = int((size / rules.share_step).to_integral_value(rounding=ROUND_FLOOR))
        lots = affordable_lots(min(shown_lots, remaining_lots), remaining_cash, price, rules)
        if lots:
            shares = lots * rules.share_step
            base = money(shares * price)
            amount = fee(shares, price, rules)
            fills.append({"asset": order.asset, "price": price, "shares": shares,
                          "principal": base, "fee": amount, "book_evidence_id": book.evidence_id})
            remaining_lots -= lots
            remaining_cash -= base + amount
    if remaining_lots and not order.allow_partial:
        return {"status": "unfilled", "reason": "fill_or_kill", "fills": [], "cash_debit": ZERO}
    status = "filled" if not remaining_lots else ("partial" if fills else "unfilled")
    return {"status": status, "reason": None if not remaining_lots else "price_depth_or_budget_cap",
            "fills": fills, "cash_debit": order.budget - remaining_cash}


def fixture_cash_account(books, orders, rules, cash):
    if not cash.is_finite() or cash < ZERO or any(
        before.arrives_at > after.arrives_at for before, after in zip(orders, orders[1:])
    ):
        raise ValueError("Use nonnegative cash and chronological fixture orders")
    current = dict(books)
    depleted, results = set(), []
    for order in orders:
        if order.asset in depleted:
            results.append({"status": "unfilled", "reason": "no_remaining_displayed_asks", "fills": [], "cash_debit": ZERO})
            continue
        book = current.get(order.asset)
        result = paper_buy(book, replace(order, budget=min(order.budget, cash)), rules)
        cash -= result["cash_debit"]
        results.append(result)
        if result["fills"]:
            sizes = dict(book.asks)
            for fill in result["fills"]:
                sizes[fill["price"]] -= fill["shares"]
            asks = tuple((p, q) for p, q in sizes.items() if q > ZERO)
            current[order.asset] = replace(book, asks=asks)
            if not asks:
                depleted.add(order.asset)
    return {"orders": results, "cash": cash}


def synthetic_settlement(fills, winner, capital):
    if any(fill["asset"] not in winner or type(winner[fill["asset"]]) is not int or winner[fill["asset"]] not in (0, 1)
           for fill in fills):
        raise ValueError("Every fixture position needs a binary payout")
    remaining = capital - sum((fill["principal"] + fill["fee"] for fill in fills), ZERO)
    if remaining < ZERO:
        raise ValueError("Fixture account has insufficient cash")
    payout = sum((fill["shares"] * winner[fill["asset"]] for fill in fills), ZERO)
    return {"cash_after_execution": remaining, "cash_from_settlement": payout, "ending_equity_net": remaining + payout}


def check_fixtures():
    t = datetime(2000, 1, 1, tzinfo=UTC)
    rules = Rules(Decimal("0.01"), ONE, Decimal("2"), Decimal("0.07"), timedelta(seconds=3))
    order = Buy("synthetic_yes", t, t + timedelta(seconds=2), Decimal("6"), Decimal("0.55"), Decimal("12"), False)
    book = Book("synthetic_yes", t, t + timedelta(seconds=1),
                ((Decimal("0.45"), Decimal("20")),),
                ((Decimal("0.55"), Decimal("10")), (Decimal("0.48"), Decimal("4"))), "fixture_snapshot")
    filled = paper_buy(book, order, rules)
    shares = [row["shares"] for row in filled["fills"]]
    prices = [row["price"] for row in filled["fills"]]
    assert filled["status"] == "filled" and shares == [Decimal("4"), Decimal("2")]
    assert prices == [Decimal("0.48"), Decimal("0.55")] and filled["cash_debit"] == Decimal("3.124538")
    capped = paper_buy(book, replace(order, budget=Decimal("2.1"), allow_partial=True), rules)
    assert capped["status"] == "partial" and sum(row["shares"] for row in capped["fills"]) == 4
    assert capped["cash_debit"] <= Decimal("2.1")
    fok = paper_buy(book, replace(order, budget=Decimal("2.1")), rules)
    assert fok["status"] == "unfilled" and fok["cash_debit"] == 0 and not fok["fills"]
    limit = paper_buy(book, replace(order, max_price=Decimal("0.48"), allow_partial=True), rules)
    assert limit["status"] == "partial" and len(limit["fills"]) == 1
    assert paper_buy(None, order, rules)["reason"] == "missing_book"
    only_ask = replace(book, asks=((Decimal("0.48"), Decimal("6")),))
    isolated = replace(order, shares=Decimal("4"), allow_partial=True)
    cash = Decimal("12")
    combined = fixture_cash_account({book.asset: only_ask}, [isolated, isolated, isolated], rules, cash)
    assert [leg["status"] for leg in combined["orders"]] == ["filled", "partial", "unfilled"]
    assert combined["cash"] == cash - sum(leg["cash_debit"] for leg in combined["orders"])
    assert sum(fill["shares"] for leg in combined["orders"] for fill in leg["fills"]) == 6
    cases = [
        (replace(book, asset="synthetic_no"), "unbound_book"),
        (replace(book, captured_at=t + timedelta(seconds=3)), "book_outside_information_clock"),
        (replace(book, venue_at=t - timedelta(seconds=2)), "stale_book"),
        (replace(book, bids=((Decimal("0.48"), ONE),)), "locked_or_crossed_book"),
    ]
    assert all(paper_buy(other, order, rules)["reason"] == reason for other, reason in cases)
    pnl = synthetic_settlement(filled["fills"], {"synthetic_yes": 1}, Decimal("12"))
    assert pnl["ending_equity_net"] == Decimal("14.875462")
    compare = runpy.run_path(str(HERE / "18_polymarket_paired_endpoint_metrics.py"))["paired_event_net_equity"]
    base = {"event_group": "synthetic_date", "execution_protocol_id": "synthetic_execution", "starting_equity": 12}
    paired = compare(["synthetic_date"], [{**base, "status": "traded", "ending_equity_net": float(pnl["ending_equity_net"])}],
                     [{**base, "status": "valid_flat", "ending_equity_net": 12}],
                     execution_protocol_id="synthetic_execution")
    assert paired["matched_events"] == 1
    return {
        "checks": ["walk_asks_in_price_order", "charge_per_level_fees", "cap_cash_and_allow_partial",
                   "fill_or_kill_is_atomic", "honor_limit", "retain_missing_book_status", "share_book_and_cash_within_arm",
                   "bind_outcome_token",
                   "reject_future_book", "reject_stale_book", "reject_crossed_book", "reconcile_settlement",
                   "paired_equity_adapter"],
        "paired_fixture": paired, "market_orders_simulated": 0, "market_returns_computed": False,
        "settlement_labels_read": False, "formal_protocol_frozen": False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    report = {"recorded_at_utc": datetime.now(UTC).isoformat(), "evidence_class": "artificial_fixture_only",
              "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(), **check_fixtures()}
    with args.output.open("x") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")


if __name__ == "__main__":
    main()
