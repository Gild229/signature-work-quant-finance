import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re


WINDOWS = (300, 420, 600, 900)
PRIOR_DATES = {"2026-04-30", "2026-05-06", "2026-05-12"}
LEDGER = "c37253a767cfb60a5984be46539a2db263a35909313e30c310bbb24b4f947c25"
PINS = {
    "shared_completion": "9c40b5834fca23cecfb6744a3d3af2b74e75e6bde0494deba565f8bc55c1f41a",
    "manifest": "056e038f6691ae44f625141eb8558d394d04ed0f27ed4754909e418ea52e111a",
    "agent_completion": "e9fdcff6e3b86d9be03a76651271110a1968814024784b2632652bf51b84c67a",
    "agent_method": "79d27c8918f5fb92efb6a5d4ed75e4641837e6581f9662f36bae3a071287cae2",
    "runtime_identity": "389a840e21719c6e72f8758c79cd03ef462e7c40b4600685d3d53791d7307507",
    "pre_quotes": "3f5426924378a9e06c7cf82c0a2ff5ab8825db89c03bc01334b1a43cbec8ee96",
    "post_three": "c504d8fa6af30997d818e7169900671aa10ffb4b1db815402d6ee808d902a0c7",
}


def require(value, message):
    if not value:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def valid_sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def read(path, bindings, expected=None):
    actual = digest(path)
    require(expected is None or actual == expected, "Source hash mismatch: " + str(path))
    bindings[str(path.resolve())] = actual
    return json.loads(path.read_bytes())


def save(path, value):
    with path.open("xb") as handle:
        handle.write(canonical(value) + b"\n")


def utc(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() == timedelta(0), "Expected an explicit UTC timestamp")
    return stamp.astimezone(UTC)


def bound_data(root, filename, expected, bindings):
    receipt = read(root / "completion.json", bindings)
    require(receipt["files_sha256"][filename] == expected, "Data hash differs from its completion record")
    return read(root / filename, bindings, expected)


def within(elapsed, horizon):
    require(type(elapsed) in (int, float) and isfinite(elapsed) and elapsed >= 0,
            "Invalid local benchmark duration")
    return elapsed < horizon


def check_event_identity(row, entry, date_key, cutoff_key):
    require(row[date_key] == entry["event_date_et"] and row["event_group"] == entry["event_group"]
            and utc(row[cutoff_key]) == utc(entry["decision_time_utc"])
            and row["roster_conditions"] == entry["cases"] == 11, "Archive event identity differs from manifest")


def known_post(observation, entry, status, source_role):
    snapshots = observation["snapshots"]
    conditions = set(entry["case_to_condition"].values())
    offsets = []
    for snapshot in snapshots:
        received, venue = (snapshot[key] for key in ("collector_received_ms_after_cutoff", "venue_event_ms_after_cutoff"))
        require(snapshot["condition_id"] in conditions and str(snapshot["asset_id"]).isdecimal()
                and type(received) is int and type(venue) is int and 0 <= venue <= received < 900000,
                "Snapshot identity or relative archive clock differs")
        offsets.append({"condition_id": snapshot["condition_id"], "asset_id": snapshot["asset_id"],
                        "archive_collector_offset_ms": received, "archive_venue_offset_ms": venue})
    windows = {row["window_seconds_exclusive"]: row for row in observation["by_window"]}
    require(len(windows) == len(observation["by_window"]) and set(WINDOWS).issubset(windows), "Missing or repeated source window")
    counts = {}
    for horizon in WINDOWS:
        eligible = [row for row in offsets if row["archive_collector_offset_ms"] < horizon * 1000]
        source = windows[horizon]
        require(source["qualifying_direct_snapshots"] == len(eligible)
                and source["condition_token_pairs"] == len({(row["condition_id"], row["asset_id"]) for row in eligible})
                and source["conditions_any_token"] == len({row["condition_id"] for row in eligible}),
                "Source window counts disagree with the saved snapshot clocks")
        counts[str(horizon)] = {"qualifying_direct_snapshot_records": len(eligible),
                               "distinct_raw_condition_token_pairs": source["condition_token_pairs"],
                               "conditions_with_any_raw_token_snapshot": source["conditions_any_token"]}
    return {"query_status": status, "source_role": source_role, "observed_window_seconds_exclusive": 900,
            "snapshot_clock_offsets": offsets, "window_counts": counts,
            "continuous_book_state_verified": False, "outcome_token_semantics_verified_by_this_join": False,
            "reason": None}


