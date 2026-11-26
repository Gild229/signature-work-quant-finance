import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
from statistics import median


HERE = Path(__file__).resolve().parent
TIMELINE_PATH = HERE / "114_index_polymarket_combined_direct_ladder_timeline.py"
TIMELINE = runpy.run_path(str(TIMELINE_PATH))
ROOT = TIMELINE["ROOT"]
TIMELINE_OUTPUT = TIMELINE["OUTPUT"]
EARLY_WITNESS = ROOT / "polymarket_nov21_24_early_book_witnesses_20261126"
LATE_WITNESS = TIMELINE["WITNESS"]
OUTPUT = ROOT / "polymarket_nov21_24_paired_displayed_depth_20261126"
SIDES = ("yes", "no")
LEVELS = ("bids", "asks")
CURVE_COLUMNS = ("native_price_pusd_per_share", "displayed_shares", "cumulative_displayed_shares",
                 "cumulative_gross_displayed_pusd")
PRICE = re.compile(r"0\.[0-9]{4}")
SIZE = re.compile(r"(?:0|[1-9][0-9]*)\.[0-9]{6}")
WITNESS_KIND = {"same_primary_p": "same_primary_retained_witness",
                "same_primary_retained_witness": "same_primary_retained_witness",
                "same_nonprimary_retained_witness": "same_nonprimary_retained_witness"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def exact_decimal(value):
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, str):
        parsed = Decimal(value)
    else:
        raise ValueError("Use exact decimal text or Decimal objects")
    require(parsed.is_finite(), "Decimal must be finite")
    return parsed


def native_order(levels, side):
    require(side in LEVELS, "Name the native bid or ask ladder")
    rows = tuple((exact_decimal(price), exact_decimal(size)) for price, size in levels)
    require(all(Decimal(0) < price < Decimal(1) and size > 0 for price, size in rows)
            and len({price for price, _ in rows}) == len(rows), "Nonpositive, out-of-range or duplicate displayed level")
    return sorted(rows, key=lambda row: row[0], reverse=side == "bids")


def precision(rows, extra=()):
    values = tuple(number for level in rows for number in level) + tuple(extra)
    sizes = [len(value.as_tuple().digits) + abs(value.as_tuple().exponent) for value in values]
    return 3 * max(sizes, default=1) + len(str(len(rows))) + 8


def displayed_curve(levels, side):
    ordered = native_order(levels, side)
    with localcontext() as context:
        context.prec = precision(ordered)
        shares, gross = Decimal(0), Decimal(0)
        points = []
        for price, size in ordered:
            shares += size
            gross += price * size
            points.append(tuple(format(value, "f") for value in (price, size, shares, gross)))
    return points


def quote_displayed_size(levels, *, side, requested_size):
    ordered = native_order(levels, side)
    requested = exact_decimal(requested_size)
    require(requested > 0, "Requested display lookup size must be positive and explicit")
    with localcontext() as context:
        context.prec = precision(ordered, (requested,))
        uncovered, gross, marginal = requested, Decimal(0), None
        for price, size in ordered:
            take = min(size, uncovered)
            gross += price * take
            uncovered -= take
            if take:
                marginal = price
            if uncovered == 0:
                break
        represented = requested - uncovered
        average = Fraction(gross) / Fraction(represented) if represented else None
        return {"requested_shares": format(requested, "f"), "represented_by_displayed_levels_shares": format(represented, "f"),
                "unrepresented_shares": format(uncovered, "f"), "displayed_levels_cover_the_request": uncovered == 0,
                "visible_gross_pusd": format(gross, "f"), "full_request_gross_pusd": format(gross, "f") if uncovered == 0 else None,
                "last_visible_marginal_price": format(marginal, "f") if marginal is not None else None,
                "visible_weighted_average_exact": None if average is None else {"numerator": str(average.numerator),
                                                                                 "denominator": str(average.denominator)},
                "execution_or_fill_established": False}


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False) + "\n").encode()


def read_bound(folder, filename, bindings):
    receipt, path = folder / "completion.json", folder / filename
    head, raw = receipt.read_bytes(), path.read_bytes()
    report = json.loads(head)
    require(digest(raw) == report["files_sha256"][filename], f"Input differs from sealed receipt: {path.name}")
    bindings.update({str(receipt): digest(head), str(path): digest(raw)})
    rows = [json.loads(line) for line in raw.splitlines()] if filename.endswith(".jsonl") else json.loads(raw)
    return report, rows


def pair_key(row, received_field):
    return row["event_date_et"], row["condition_id"], TIMELINE["clock"](row[received_field])


