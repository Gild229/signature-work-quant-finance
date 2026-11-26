import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
from zoneinfo import ZoneInfo


HERE = Path(__file__).resolve().parent
INTAKE_PATH = HERE / "47_intake_polymarket_direct_books.py"
INTAKE = runpy.run_path(str(INTAKE_PATH))
utc = INTAKE["utc"]


def read_evidence(root, directory, filename, hashes):
    receipt_path = root / directory / "completion.json"
    input_path = root / directory / filename
    receipt_bytes, input_bytes = receipt_path.read_bytes(), input_path.read_bytes()
    receipt = json.loads(receipt_bytes)
    checksum = sha256(input_bytes).hexdigest()
    listed = receipt.get("files_sha256", {}).get(filename)
    if listed is None:
        listed = receipt.get("output_files_sha256", {}).get(str(input_path.resolve()))
    if listed != checksum:
        raise ValueError(f"Input differs from its completion record: {input_path}")
    hashes[str(receipt_path)] = sha256(receipt_bytes).hexdigest()
    hashes[str(input_path)] = checksum
    return json.loads(input_bytes), receipt, checksum


def observation_before(records, checkpoint):
    if any(utc(row["captured_at_utc"]) == checkpoint for row in records):
        return "capture_time_tie", None
    earlier = [row for row in records if utc(row["captured_at_utc"]) < checkpoint]
    if not earlier:
        return "no_prior_direct_snapshot_in_intake", None
    most_recent = max(utc(row["captured_at_utc"]) for row in earlier)
    latest = [row for row in earlier if utc(row["captured_at_utc"]) == most_recent]
    if len(latest) != 1:
        return "ambiguous_capture_order", None
    return latest[0]["status"], latest[0]


def group_snapshots(rows, tokens, window_by_day):
    grouped, record_ids = defaultdict(list), set()
    for row in rows:
        raw = {key: row[key] for key in INTAKE["RAW_FIELDS"]}
        snapshot = INTAKE["organize_snapshot"](raw, tokens)
        if snapshot != row:
            raise ValueError("The derived snapshot fields no longer match the bound source")
        stamp = utc(snapshot["captured_at_utc"])
        start, end = window_by_day[snapshot["event_date_et"]]
        if not start <= stamp < end:
            raise ValueError("Snapshot outside the bounded intake window")
        identifier = snapshot["source_record_sha256"]
        if identifier in record_ids:
            raise ValueError("Duplicate source record ID in direct book intake")
        record_ids.add(identifier)
        grouped[(snapshot["condition_id"], snapshot["asset_id"])].append(snapshot)
    return grouped


def group_fee_samples(rows, tokens):
    grouped, trade_ids = defaultdict(list), set()
    for row in rows:
        key = (row["condition_id"], row["token_id"])
        identifier = row["raw_archive_id"]
        if (key not in tokens or row["event_date_et"] != tokens[key]["event_date_et"]
                or identifier in trade_ids or type(row["strict_subset"]) is not bool):
            raise ValueError("Fee sample key is unbound, duplicated or invalid")
        trade_ids.add(identifier)
        if row["strict_subset"]:
            grouped[key].append(utc(row["canonical_block_time_utc"]))
    return grouped


def bind_cases(roster, manifest):
    indexed = {row["event_group"]: row for row in manifest["events"]}
    if len(indexed) != len(manifest["events"]) or manifest["evaluation_split_selected"]:
        raise ValueError("Require a unique development packet per event group")
    cases = {}
    for event in roster["events"]:
        group = event["event_slug"]
        packet = indexed[group]
        mapping = {condition: case for case, condition in packet["case_to_condition"].items()}
        if (len(mapping) != len(packet["case_to_condition"]) or len(mapping) != packet["cases"]
                or mapping.keys() != {row["condition_id"] for row in event["conditions"]}
                or packet["event_date_et"] != event["event_date_et"]
                or utc(packet["decision_time_utc"]) != utc(event["candidate_cutoff_utc"])):
            raise ValueError("The contract roster does not match the shared decision packet")
        cases[group] = mapping
    return cases