def unknown_post(status, reason=None):
    return {"query_status": status, "source_role": None, "observed_window_seconds_exclusive": None,
            "snapshot_clock_offsets": None, "window_counts": {str(horizon): None for horizon in WINDOWS},
            "continuous_book_state_verified": None, "outcome_token_semantics_verified_by_this_join": False,
            "reason": reason}


def runtime_event(entry, embedded, method, agent, bundle_event, shared, shared_receipt, bindings):
    stem = Path(entry["file"]).stem
    event_root = agent / "events" / stem
    receipt = read(event_root / "receipt.json", bindings)
    require(canonical(receipt) == canonical(embedded) and receipt["event"] == entry["file"]
            and receipt["input_sha256"] == entry["file_sha256"]
            and receipt["method_version"] == method["method_version"], "Runtime receipt is not bound to this event")
    require(receipt["attempt"].startswith("events/" + stem + "/attempts/"), "Unexpected attempt location")
    attempt = (agent / receipt["attempt"]).resolve()
    require(attempt.is_relative_to(event_root.resolve()), "Attempt escaped its event directory")
    request = read(attempt / "request.json", bindings)
    require(sha256(canonical(request)).hexdigest() == receipt["request_body_sha256"], "Request signature differs")
    started = read(attempt / "started.json", bindings)
    require(started["started_at_utc"] == receipt["started_at_utc"]
            and started["input_sha256"] == entry["file_sha256"]
            and started["method_version"] == method["method_version"]
            and started["prompt_tokens"] == receipt["prompt_tokens"]
            and valid_sha(started["formatted_prompt_sha256"]) and valid_sha(started["token_ids_sha256"]),
            "Started record differs from its bound runtime receipt")
    packet_path = shared / "inputs" / entry["file"]
    require(entry["file_sha256"] == shared_receipt["files_sha256"]["inputs/" + entry["file"]], "Packet bindings disagree")
    packet = read(packet_path, bindings, entry["file_sha256"])
    require(packet_path.stat().st_size == entry["bytes"] and packet["schema"] == "polymarket_v2_common_inputs_v1"
            and [case["case_id"] for case in packet["cases"]] == list(entry["case_to_condition"]), "Exact packet identity differs")
    require(request["messages"] == [{"role": "system", "content": method["system_prompt"]},
                                    {"role": "user", "content": packet_path.read_text()}]
            and all(request[key] == method[key] for key in ("seed", "temperature", "max_tokens")),
            "Request did not contain the pinned method and exact shared packet")
    raw_response = read(attempt / "raw_response.json", bindings, receipt["raw_response_sha256"])
    require(raw_response["id"] == receipt["server_response_id"]
            and raw_response["usage"]["prompt_tokens"] == receipt["prompt_tokens"]
            and len(raw_response["choices"]) == 1 and raw_response["choices"][0]["finish_reason"] == "stop"
            and raw_response.get("timings") == receipt["timings"] and receipt["error"] is None,
            "Raw runtime response does not corroborate its completed request")
    output = read(event_root / "event_output.json", bindings, receipt["event_output_sha256"])
    require(canonical(output) == canonical(bundle_event) and output["event_group"] == entry["event_group"]
            and output["input_sha256"] == entry["file_sha256"] and len(output["rows"]) == entry["cases"]
            and {row["condition_id"] for row in output["rows"]} == set(entry["case_to_condition"].values()),
            "Saved output identity differs from event bundle")
    require(dict(Counter(row["status"] for row in output["rows"])) == receipt["status_counts"], "Output status counts differ")
    for row in output["rows"]:
        require(row["event_group"] == entry["event_group"] and row["input_ledger_id"] == LEDGER
                and utc(row["decision_time_utc"]) == utc(entry["decision_time_utc"])
                and row["issued_at_utc"] == receipt["finished_at_utc"]
                and row["method_version"] == method["method_version"], "Output clock or method differs")
    start, finish = utc(receipt["started_at_utc"]), utc(receipt["finished_at_utc"])
    require(start < finish, "Local benchmark time did not advance")
    elapsed = receipt["elapsed_seconds"]
    within(elapsed, 900)
    reference_offsets = sorted({case["reference_open_seconds_from_cutoff"] for case in packet["cases"]})
    require(all(type(value) in (int, float) and isfinite(value) and value > 0 for value in reference_offsets),
            "Unexpected known reference-open timing")
    return {"local_started_at_utc": start.isoformat(), "local_finished_at_utc": finish.isoformat(),
            "local_request_elapsed_seconds": elapsed, "local_wall_interval_seconds": (finish - start).total_seconds(),
            "wall_minus_monotonic_elapsed_seconds": (finish - start).total_seconds() - elapsed,
            "request_completed_below_seconds": {str(horizon): within(elapsed, horizon) for horizon in WINDOWS},
            "recorded_output_status_counts": receipt["status_counts"], "prompt_tokens": receipt["prompt_tokens"],
            "runtime_prompt_processing_ms": (receipt.get("timings") or {}).get("prompt_ms"),
            "runtime_generation_ms": (receipt.get("timings") or {}).get("predicted_ms"),
            "method_version": method["method_version"], "is_historical_order_arrival": False,
            "includes_full_process_start_and_prompt_preparation": False,
            "recorded_formatted_prompt_sha256": started["formatted_prompt_sha256"],
            "recorded_token_ids_sha256": started["token_ids_sha256"],
            "formatted_prompt_or_tokenization_reexecuted": False}, reference_offsets