def unique(rows, key):
    result = {key(row): row for row in rows}
    require(len(result) == len(rows), "Repeated coordinate in a sealed source")
    return result


def clock_equal(a, b):
    return TIMELINE["clock"](a) == TIMELINE["clock"](b)


def match_witness(witness, ref, raw_pair, side):
    observed = witness["snapshots"][side]
    if isinstance(observed, list):
        observed, = observed
    identities = ("asset_id", "manifest_generation", "row_ordinal", "source_file", "source_record_sha256")
    require(all(observed[k] == ref[k] == raw_pair[k] for k in identities)
            and all(clock_equal(observed[k], ref[k]) and clock_equal(ref[k], raw_pair[k])
                    for k in ("venue_at_utc", "received_at_utc"))
            and observed["witness_status"] == "exact_provenance_join"
            and isinstance(observed["source_witness"], str) and type(observed["is_primary_copy"]) is bool,
            "Native ladder references differ from the companion-projected witness record")
    return {key: observed[key] for key in (*identities, "source_witness", "is_primary_copy", "sequence", "witness_status",
                                            "venue_at_utc", "received_at_utc")}


def display_for_native(row, ref):
    require(row["state"] == TIMELINE["VALID"] and row["asset_id"] == ref["asset_id"], "Invalid native book cannot supply display")
    depth = {}
    for side in LEVELS:
        rows = row[side]
        require(rows and all(isinstance(price, str) and PRICE.fullmatch(price) and isinstance(size, str) and SIZE.fullmatch(size)
                             for price, size in rows), "Exact native price and displayed share widths changed")
        curve = displayed_curve(rows, side)
        touch = "bid" if side == "bids" else "ask"
        price, size = curve[0][:2]
        require((price, size) == (ref[f"best_{touch}"], ref[f"best_{touch}_size"])
                and len(curve) == ref[f"{touch}_levels"]
                and Decimal(curve[-1][2]) == Decimal(ref[f"total_displayed_{touch}_size"]),
                "Expanded visible ladder differs from source level count, touch or displayed size")
        depth[side] = {"touch_price_pusd_per_share": price, "touch_shares": size, "levels": len(curve),
                       "total_displayed_shares": curve[-1][2], "total_gross_at_displayed_levels_pusd": curve[-1][3],
                       "ordered_display_curve": curve}
    bid, ask = (Decimal(depth[key]["touch_price_pusd_per_share"]) for key in LEVELS)
    spread = ask - bid
    require(spread > 0, "Locked or crossed book cannot give a native displayed spread")
    return {"positive_spread_pusd_per_share": format(spread, "f"), **depth}