def build_coverage(roster, snapshots, fee_rows, cases):
    tokens = INTAKE["binding"](roster)
    windows = {event["event_date_et"]: (utc(event["window_start_utc_inclusive"]),
                                         utc(event["window_end_utc_exclusive"])) for event in roster["events"]}
    if len(windows) != len(roster["events"]):
        raise ValueError("Require one bounded roster event per development day")
    books = group_snapshots(snapshots, tokens, windows)
    fees = group_fee_samples(fee_rows, tokens)
    records, event_summaries = [], []
    for event in roster["events"]:
        day = event["event_date_et"]
        start, end = windows[day]
        cutoff = utc(event["candidate_cutoff_utc"])
        plus_five = cutoff + timedelta(minutes=5)
        if not start < cutoff < plus_five < end:
            raise ValueError("Archive coverage checkpoints must lie inside the requested window")
        checkpoints = (("cutoff", cutoff), ("cutoff_plus_five_minutes", plus_five), ("window_end", end))
        conditions = event["conditions"]
        for checkpoint_name, checkpoint in checkpoints:
            start_row = len(records)
            for condition in conditions:
                condition_id = condition["condition_id"]
                for outcome in ("yes", "no"):
                    token_id = condition[outcome + "_asset_id"]
                    key = (condition_id, token_id)
                    token_snapshots = books.get(key, [])
                    status, snapshot = observation_before(token_snapshots, checkpoint)
                    records.append({
                        "event_group": event["event_slug"], "event_date_et": day, "condition_id": condition_id,
                        "case_id": cases[event["event_slug"]][condition_id],
                        "outcome": outcome, "asset_id": token_id, "checkpoint": checkpoint_name,
                        "checkpoint_utc": checkpoint.isoformat(), "direct_book_observation": status,
                        "latest_prior_capture_utc": snapshot["captured_at_utc"] if snapshot else None,
                        "latest_prior_venue_utc": snapshot["venue_at_utc"] if snapshot else None,
                        "latest_prior_record_sha256": snapshot["source_record_sha256"] if snapshot else None,
                        "venue_age_before_checkpoint_seconds": (
                            (checkpoint - utc(snapshot["venue_at_utc"])).total_seconds() if snapshot else None
                        ),
                        "strict_fee_fill_observations_with_prior_block_clock": sum(
                            stamp < checkpoint for stamp in fees.get(key, [])
                        ),
                        "capture_continuity": "unverified", "effective_fee_schedule": "unverified",
                        "execution_eligibility": "not_assessed_no_frozen_arrival_and_rules",
                    })
            batch = records[start_row:]
            counts = Counter(row["direct_book_observation"] for row in batch)
            depth = Counter(row["condition_id"] for row in batch
                            if row["direct_book_observation"] == "displayed_two_sided_depth")
            event_summaries.append({
                "event_group": event["event_slug"], "checkpoint": checkpoint_name,
                "expected_contracts": len(conditions), "expected_tokens": len(batch),
                "direct_book_observation_counts": dict(counts), "contracts_with_either_token_observed": len(depth),
                "contracts_with_both_tokens_observed": sum(count == 2 for count in depth.values()),
                "tokens_with_strict_fee_fill_observations": sum(
                    row["strict_fee_fill_observations_with_prior_block_clock"] > 0 for row in batch
                ),
            })
    overlap = books.keys() & fees.keys()
    return records, {
        "events": event_summaries,
        "roster_tokens": len(tokens), "diagnostic_rows": len(records),
        "tokens_with_direct_snapshots": len(books), "tokens_with_strict_fee_fill_observations": len(fees),
        "contracts_with_strict_fee_fill_observations": len({condition for condition, _ in fees}),
        "tokens_with_both_snapshot_and_strict_fee_fill_evidence": len(overlap),
        "strict_fee_fill_observations_on_overlapping_tokens": sum(len(fees[key]) for key in overlap),
        "tokens_with_verified_continuity_and_effective_fee_schedule": 0,
        "execution_eligibility_assessed": False,
    }


