import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path


def digest(content):
    return sha256(content).hexdigest()


def inputs(directory, names, bindings):
    path = directory / "completion.json"
    body = path.read_bytes()
    receipt = json.loads(body)
    bindings[str(path)] = digest(body)
    results = []
    for name in names:
        file = directory / name
        raw = file.read_bytes()
        if digest(raw) != receipt["files_sha256"][name]:
            raise ValueError("Input differs from its completed audit")
        bindings[str(file)] = digest(raw)
        results.append(json.loads(raw))
    return results


def previous_record(trade, books, date_verified):
    if not date_verified:
        return "day_book_window_unverified", None, None
    at = datetime.fromisoformat(trade["collector_received_at_utc"])
    local = [row for row in books if (row["condition_id"], row["asset_id"]) == (trade["condition_id"], trade["asset_id"])
             and row["result"] == "valid_uncrossed_two_sided_depth"]
    if any(datetime.fromisoformat(row["collector_time_utc"]) == at for row in local):
        return "same_collector_millisecond_order_unresolved", None, None
    previous = [row for row in local if datetime.fromisoformat(row["collector_time_utc"]) < at]
    if not previous:
        return "no_prior_valid_direct_book_in_scanned_window", None, None
    latest = max(row["collector_time_utc"] for row in previous)
    candidates = [row for row in previous if row["collector_time_utc"] == latest]
    if len(candidates) != 1:
        return "ambiguous_latest_direct_book", None, None
    return "prior_valid_direct_book_observation", latest, (at-datetime.fromisoformat(latest)).total_seconds()


def check_fixture():
    trade = {"condition_id": "fixture", "asset_id": "1", "collector_received_at_utc": "2000-01-01T11:02:00+00:00"}
    book = {"condition_id": "fixture", "asset_id": "1", "collector_time_utc": "2000-01-01T11:01:00+00:00",
            "result": "valid_uncrossed_two_sided_depth"}
    assert previous_record(trade, [book], True)[2] == 60
    assert previous_record(trade, [book, book], True)[0] == "ambiguous_latest_direct_book"
    assert previous_record(trade, [book], False)[0] == "day_book_window_unverified"
    assert previous_record(trade, [{**book, "collector_time_utc": trade["collector_received_at_utc"]}], True)[1] is None
    return ["match_exact_prior_token", "preserve_ambiguity", "keep_archive_failure_unknown", "exclude_equal_time_ties"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    bindings = {}
    root = args.evidence_root.resolve()
    fee, selections = inputs(root / "polymarket_post_fee_taker_sample_20261126",
                             ("observed_taker_fees.json", "selected_transactions.json"), bindings)
    dates, books = inputs(root / "polymarket_nov21_24_v31_depth_20261126",
                          ("date_depth_summary.json", "snapshot_depth_summary.json"), bindings)
    hashes = {row["target"]["event_date_et"]: row["manifest_sha256"] for row in selections}
    by_day = {row["event_date_et"]: row for row in dates}
    checks = check_fixture()
    output = []
    for trade in fee:
        day = trade["event_date_et"]
        audit = by_day[day]
        if hashes[day] != audit["manifest_sha256"]:
            raise ValueError("Fee and depth audits use different published source generations")
        date_verified = audit["counts"] is not None and audit["status"].startswith("bounded_")
        status, previous, age = previous_record(trade, [book for book in books if book["event_date_et"] == day], date_verified)
        output.append({"event_date_et": day, "condition_id": trade["condition_id"], "asset_id": trade["asset_id"],
                       "transaction_hash": trade["transaction_hash"], "observed_fee_log_utc": trade["block_time_utc"],
                       "archive_trade_capture_utc": trade["collector_received_at_utc"], "archived_earlier_book_utc": previous,
                       "archive_time_gap_seconds": age, "book_evidence": status,
                       "full_fee_flow_independently_verified": trade["fee_charged_and_collateral_transfers_verified"]})
    args.output.mkdir()
    data_path = args.output / "fee_book_observation_pairs.json"
    data_path.write_text(json.dumps(output, indent=2, allow_nan=False) + "\n")
    result = {"state": "dated_fee_and_depth_observations_reconciled", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__).read_bytes()),
              "input_files_sha256": bindings, "files_sha256": {data_path.name: digest(data_path.read_bytes())},
              "sample_rows": len(output), "status_counts": dict(Counter(row["book_evidence"] for row in output)),
              "artificial_checks": checks, "same_witness_proven": False, "historical_execution_verified": False,
              "settlement_labels_read": False, "orders_simulated": 0, "returns_computed": False,
              "limits": "A prior timestamped direct observation may precede a trade in the merged archive. No uninterrupted state, separate recorder timing, queue or execution eligibility follows from this join."}
    (args.output / "completion.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(result["status_counts"], flush=True)


if __name__ == "__main__":
    main()