def load():
    bindings = {str(TIMELINE_PATH): digest(TIMELINE_PATH.read_bytes())}
    source, pairs = read_bound(TIMELINE_OUTPUT, "same_archive_millisecond_pairs.jsonl", bindings)
    _, original_index = read_bound(TIMELINE_OUTPUT, "source_key_index.jsonl", bindings)
    early, early_pairs = read_bound(EARLY_WITNESS, "verified_early_pairs.json", bindings)
    late, late_pairs = read_bound(LATE_WITNESS, "same_archive_ms_pairs.jsonl", bindings)
    require(source["runner_sha256"] == bindings[str(TIMELINE_PATH)]
            and source["same_archive_received_clock_pair_groups"] == len(pairs) == 159
            and len(early_pairs) == early["target_pairs"] == 19 and early["exactly_joined_ordinals"] == 38
            and len(late_pairs) == 140 and not early["settlement_outcomes_read"]
            and not late["settlement_outcomes_read"] and not source["settlement_outcomes_read"],
            "Only the exact completed early and late development pair scopes are allowed")
    for record in (source, early, late):
        require(all(bindings.get(path, value) == value for path, value in record["input_files_sha256"].items()),
                "Source recorder and ladder receipts disagree on a shared source file")
    merged = unique([*early_pairs, *late_pairs], lambda row: pair_key(row, "archive_millisecond_utc"))
    index_pairs = unique(pairs, lambda row: pair_key(row, "archive_received_millisecond_utc"))
    early_keys = {pair_key(row, "archive_millisecond_utc") for row in early_pairs}
    require(merged.keys() == index_pairs.keys(), "Witness projections do not cover all exact 114 pair coordinates")
    lookup = TIMELINE["load_lookup"]()
    result = []
    for key, pair in sorted(index_pairs.items()):
        date, condition, received = key
        witness = merged[key]
        given_status = witness["witness_pair_status"]
        expected_segment = TIMELINE["NOMINAL"] if key in early_keys else TIMELINE["TAIL"]
        require(pair["segment"] == expected_segment and pair["yes_no_same_received_clock_combinations"] == 1
                and pair["witness_pair_status"] == (given_status if expected_segment == TIMELINE["TAIL"]
                                                    else "early_witness_not_checked_here")
                and given_status in WITNESS_KIND, "Pair segment, identity or exact provenance classification changed")
        native_books, event_groups = {}, set()
        for side in SIDES:
            source_ref, = pair["source_snapshot_refs_by_side"][side]
            ref = lookup.by_source(*TIMELINE["exact_record_key"](source_ref))
            require(ref["outcome_token_side"] == side and ref["segment"] == pair["segment"]
                    and TIMELINE["base_key"](ref) == (date, condition, source_ref["asset_id"])
                    and TIMELINE["clock"](ref["received_at_utc"]) == received,
                    "Native ladder no longer binds to its exact pair clock")
            provenance = match_witness(witness, ref, source_ref, side)
            row = lookup.source_record(ref)
            native_books[side] = {"source": {**provenance, "source_archive_sha256": ref["source_archive_sha256"]},
                                  **display_for_native(row, ref)}
            event_groups.add(ref["event_group"])
        event_group, = event_groups
        y, n = (native_books[side]["source"] for side in SIDES)
        native_equal = clock_equal(y["venue_at_utc"], n["venue_at_utc"])
        is_primary_pair = WITNESS_KIND[given_status] == "same_primary_retained_witness"
        require(y["source_witness"] == n["source_witness"]
                and y["is_primary_copy"] is n["is_primary_copy"] is is_primary_pair
                and native_equal == bool(pair["yes_no_same_received_and_venue_clock_combinations"]),
                "Pair recorder status or venue millisecond differs from verified source")
        result.append({"event_date_et": date, "event_group": event_group, "condition_id": condition,
                       "archive_received_millisecond_utc": received.isoformat(timespec="milliseconds"),
                       "segment": pair["segment"], "witness_pair_status": WITNESS_KIND[given_status],
                       "same_recorded_venue_millisecond": native_equal, "native_display": native_books})
    return result, original_index, bindings


def fixture_checks():
    levels = (("0.4000", "2.000000"), ("0.6000", "1.000000"))
    buy = quote_displayed_size(levels, side="asks", requested_size="2.500000")
    sell = quote_displayed_size(levels, side="bids", requested_size="2.500000")
    thin = quote_displayed_size(levels, side="asks", requested_size="5")
    empty = quote_displayed_size([], side="asks", requested_size="1")
    exact = quote_displayed_size(levels, side="asks", requested_size="3")
    precision_probe = quote_displayed_size([("0.0001", "0.000001")], side="asks", requested_size="0.000001")
    checks = {"cheapest_asks_first_and_partial_last_level": buy["full_request_gross_pusd"] == "1.1000000000"
              and buy["last_visible_marginal_price"] == "0.6000",
              "highest_bids_first": sell["full_request_gross_pusd"] == "1.2000000000",
              "insufficient_visible_depth_preserves_unpriced_remainder": thin["unrepresented_shares"] == "2.000000"
              and thin["full_request_gross_pusd"] is None,
              "empty_book_does_not_fabricate_average_or_quote": empty["visible_weighted_average_exact"] is None
              and empty["full_request_gross_pusd"] is None,
              "exact_requested_quantity_uses_all_displayed_levels": exact["displayed_levels_cover_the_request"]
              and exact["full_request_gross_pusd"] == "1.4000000000",
              "small_sizes_remain_exact_to_native_product_precision": precision_probe["full_request_gross_pusd"] == "0.0000000001",
              "curve_cumulative_and_direct_lookup_reconcile": displayed_curve(levels, "asks")[-1][-1] == exact["visible_gross_pusd"],
              "weighted_average_is_exact_rational": buy["visible_weighted_average_exact"] == {"numerator": "11", "denominator": "25"}}
    try:
        quote_displayed_size([*levels, levels[0]], side="asks", requested_size="1")
    except ValueError:
        checks["duplicate_level_rejected"] = True
    else:
        checks["duplicate_level_rejected"] = False
    require(all(checks.values()), f"Artificial display checks failed: {[key for key, passed in checks.items() if not passed]}")
    return checks


def spread(values):
    return {label: format(value, "f") for label, value in
            (("minimum", min(values)), ("median", median(values)), ("maximum", max(values)))}


