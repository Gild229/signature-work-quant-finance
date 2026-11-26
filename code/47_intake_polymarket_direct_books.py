import argparse
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy


HERE = Path(__file__).parent
ENGINE = runpy.run_path(str(HERE / "45_rehearse_polymarket_paper_execution.py"))
RAW_FIELDS = {"condition_id", "asset_id", "record_type", "venue_at_utc", "captured_at_utc",
              "bids", "asks", "source_record_sha256"}


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("Expected an explicit UTC timestamp")
    return stamp.astimezone(UTC)


def binding(roster):
    tokens = {}
    for event in roster["events"]:
        for row in event["conditions"]:
            condition = row["condition_id"]
            for side in ("yes", "no"):
                token = row[side + "_asset_id"]
                key = condition, token
                if (not re.fullmatch("0x[0-9a-f]{64}", condition) or not token.isdecimal()
                        or key in tokens):
                    raise ValueError("Invalid market/token identity in the bound roster")
                tokens[key] = {"outcome": side, "event_date_et": event["event_date_et"]}
    if len({token for _, token in tokens}) != len(tokens):
        raise ValueError("The roster maps one token to more than one condition")
    return tokens


def price_levels(data, descending):
    if not isinstance(data, list):
        raise ValueError("Expected a complete list of displayed levels")
    parsed = {}
    for row in data:
        if isinstance(row, dict) and row.keys() == {"price", "size"}:
            p, size = row["price"], row["size"]
        elif isinstance(row, list) and len(row) == 2:
            p, size = row
        else:
            raise ValueError("Unknown displayed level layout")
        p, size = Decimal(str(p)), Decimal(str(size))
        if not (p.is_finite() and size.is_finite() and 0 < p < 1 and size > 0 and p not in parsed):
            raise ValueError("Malformed or repeated displayed level")
        parsed[p] = size
    return [[str(p), str(parsed[p])] for p in sorted(parsed, reverse=descending)]


def organize_snapshot(row, tokens):
    if row.keys() != RAW_FIELDS or row["record_type"] != "direct_snapshot":
        raise ValueError("Require a direct full snapshot with the exact input fields")
    key = row["condition_id"], row["asset_id"]
    if key not in tokens or not re.fullmatch("[0-9a-f]{64}", row["source_record_sha256"]):
        raise ValueError("Unbound asset or source record")
    venue, capture = (utc(row[name]) for name in ("venue_at_utc", "captured_at_utc"))
    if venue > capture:
        raise ValueError("The recorded capture precedes the venue timestamp")
    bids, asks = price_levels(row["bids"], True), price_levels(row["asks"], False)
    status = "empty_book" if not (bids or asks) else "one_sided_book"
    if bids and asks:
        if Decimal(bids[0][0]) >= Decimal(asks[0][0]):
            raise ValueError("Locked or crossed direct snapshot")
        status = "displayed_two_sided_depth"
    return {**row, **tokens[key], "bids": bids, "asks": asks, "status": status,
            "venue_at_utc": venue.isoformat(), "captured_at_utc": capture.isoformat()}


def to_paper_book(snapshot):
    if snapshot["status"] != "displayed_two_sided_depth":
        raise ValueError("The current paper engine requires verified two-sided displayed depth")
    bids, asks = (tuple((Decimal(p), Decimal(q)) for p, q in snapshot[side]) for side in ("bids", "asks"))
    return ENGINE["Book"](snapshot["asset_id"], utc(snapshot["venue_at_utc"]), utc(snapshot["captured_at_utc"]),
                          bids, asks, snapshot["source_record_sha256"])


def select_past(records, condition, token, arrival_utc, max_venue_age, known_gaps=()):
    arrival = utc(arrival_utc)
    if max_venue_age <= timedelta(0):
        raise ValueError("Specify a positive maximum snapshot age")
    local = [x for x in records if (x["condition_id"], x["asset_id"]) == (condition, token)]
    if any(utc(record["captured_at_utc"]) == arrival for record in local):
        return None, "ambiguous_arrival_tie"
    prior = [x for x in local if utc(x["captured_at_utc"]) < arrival]
    if not prior:
        return None, "no_prior_snapshot"
    latest_time = max(utc(x["captured_at_utc"]) for x in prior)
    latest = [x for x in prior if utc(x["captured_at_utc"]) == latest_time]
    if len({record["source_record_sha256"] for record in latest}) > 1:
        return None, "conflicting_snapshot_time"
    record = latest[0]
    for lo, hi in ((utc(start), utc(end)) for start, end in known_gaps):
        if lo >= hi:
            raise ValueError("A known gap needs increasing UTC endpoints")
        if lo < arrival and latest_time < hi:
            return None, "known_capture_gap"
    if arrival - utc(record["venue_at_utc"]) > max_venue_age:
        return None, "stale_snapshot"
    if record["status"] != "displayed_two_sided_depth":
        return None, record["status"]
    return to_paper_book(record), "snapshot_candidate"