def check_artificial():
    before = "2000-01-01T10:00:01+00:00"
    when = "2000-01-01T10:00:02+00:00"
    after = "2000-01-01T10:00:03+00:00"
    row = {"captured_at_utc": before, "status": "displayed_two_sided_depth"}
    assert observation_before([row], utc(when)) == (row["status"], row)
    assert observation_before([{**row, "captured_at_utc": after}], utc(when))[1] is None
    assert observation_before([{**row, "captured_at_utc": when}, row], utc(when))[0] == "capture_time_tie"
    assert observation_before([row, row], utc(when))[0] == "ambiguous_capture_order"
    empty = {"captured_at_utc": when, "status": "empty_book"}
    assert observation_before([row, empty], utc(after)) == ("empty_book", empty)
    condition = "0x" + "a" * 64
    event = {"event_date_et": "2000-01-01", "event_slug": "artificial",
             "window_start_utc_inclusive": "2000-01-01T09:00:00+00:00",
             "window_end_utc_exclusive": "2000-01-01T10:15:00+00:00",
             "candidate_cutoff_utc": "2000-01-01T10:00:00+00:00",
             "conditions": [{"condition_id": condition, "yes_asset_id": "1", "no_asset_id": "2"}]}
    roster = {"events": [event]}
    tokens = INTAKE["binding"](roster)
    raw = {"condition_id": condition, "asset_id": "2", "record_type": "direct_snapshot",
           "venue_at_utc": before, "captured_at_utc": before, "source_record_sha256": "b" * 64,
           "bids": [["0.4", "10"]], "asks": [["0.5", "10"]]}
    snapshot = INTAKE["organize_snapshot"](raw, tokens)
    fee = {"condition_id": condition, "token_id": "2", "strict_subset": True, "raw_archive_id": "fee-fixture",
           "event_date_et": event["event_date_et"], "canonical_block_time_utc": before}
    packet = {"event_group": event["event_slug"], "event_date_et": event["event_date_et"],
              "decision_time_utc": event["candidate_cutoff_utc"], "cases": 1, "case_to_condition": {"case_001": condition}}
    manifest = {"evaluation_split_selected": False, "events": [packet]}
    cases = bind_cases(roster, manifest)
    records, summary = build_coverage(roster, [snapshot], [fee], cases)
    assert len(records) == 6 and summary["tokens_with_both_snapshot_and_strict_fee_fill_evidence"] == 1
    assert all(r["effective_fee_schedule"] == "unverified" and r["capture_continuity"] == "unverified" for r in records)
    assert all(r["latest_prior_record_sha256"] is None for r in records if r["outcome"] == "yes")
    assert summary["events"][0]["tokens_with_strict_fee_fill_observations"] == 0
    assert summary["events"][1]["contracts_with_both_tokens_observed"] == 0
    assert all(row["case_id"] == "case_001" for row in records)
    try:
        bind_cases(roster, {**manifest, "events": [{**packet, "decision_time_utc": before}]})
    except ValueError as exc:
        assert "shared decision packet" in str(exc)
    else:
        raise AssertionError("Accepted a mismatched decision cutoff")
    outside = {**raw, "captured_at_utc": event["window_end_utc_exclusive"]}
    conflict = INTAKE["organize_snapshot"]({**raw, "asks": [["0.51", "10"]]}, tokens)
    for inputs, costs, reason in (
        ([snapshot, conflict], [], "Duplicate source record"),
        ([INTAKE["organize_snapshot"](outside, tokens)], [], "outside"),
        ([], [{**fee, "token_id": "3"}], "Fee sample key"),
    ):
        try:
            build_coverage(roster, inputs, costs, cases)
        except ValueError as exc:
            assert reason in str(exc)
        else:
            raise AssertionError(f"Did not reject {reason}")
    return ["prior_snapshot", "future_snapshot", "checkpoint_tie", "ambiguous_capture_order", "retain_empty_book",
            "preserve_both_tokens_and_every_checkpoint", "unverified_continuity_and_fees", "no_token_substitution",
            "strict_fee_clock", "one_token_is_not_both", "match_decision_packet_keys_and_cutoff", "duplicate_source_identity",
            "bounded_window", "fee_identity"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    hashes = {}
    roster, roster_receipt, roster_sha = read_evidence(
        args.evidence_root, "polymarket_l2_academic_request_scope_20261126", "rocklabs_request_scope.json", hashes
    )
    intake, intake_receipt, _ = read_evidence(
        args.evidence_root, "polymarket_direct_book_intake_20261126", "book_intake.json", hashes
    )
    fee_rows, fee_receipt, _ = read_evidence(args.evidence_root, "polymarket_fee_regime_samples_20261126",
                                           "fill_classifications_and_comparisons.json", hashes)
    manifest, _, _ = read_evidence(args.evidence_root, "polymarket_shared_benchmark_inputs_20261125",
                                    "local_pairing_manifest.json", hashes)
    if (intake["roster_sha256"] != roster_sha or roster_receipt["formal_protocol_frozen"]
            or intake_receipt["continuous_book_state_verified"] or fee_receipt["fee_schedule_verified"]):
        raise ValueError("Unexpected inputs for the current direct-snapshot-only audit")
    if (intake_receipt["runner_sha256"] != sha256(INTAKE_PATH.read_bytes()).hexdigest()
            or len(intake["snapshots"]) != intake_receipt["full_snapshots_ingested"]
            or len(fee_rows) != fee_receipt["input_fills"]
            or sum(row["strict_subset"] for row in fee_rows) != fee_receipt["strict_subset_fills"]):
        raise ValueError("Input counts or shared intake implementation differ from completion records")
    checks = check_artificial()
    records, summary = build_coverage(roster, intake["snapshots"], fee_rows, bind_cases(roster, manifest))
    if summary["roster_tokens"] != roster_receipt["token_ids"] or len(records) != 3 * roster_receipt["token_ids"]:
        raise ValueError("Coverage ledger did not preserve the bound roster at each checkpoint")
    now = datetime.now(UTC)
    args.output.mkdir()
    for filename, data in (("chronological_coverage.json", records), ("summary.json", summary),
                           ("artificial_checks.json", checks)):
        (args.output / filename).write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    done = {
        "state": "common_development_execution_coverage_checked",
        "recorded_at_utc": now.isoformat(), "recorded_at_shanghai": now.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
        "evidence_class": "three_previously_exposed_development_windows_observation_only",
        "checkpoint_role": "coverage diagnostics at existing window boundaries; no strategy arrival or age policy",
        "runner": str(Path(__file__).resolve()), "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "common_input_ledger_id": manifest["input_ledger_id"],
        "intake_runner_sha256": intake_receipt["runner_sha256"], "input_files_sha256": hashes,
        "files_sha256": {path.name: sha256(path.read_bytes()).hexdigest() for path in args.output.iterdir()},
        "contracts": roster_receipt["conditions"], "tokens": summary["roster_tokens"],
        "diagnostic_rows": len(records), "artificial_checks_passed": len(checks),
        "concurrent_both_token_coverage_proven": False, "continuous_coverage_proven": False,
        "effective_fee_schedule_verified": False, "execution_eligibility_assessed": False,
        "settlement_labels_read": False, "agent_or_kalman_outputs_read": False,
        "simulated_orders": 0, "strategy_returns_calculated": False, "formal_protocol_frozen": False,
    }
    (args.output / "completion.json").write_text(json.dumps(done, indent=2, allow_nan=False) + "\n")
    print(f"{len(records)} diagnostic rows; {len(checks)} artificial checks")


if __name__ == "__main__":
    main()