def summaries(rows, index):
    by_date, native_by_clock = defaultdict(list), defaultdict(set)
    for row in rows:
        by_date[row["event_date_et"]].append(row)
    for ref in index:
        if ref["state"] == TIMELINE["VALID"]:
            native_by_clock[ref["event_date_et"], TIMELINE["clock"](ref["received_at_utc"])].add(ref["asset_id"])
    results = []
    for date, pairs in sorted(by_date.items()):
        condition_times = defaultdict(set)
        for pair in pairs:
            condition_times[pair["archive_received_millisecond_utc"]].add(pair["condition_id"])
        side = {}
        for name in SIDES:
            books = [pair["native_display"][name] for pair in pairs]
            side[name] = {"positive_spread_pusd_per_share": spread([Decimal(book["positive_spread_pusd_per_share"]) for book in books])}
            for ladder in LEVELS:
                side[name][ladder] = {key: spread([Decimal(book[ladder][key]) for book in books])
                                      for key in ("touch_shares", "total_displayed_shares")}
        groups = {pair["event_group"] for pair in pairs}
        event_group, = groups
        results.append({"event_date_et": date, "event_group": event_group, "pair_coordinates": len(pairs),
                        "conditions_with_any_pair": len({pair["condition_id"] for pair in pairs}),
                        "pair_coordinates_by_segment": dict(Counter(pair["segment"] for pair in pairs)),
                        "pair_coordinates_by_retained_witness": dict(Counter(pair["witness_pair_status"] for pair in pairs)),
                        "max_native_tokens_visible_at_one_archive_millisecond": max(
                            len(seen) for (day, _), seen in native_by_clock.items() if day == date
                        ),
                        "max_conditions_with_both_native_tokens_at_one_archive_millisecond": max(map(len, condition_times.values())),
                        "full_roster_tokens_per_event": 22, "descriptive_distributions_by_native_token": side})
    return results


def run(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    checks = fixture_checks()
    rows, index, bindings = load()
    daily = summaries(rows, index)
    output.mkdir(parents=True, exist_ok=False)
    files = {"paired_displayed_depth_curves.jsonl": b"".join(canonical(row) for row in rows),
             "displayed_depth_summary_by_date.json": canonical(daily), "artificial_display_checks.json": canonical(checks)}
    for name, body in files.items():
        (output / name).write_bytes(body)
    levels = sum(book[side]["levels"] for row in rows for book in row["native_display"].values() for side in LEVELS)
    report = {"state": "common_snapshot_displayed_depth_described_development_only", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "development_only": True, "event_dates_et": [row["event_date_et"] for row in daily], "pair_coordinates": len(rows),
              "native_token_books": 2 * len(rows), "native_bid_or_ask_levels": levels, "paired_conditions_total_by_date": sum(
                  row["conditions_with_any_pair"] for row in daily),
              "pair_witness_counts": dict(Counter(row["witness_pair_status"] for row in rows)),
              "curve_columns": CURVE_COLUMNS, "price_decimals": 4, "quantity_decimals": 6,
              "cumulative_gross_product_decimals": 10, "real_requested_trade_size_used": None,
              "whole_event_synchronous_full_roster_dates": sum(
                  row["max_native_tokens_visible_at_one_archive_millisecond"] >= row["full_roster_tokens_per_event"] for row in daily
              ),
              "artificial_checks_passed": sum(checks.values()), "runner_sha256": digest(Path(__file__).read_bytes()),
              "input_files_sha256": bindings, "files_sha256": {name: digest(body) for name, body in files.items()},
              "network_calls": 0, "settlement_outcomes_read": False, "models_run": 0, "orders_simulated": 0,
              "strategy_returns_calculated": False, "venue_arrival_or_book_continuity_verified": False,
              "limitations": ["The bid-side cumulative gross is displayed sell proceeds and the ask-side cumulative gross is displayed buy cost, before any fee. These are observations, not simulated fills.",
                              "Source prices and shares retain native four- and six-decimal precision. Visible quantities from different timestamps, tokens or recorder categories are never pooled as executable inventory.",
                              "Quote-time same-recorder status does not establish same arrival, simultaneous visibility to the researcher, displayed size persistence, market impact or actual fill eligibility.",
                              "No order size was applied to real ladders. The requested-size API was tested on artificial examples only and does not extrapolate an unobserved remainder."]}
    (output / "completion.json").write_bytes(canonical(report))
    print(f"{len(rows)} archived pair coordinates, {levels} exact native levels, {sum(checks.values())} artificial quote checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    run(parser.parse_args().output)