def artificial_checks():
    require(within(299.9, 300) and not within(300, 300), "Exclusive duration window failed")
    unknown = unknown_post("archive_access_failed", "synthetic failure")
    require(all(value is None for value in unknown["window_counts"].values()), "Unknown archive became zero coverage")
    entry = {"event_group": "synthetic", "event_date_et": "2000-01-01", "decision_time_utc": "2000-01-01T10:00:00+00:00",
             "cases": 11, "case_to_condition": {"case_001": "c"}}
    record = {"date_et": "2000-01-01", "event_group": "synthetic", "cutoff_utc": entry["decision_time_utc"], "roster_conditions": 11}
    check_event_identity(record, entry, "date_et", "cutoff_utc")
    windows = [{"window_seconds_exclusive": value, "qualifying_direct_snapshots": int(value > 300),
                "condition_token_pairs": int(value > 300), "conditions_any_token": int(value > 300)} for value in WINDOWS]
    observation = {"snapshots": [{"condition_id": "c", "asset_id": "123", "collector_received_ms_after_cutoff": 300000,
                                 "venue_event_ms_after_cutoff": 299999}], "by_window": windows}
    result = known_post(observation, entry, "bounded_window_read", "artificial")
    require(result["window_counts"]["300"]["qualifying_direct_snapshot_records"] == 0
            and result["window_counts"]["420"]["qualifying_direct_snapshot_records"] == 1, "Archive boundary tie failed")
    failures = 0
    try:
        check_event_identity({**record, "event_group": "other"}, entry, "date_et", "cutoff_utc")
    except ValueError:
        failures += 1
    try:
        known_post({**observation, "snapshots": [{**observation["snapshots"][0], "venue_event_ms_after_cutoff": 300001}]},
                   entry, "bounded_window_read", "artificial")
    except ValueError:
        failures += 1
    require(failures == 2, "Bad identity or inverse archive clocks were accepted")
    return {"evidence_class": "artificial_metadata_join_checks", "checks_passed": 6,
            "checks": ["exclusive_compute_budget", "retain_unknown_archive_as_null", "exact_event_identity",
                       "exclusive_archive_checkpoint", "reject_event_mismatch", "reject_inverse_archive_clocks"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--remaining-window-receipt", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(not args.output.exists(), "Use a new output directory")
    project = args.project.resolve()
    root = project / "evidence/restart_20261009"
    shared = root / "polymarket_shared_benchmark_inputs_20261125"
    agent = project / "work/polymarket_observed_development_20261126/agent"
    bindings = {}
    shared_receipt = read(shared / "completion.json", bindings, PINS["shared_completion"])
    manifest = read(shared / "local_pairing_manifest.json", bindings, PINS["manifest"])
    require(shared_receipt["files_sha256"]["local_pairing_manifest.json"] == PINS["manifest"]
            and manifest["input_ledger_id"] == shared_receipt["input_ledger_id"] == LEDGER
            and manifest["outcome_files_read"] is False and manifest["evaluation_split_selected"] is False, "Shared scope differs")
    entries = {entry["event_date_et"]: entry for entry in manifest["events"]}
    require(len(entries) == len(manifest["events"]) == 14
            and len({entry["event_group"] for entry in entries.values()}) == 14
            and len({condition for entry in entries.values() for condition in entry["case_to_condition"].values()}) == 154,
            "Expected the original 14-event, 154-condition development cohort")
    for index, entry in enumerate(manifest["events"], 1):
        require(entry["file"] == f"event_{index:03d}.json" and entry["cases"] == len(entry["case_to_condition"]) == 11
                and len(set(entry["case_to_condition"].values())) == 11
                and utc(entry["decision_time_utc"]) == utc(entry["event_date_et"] + "T10:00:00+00:00"), "Event identity changed")
    agent_receipt = read(agent / "completion.json", bindings, PINS["agent_completion"])
    method = read(agent / "method_receipt.json", bindings, PINS["agent_method"])
    runtime = read(agent / "runtime_build_identity.json", bindings, PINS["runtime_identity"])
    require(sha256(canonical({key: value for key, value in method.items() if key != "method_version"})).hexdigest()
            == method["method_version"] == agent_receipt["method_version"]
            and runtime["runtime_binary_sha256"] == method["server_sha256"] and runtime["backend_configured"] == method["backend"],
            "Recorded method digest or runtime identity differs")
    require(agent_receipt["state"] == "complete" and agent_receipt["event_groups"] == 14
            and agent_receipt["settlement_outcomes_read"] is False and agent_receipt["scoring_performed"] is False
            and agent_receipt["input_ledger_id"] == method["input_ledger_id"] == LEDGER, "Runtime scope differs")
    bundle = read(agent / "arm_bundle.json", bindings, agent_receipt["bundle_sha256"])
    bundle_events = {event["event_group"]: event for event in bundle["events"]}
    runtime_receipts = {item["event"]: item for item in agent_receipt["event_receipts"]}
    require(len(bundle_events) == len(bundle["events"]) == len(runtime_receipts) == len(agent_receipt["event_receipts"]) == 14
            and set(bundle_events) == {entry["event_group"] for entry in entries.values()}
            and set(runtime_receipts) == {entry["file"] for entry in entries.values()}, "Runtime event roster differs")
    pre = bound_data(root / "polymarket_execution_quote_audit_20261125", "development_quote_coverage.json", PINS["pre_quotes"], bindings)
    post = bound_data(root / "polymarket_net_return_execution_audit_20261126", "post_cutoff_depth_15min.json", PINS["post_three"], bindings)
    require(pre["development_only"] is True and not pre["failures"] and post["horizon_seconds"] == 900
            and post["settlement_labels_read"] is False, "Prior archive scope differs")
    pre_rows = {row["event_date_et"]: row for row in pre["observations"]}
    post_rows = {row["date_et"]: row for row in post["events"]}
    require(set(pre_rows) == set(post_rows) == PRIOR_DATES and len(pre["observations"]) == len(post["events"]) == 3,
            "Expected exactly the prior three quote/depth windows")
    archive = {}
    for day, row in post_rows.items():
        entry = entries[day]
        check_event_identity(row, entry, "date_et", "cutoff_utc")
        require(utc(row["collector_window_end_exclusive_utc"]) == utc(entry["decision_time_utc"]) + timedelta(seconds=900),
                "Prior post-cutoff window endpoint differs")
        archive[day] = known_post(row, entry, "bounded_window_read", "prior_three_window_audit")
    remaining_receipt = None
    if args.remaining_window_receipt:
        remaining_receipt = args.remaining_window_receipt.resolve()
        completion = read(remaining_receipt, bindings)
        require(completion["state"] == "remaining_development_post_cutoff_archive_windows_audited"
                and completion["settlement_labels_read"] is False and completion["method_outputs_read"] is False
                and completion["returns_calculated"] is False, "Unexpected added archive receipt scope")
        for path, expected in completion["input_files_sha256"].items():
            resolved = str(Path(path).resolve())
            require(resolved in bindings and bindings[resolved] == expected, "Added archive input lineage differs")
        require(len(completion["input_files_sha256"]) == 4, "Unexpected added archive input dependencies")
        runner = Path(completion["runner"])
        require(runner.name == "55_audit_polymarket_remaining_development_books.py" and digest(runner) == completion["runner_sha256"],
                "Added archive runner differs")
        bindings[str(runner.resolve())] = completion["runner_sha256"]
        ledger = read(remaining_receipt.parent / "post_cutoff_remaining_windows.json", bindings,
                      completion["files_sha256"]["post_cutoff_remaining_windows.json"])
        require(len(ledger) == 11 and {row["date_et"] for row in ledger} == set(entries) - PRIOR_DATES,
                "Added archive roster is not exactly the remaining development dates")
        for row in ledger:
            day = row["date_et"]
            check_event_identity(row, entries[day], "date_et", "cutoff_utc")
            require(utc(row["end_utc_exclusive"]) == utc(entries[day]["decision_time_utc"]) + timedelta(seconds=900),
                    "Added archive window endpoint differs")
            if row["status"] == "bounded_window_read":
                archive[day] = known_post(row["observation"], entries[day], row["status"], "remaining_development_window_audit")
            else:
                require(row["status"] in {"archive_access_failed", "not_attempted_after_access_limit"}
                        and row["observation"] is None, "Unknown access status must not contain measured coverage")
                archive[day] = unknown_post(row["status"], row.get("reason"))
        require(dict(Counter(row["status"] for row in ledger)) == completion["status_counts"]
                and sum(row["status"] == "bounded_window_read" for row in ledger) == completion["windows_read"]
                and completion["windows_read"] + completion["windows_unknown"] == completion["windows_requested"] == 11,
                "Added archive completion counts differ")
    rows = []
    for day, entry in sorted(entries.items()):
        benchmark, references = runtime_event(entry, runtime_receipts[entry["file"]], method, agent,
                                              bundle_events[entry["event_group"]], shared, shared_receipt, bindings)
        pre_view = {"query_status": "not_assessed", "full_snapshot_token_pairs_observed": None,
                    "latest_two_sided_price_change_quote_pairs": None, "receive_window_start_utc": None}
        if day in pre_rows:
            prior = pre_rows[day]
            check_event_identity(prior, entry, "event_date_et", "candidate_cutoff_utc")
            require(utc(prior["receive_window_start_utc"]) == utc(entry["decision_time_utc"]) - timedelta(hours=1),
                    "Prior receive window start differs")
            require({row["condition_id"] for row in prior["assets"]} == set(entry["case_to_condition"].values()),
                    "Pre-cutoff condition roster differs")
            pre_view = {"query_status": "bounded_pre_cutoff_quote_read",
                        "full_snapshot_token_pairs_observed": prior["pairs_with_directly_observed_two_sided_snapshot"],
                        "latest_two_sided_price_change_quote_pairs": prior["pairs_with_latest_two_sided_price_change_quote"],
                        "receive_window_start_utc": prior["receive_window_start_utc"]}
        rows.append({"event_date_et": day, "event_group": entry["event_group"], "cases": 11,
                     "historical_input_cutoff_utc": entry["decision_time_utc"], "input_packet_sha256": entry["file_sha256"],
                     "known_reference_candle_open_offsets_seconds": references, "local_agent_benchmark": benchmark,
                     "historical_pre_cutoff_archive": pre_view,
                     "historical_post_cutoff_archive": archive.get(day, unknown_post("not_assessed")),
                     "formal_execution_eligibility": None, "common_arrival_rule_selected": False,
                     "strategy_fill_or_return_inference": False})
    summaries = []
    for horizon in WINDOWS:
        known = [row for row in rows if row["historical_post_cutoff_archive"]["window_counts"][str(horizon)] is not None]
        summaries.append({"window_seconds_exclusive": horizon, "window_minutes": horizon // 60,
                          "local_agent_requests_completed_within_duration": sum(row["local_agent_benchmark"]["request_completed_below_seconds"][str(horizon)] for row in rows),
                          "local_agent_requests_total": 14, "archive_event_windows_known": len(known),
                          "archive_event_windows_unknown": 14 - len(known),
                          "archive_events_with_qualifying_snapshot_records": sum(row["historical_post_cutoff_archive"]["window_counts"][str(horizon)]["qualifying_direct_snapshot_records"] > 0 for row in known),
                          "archive_qualifying_snapshot_records": sum(row["historical_post_cutoff_archive"]["window_counts"][str(horizon)]["qualifying_direct_snapshot_records"] for row in known),
                          "is_joint_execution_eligibility": False})
    checks = artificial_checks()
    args.output.mkdir(parents=True)
    save(args.output / "event_compute_archive_rows.json", rows)
    save(args.output / "window_diagnostics.json", summaries)
    save(args.output / "artificial_checks.json", checks)
    files = {path.name: digest(path) for path in sorted(args.output.iterdir())}
    result = {"state": "label_free_compute_archive_clock_diagnostic_complete", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__)), "source_files_sha256": bindings,
              "files_sha256": files, "remaining_window_receipt": str(remaining_receipt) if remaining_receipt else None,
              "mode": "with_remaining_archive_receipt" if remaining_receipt else "prior_three_windows_only",
              "event_groups": 14, "cases": 154, "runtime_event_receipts_checked": 14,
              "archive_status_counts": dict(Counter(row["historical_post_cutoff_archive"]["query_status"] for row in rows)),
              "method_version": method["method_version"], "recorded_runtime_identity": runtime,
              "artificial_checks_passed": checks["checks_passed"], "network_calls": 0, "model_calls": 0,
              "settlement_labels_read": False, "returns_computed": False, "orders_simulated": 0,
              "chosen_arrival_policy": None, "formal_protocol_frozen": False,
              "limits": ["Historical venue/collector offsets and November local request durations are separate observations; no historical order arrival is inferred or timestamp synthesized.",
                         "Local request elapsed time excludes full server startup and prompt preparation. Wall-clock and monotonic differences are reported rather than treated as a synchronized clock proof.",
                         "Each runtime request, raw response and event output is hash-bound to the pinned completion and shared packet. Recorded prompt/token hashes are not re-tokenized or independently signed timestamps.",
                         "Archive failures and unassessed dates retain null counts. Zero snapshots means none in the successfully queried scoped archive records, not zero market liquidity.",
                         "Book summaries do not certify continuous state, historical researcher receipt, a shared execution window, future fills or independently authenticated outcome-token mappings on added dates.",
                         "The five/seven/ten/fifteen-minute bins are diagnostic checkpoints inherited from the existing archive audit; none is selected as the trading policy.",
                         "Reference offsets describe the known candle open, not its close, settlement or outcome availability. Method abstention is reported independently of archive availability."]}
    save(args.output / "completion.json", result)
    require(all(digest(args.output / name) == expected for name, expected in files.items()), "Output hashes changed")
    require(all(digest(Path(path)) == expected for path, expected in bindings.items()), "Input hashes changed")
    require(digest(Path(__file__)) == result["runner_sha256"], "Runner changed")
    print(json.dumps({"state": result["state"], "mode": result["mode"], "archive_status_counts": result["archive_status_counts"],
                      "artificial_checks_passed": checks["checks_passed"], "windows": summaries,
                      "artifact_hashes_verified": True}, sort_keys=True))


if __name__ == "__main__":
    main()