def check_artificial():
    c, a = "0x" + "a" * 64, "123"
    start = "2000-01-01T01:00:00+00:00"
    captured = "2000-01-01T01:00:01+00:00"
    arrival = "2000-01-01T01:00:02+00:00"
    tokens = {(c, a): {"outcome": "yes", "event_date_et": "2000-01-01"}}
    raw = {"condition_id": c, "asset_id": a, "record_type": "direct_snapshot", "venue_at_utc": start,
           "captured_at_utc": captured, "bids": [["0.37", "4"], ["0.40", "8"]],
           "asks": [["0.45", "3"], ["0.43", "10"]], "source_record_sha256": "1" * 64}
    normalized = organize_snapshot(raw, tokens)
    assert to_paper_book(normalized).asks[0] == (Decimal("0.43"), Decimal("10"))
    assert organize_snapshot({**raw, "bids": [], "asks": []}, tokens)["status"] == "empty_book"
    assert organize_snapshot({**raw, "bids": []}, tokens)["status"] == "one_sided_book"
    options = timedelta(seconds=3)
    assert select_past([normalized], c, a, arrival, options)[1] == "snapshot_candidate"
    assert select_past([normalized], c, a, captured, options)[1] == "ambiguous_arrival_tie"
    assert select_past([normalized], c, a, start, options)[1] == "no_prior_snapshot"
    assert select_past([normalized], c, a, arrival, timedelta(seconds=1))[1] == "stale_snapshot"
    assert select_past([normalized], c, a, arrival, options, [(captured, arrival)])[1] == "known_capture_gap"
    conflict = {**normalized, "source_record_sha256": "2" * 64}
    assert select_past([normalized, conflict], c, a, arrival, options)[1] == "conflicting_snapshot_time"
    rejected = 0
    for invalid in ({**raw, "asset_id": "456"}, {**raw, "asks": [["0.39", "2"]]},
                    {**raw, "bids": [["0.40", "8"], ["0.40", "9"]]},
                    {**raw, "venue_at_utc": arrival}, {**raw, "record_type": "delta"}):
        try:
            organize_snapshot(invalid, tokens)
        except ValueError:
            rejected += 1
    assert rejected == 5
    return ["normalize_precise_sorted_levels", "separate_empty_and_one_sided_books", "exact_asset_binding",
            "reject_crossed_book", "reject_duplicate_prices", "reject_inverted_clocks", "reject_unverified_delta",
            "accept_explicitly_bounded_direct_snapshot", "reject_same_time_arrival", "reject_future_snapshot",
            "reject_stale_snapshot", "reject_known_capture_gap", "reject_conflicting_snapshot_time"]


def verify_development(input_, roster, output):
    payload = json.loads(input_.read_bytes())
    scope_root = roster.parent
    receipt = json.loads((scope_root / "completion.json").read_bytes())
    roster_bytes = roster.read_bytes()
    roster_hash = sha256(roster_bytes).hexdigest()
    if roster.name != "rocklabs_request_scope.json" or roster_hash != receipt["output_files_sha256"][str(roster.resolve())]:
        raise ValueError("The development identity roster differs from its receipt")
    tokens = binding(json.loads(roster_bytes))
    normalized = [organize_snapshot(row, tokens) for row in payload["snapshots"]]
    if any(rec["event_date_et"] != payload["source"]["date_et"] for rec in normalized):
        raise ValueError("The snapshot does not bind to its development date")
    if len(normalized) != len({rec["source_record_sha256"] for rec in normalized}):
        raise ValueError("Repeated raw snapshot record")
    for record in normalized:
        to_paper_book(record)
    covered = {(r["condition_id"], r["asset_id"]) for r in normalized}
    count = len({c for c, _ in covered if all((cc, a) in covered for cc, a in tokens if cc == c)})
    summary = {
        "recorded_at_utc": datetime.now(UTC).isoformat(), "evidence_class": "observed_development_depth_intake_only",
        "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "input_sha256": sha256(input_.read_bytes()).hexdigest(), "roster_sha256": roster_hash,
        "source": payload["source"], "snapshots": normalized, "direct_snapshots_validated": len(normalized),
        "covered_condition_token_pairs": len(covered), "conditions_with_both_outcome_tokens_present_at_any_time": count,
        "paper_book_adaptations": len(normalized), "artificial_checks": check_artificial(),
        "continuity_certified": False, "market_orders_simulated": 0, "market_returns_computed": False,
        "settlement_labels_read": False, "formal_protocol_frozen": False,
    }
    with output.open("x") as handle:
        json.dump(summary, handle, indent=2, allow_nan=False)
        handle.write("\n")


def main():
    parser = argparse.ArgumentParser()
    for flag in ("input", "roster", "output"):
        parser.add_argument(f"--{flag}", required=True, type=Path)
    args = parser.parse_args()
    verify_development(args.input, args.roster, args.output)


if __name__ == "__main__":
    main()
