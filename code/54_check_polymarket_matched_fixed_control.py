import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from math import fsum, isclose, isfinite
from pathlib import Path
from statistics import mean, median


LEDGER = "c37253a767cfb60a5984be46539a2db263a35909313e30c310bbb24b4f947c25"
PINS = {
    "observed_completion": "645035d911e6995fb96c0c68a91c5d3c78f0b7073dcc8d578c38cdff5a1febff",
    "shared_completion": "9c40b5834fca23cecfb6744a3d3af2b74e75e6bde0494deba565f8bc55c1f41a",
    "method_receipt": "cb14d27c52820da3f06a7ef1b24e31e9eed125236e65f74c6545a3b6e6f756a6",
    "manifest": "056e038f6691ae44f625141eb8558d394d04ed0f27ed4754909e418ea52e111a",
    "original_runner": "83556d2d903c9866b9e93f7b52ffcbd298f217352949070e644581c1bc661522",
}
COLUMNS = ["seconds_from_cutoff", "trade_count", "total_reported_notional",
           "signed_reported_notional", "event_price_reported_notional_weighted"]
INITIAL = [0.0, 1.0, 0.0]
TOLERANCE = 1e-12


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


def bound_json(path, expected, bindings):
    require(digest(path) == expected, "Input hash mismatch: " + str(path))
    bindings[str(path.resolve())] = expected
    return json.loads(path.read_bytes())


def numeric(value):
    return type(value) in (int, float) and isfinite(value)


def utc(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() == UTC.utcoffset(None), "Expected an explicit UTC time")
    return stamp.astimezone(UTC)


def last_design(case):
    require(set(case) == {"case_id", "observations", "reference_open_seconds_from_cutoff", "strike_usdt",
                          "window_start_seconds_from_cutoff"}, "Unexpected decision case fields")
    start = case["window_start_seconds_from_cutoff"]
    require(numeric(start) and start < 0 and isinstance(case["observations"], list), "Invalid observation window")
    previous = None
    reported_fills = 0
    latest = None
    for observation in case["observations"]:
        require(isinstance(observation, list) and len(observation) == 5, "Unexpected observation layout")
        offset, count, total, signed, price = observation
        require(all(numeric(value) for value in (offset, total, signed, price))
                and start <= offset < 0 and (previous is None or offset > previous)
                and type(count) is int and count > 0 and total > 0
                and abs(signed) <= total + 1e-9 and 0 <= price <= 1, "Invalid pre-cutoff price/flow observation")
        imbalance = max(-1.0, min(1.0, signed / total))
        latest = {"features": [1.0, price, imbalance], "seconds_from_cutoff": offset}
        previous = offset
        reported_fills += count
    return latest, len(case["observations"]), reported_fills


def dot(design, coefficients):
    require(len(design) == len(coefficients) == 3 and all(numeric(value) for value in design + coefficients),
            "Expected three finite features and coefficients")
    return fsum(feature * coefficient for feature, coefficient in zip(design, coefficients))


def check_case(case, diagnostic, arm_row, entry, created_at):
    group, condition = entry["event_group"], entry["case_to_condition"][case["case_id"]]
    cutoff = utc(entry["decision_time_utc"])
    require((diagnostic["event_group"], diagnostic["condition_id"], diagnostic["case_id"])
            == (group, condition, case["case_id"]), "Diagnostic identity differs")
    require(arm_row["event_group"] == group and arm_row["condition_id"] == condition
            and utc(arm_row["decision_time_utc"]) == cutoff and arm_row["input_ledger_id"] == LEDGER
            and arm_row["arm"] == "quant" and arm_row["method_id"] == "kalman_observed_yes_quote_proxy"
            and arm_row["method_version"] == "development_v1" and arm_row["action"] is None,
            "Saved online arm identity differs")
    require(diagnostic["status"] == arm_row["status"] and diagnostic["reason_code"] == arm_row["reason_code"]
            and diagnostic["probability"] == arm_row["probability"]
            and diagnostic["issue_utc"] == arm_row["issued_at_utc"], "Diagnostic and saved output differ")
    utc(diagnostic["issue_utc"])
    latest, observations, fills = last_design(case)
    require(observations == diagnostic["observed_seconds"] and fills == diagnostic["reported_fills"],
            "Packet counts differ from diagnostics")
    row = {"event_group": group, "event_date_et": entry["event_date_et"], "case_id": case["case_id"],
           "condition_id": condition, "historical_input_cutoff_utc": cutoff.isoformat(),
           "input_packet_sha256": entry["file_sha256"], "source_diagnostic_sha256": sha256(canonical(diagnostic)).hexdigest(),
           "original_online_issued_at_utc": diagnostic["issue_utc"], "fixed_control_derived_at_utc": created_at,
           "status": diagnostic["status"], "reason_code": diagnostic["reason_code"],
           "observed_seconds": observations, "reported_fills": fills, "recorded_online_updates": diagnostic["updates"],
           "last_observation_seconds_from_cutoff": None, "same_last_design": None,
           "fixed_raw_score": None, "recorded_online_raw_score": None, "recorded_online_clipped_proxy": None,
           "online_dot_product_reconstructed": None, "online_dot_product_absolute_difference": None,
           "online_minus_fixed_raw": None, "absolute_raw_shift": None}
    if latest is None:
        require(diagnostic["status"] == "abstained" and diagnostic["reason_code"] == "no_own_pre_cutoff_observations"
                and diagnostic["probability"] is None and diagnostic["updates"] == 0
                and diagnostic["clipped"] is False, "An empty case must remain explicitly abstained")
        return row
    require(diagnostic["status"] == "valid" and diagnostic["reason_code"] is None
            and diagnostic["updates"] == observations - 1, "Observed case status or update count differs")
    design = latest["features"]
    fixed = dot(design, INITIAL)
    require(fixed == design[1] == diagnostic["last_observed_yes_price"] == diagnostic["input_price_persistence_proxy"]
            and latest["seconds_from_cutoff"] == diagnostic["last_observation_seconds_from_cutoff"],
            "Saved persistence or observation clock differs from the exact last input")
    beta = diagnostic["coefficient_state"]
    require(isinstance(beta, list), "Missing saved coefficient vector")
    reconstructed = dot(design, beta)
    recorded = diagnostic["raw_estimate"]
    require(numeric(recorded) and isclose(reconstructed, recorded, rel_tol=TOLERANCE, abs_tol=TOLERANCE),
            "Saved online score does not match its saved coefficients and exact last design")
    clipped = max(0.0, min(1.0, recorded))
    require(clipped == diagnostic["probability"] and diagnostic["clipped"] == (recorded != clipped),
            "Recorded score clipping differs")
    if observations == 1:
        require(beta == INITIAL and recorded == fixed, "Single-observation case must retain the initial state")
    shift = recorded - fixed
    row.update({"last_observation_seconds_from_cutoff": latest["seconds_from_cutoff"], "same_last_design": design,
                "fixed_raw_score": fixed, "recorded_online_raw_score": recorded,
                "recorded_online_clipped_proxy": clipped, "online_dot_product_reconstructed": reconstructed,
                "online_dot_product_absolute_difference": abs(reconstructed - recorded),
                "online_minus_fixed_raw": shift, "absolute_raw_shift": abs(shift)})
    return row


def distribution(values):
    return None if not values else {"count": len(values), "minimum": min(values), "median": median(values),
                                   "mean": mean(values), "maximum": max(values)}


def describe(rows):
    valid = [row for row in rows if row["status"] == "valid"]
    return {"cases": len(rows), "status_counts": dict(Counter(row["status"] for row in rows)),
            "fixed_raw_score": distribution([row["fixed_raw_score"] for row in valid]),
            "recorded_online_raw_score": distribution([row["recorded_online_raw_score"] for row in valid]),
            "signed_raw_shift": distribution([row["online_minus_fixed_raw"] for row in valid]),
            "absolute_raw_shift": distribution([row["absolute_raw_shift"] for row in valid]),
            "exact_float_shift_sign_counts": {"negative": sum(row["online_minus_fixed_raw"] < 0 for row in valid),
                                               "zero": sum(row["online_minus_fixed_raw"] == 0 for row in valid),
                                               "positive": sum(row["online_minus_fixed_raw"] > 0 for row in valid)},
            "maximum_dot_product_absolute_difference": max((row["online_dot_product_absolute_difference"] for row in valid), default=None)}


def artificial_checks():
    case = {"case_id": "case_001", "observations": [[-17, 1, 20.0, 5.0, 0.4], [-3, 2, 20.0, -5.0, 0.8]],
            "reference_open_seconds_from_cutoff": 60.0, "strike_usdt": "100", "window_start_seconds_from_cutoff": -60}
    latest, observations, fills = last_design(case)
    require(latest["features"] == [1.0, 0.8, -0.25] and observations == 2 and fills == 3, "Last design fixture failed")
    require(dot(latest["features"], INITIAL) == 0.8, "Fixed-state algebra fixture failed")
    require(isclose(dot([1.0, 0.4, 0.25], [0.05, 0.8, 0.2]), 0.42, abs_tol=1e-15), "Online dot fixture failed")
    require(last_design({**case, "observations": []}) == (None, 0, 0), "Missing input was converted to zero")
    failures = 0
    for data in ([case["observations"][1], case["observations"][0]], [[0, 1, 20.0, 5.0, 0.4]],
                 [[-1, 1, 20.0, 30.0, 0.4]]):
        try:
            last_design({**case, "observations": data})
        except ValueError:
            failures += 1
    require(failures == 3, "Invalid observation chronology or flow was accepted")
    return {"evidence_class": "artificial_algebra_and_input_checks", "checks_passed": 7,
            "checks": ["use_last_observation_design", "fixed_state_equals_last_price", "independent_saved_state_dot_algebra",
                       "empty_input_remains_missing", "reject_reversed_time", "reject_at_cutoff_input", "reject_excess_signed_flow"],
            "outcome_metrics": False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(not args.output.exists(), "Use a new output directory; earlier evidence must not be overwritten")
    project = args.project.resolve()
    evidence = project / "evidence/restart_20261009"
    shared = evidence / "polymarket_shared_benchmark_inputs_20261125"
    kalman = project / "work/polymarket_observed_development_20261126/kalman"
    bindings = {}
    observed = bound_json(evidence / "polymarket_observed_development_20261126/completion.json", PINS["observed_completion"], bindings)
    receipt = bound_json(shared / "completion.json", PINS["shared_completion"], bindings)
    method = bound_json(kalman / "method_receipt.json", PINS["method_receipt"], bindings)
    manifest = bound_json(shared / "local_pairing_manifest.json", PINS["manifest"], bindings)
    require(observed["state"] == "paired_real_development_outputs_complete_unscored"
            and observed["settlement_label_files_accessed"] is False and observed["scoring_performed"] is False
            and receipt["outcome_files_read"] is False and manifest["outcome_files_read"] is False
            and method["settlement_labels_read"] is False and method["performance_scores_computed"] is False,
            "Input scope is not the established unscored development output")
    require(all(x["input_ledger_id"] == LEDGER for x in (observed, receipt, method, manifest))
            and receipt["files_sha256"]["local_pairing_manifest.json"] == PINS["manifest"] == method["paired_input_manifest_sha256"]
            and method["code_sha256"] == PINS["original_runner"] and method["state"]["initial_coefficients"] == INITIAL,
            "Method, initial state or common input binding differs")
    original_runner = Path(__file__).with_name("39_run_polymarket_kalman_development.py")
    require(digest(original_runner) == PINS["original_runner"], "Original method source changed")
    bindings[str(original_runner.resolve())] = PINS["original_runner"]
    for name in ("method_receipt.json", "arm_bundle.json", "case_diagnostics.jsonl"):
        relative = "work/polymarket_observed_development_20261126/kalman/" + name
        require(digest(kalman / name) == observed["files_sha256"][relative], "Observed-output receipt binding differs")
    bundle = bound_json(kalman / "arm_bundle.json", method["files_sha256"]["arm_bundle.json"], bindings)
    diagnostic_path = kalman / "case_diagnostics.jsonl"
    require(digest(diagnostic_path) == method["files_sha256"][diagnostic_path.name], "Diagnostic hash differs")
    bindings[str(diagnostic_path.resolve())] = method["files_sha256"][diagnostic_path.name]
    diagnostics = [json.loads(line) for line in diagnostic_path.read_text().splitlines()]
    diagnostic_by_key = {(row["event_group"], row["condition_id"], row["case_id"]): row for row in diagnostics}
    require(len(diagnostics) == len(diagnostic_by_key) == 154 and len(manifest["events"]) == len(bundle["events"]) == 14
            and bundle["input_ledger_id"] == LEDGER and bundle["arm"] == "quant", "Output scope differs")
    bundle_events = {event["event_group"]: event for event in bundle["events"]}
    require(len(bundle_events) == 14, "Duplicate bundle event")
    created = datetime.now(UTC).isoformat()
    output_rows, consumed, packet_bindings = [], set(), []
    for index, entry in enumerate(manifest["events"], 1):
        require(entry["file"] == f"event_{index:03d}.json" and entry["cases"] == len(entry["case_to_condition"]) == 11,
                "Manifest event roster changed")
        require(len(set(entry["case_to_condition"].values())) == 11, "Duplicate condition in event")
        relative = "inputs/" + entry["file"]
        require(entry["file_sha256"] == receipt["files_sha256"][relative], "Packet receipts disagree")
        path = shared / relative
        packet = bound_json(path, entry["file_sha256"], bindings)
        require(path.stat().st_size == entry["bytes"] and set(packet) == {"schema", "observation_columns", "cases"}
                and packet["schema"] == "polymarket_v2_common_inputs_v1" and packet["observation_columns"] == COLUMNS
                and [case["case_id"] for case in packet["cases"]] == list(entry["case_to_condition"]),
                "Packet schema, size or ordered cases differ")
        event = bundle_events[entry["event_group"]]
        require(event["input_sha256"] == entry["file_sha256"] and len(event["rows"]) == 11, "Online event packet binding differs")
        arm_by_condition = {row["condition_id"]: row for row in event["rows"]}
        require(set(arm_by_condition) == set(entry["case_to_condition"].values()), "Online condition roster differs")
        event_rows = []
        for case in packet["cases"]:
            condition = entry["case_to_condition"][case["case_id"]]
            key = entry["event_group"], condition, case["case_id"]
            require(key in diagnostic_by_key and key not in consumed, "Missing or repeated diagnostic case")
            event_rows.append(check_case(case, diagnostic_by_key[key], arm_by_condition[condition], entry, created))
            consumed.add(key)
        require(sum(row["observed_seconds"] for row in event_rows) == entry["observations"]
                and sum(row["reported_fills"] for row in event_rows) == entry["archived_fills"]
                and sum(row["status"] == "abstained" for row in event_rows) == entry["zero_observation_cases"],
                "Reconstructed event counts differ")
        output_rows.extend(event_rows)
        packet_bindings.append({"event_group": entry["event_group"], "event_date_et": entry["event_date_et"],
                                "packet_path": str(path.resolve()), "packet_sha256": entry["file_sha256"], "cases": 11})
    require(consumed == set(diagnostic_by_key), "Some saved diagnostics were omitted")
    summary = {"role": "Raw output distributions only; shifts do not measure predictive or trading improvement.",
               "all_cases": describe(output_rows),
               "by_event": [{"event_group": entry["event_group"], "event_date_et": entry["event_date_et"],
                              **describe([row for row in output_rows if row["event_group"] == entry["event_group"]])}
                             for entry in manifest["events"]]}
    checks = artificial_checks()
    args.output.mkdir(parents=True)
    save(args.output / "matched_fixed_control_rows.json", output_rows)
    save(args.output / "raw_output_distribution.json", summary)
    save(args.output / "artificial_checks.json", checks)
    files = {path.name: digest(path) for path in sorted(args.output.iterdir())}
    valid = [row for row in output_rows if row["status"] == "valid"]
    result = {"state": "retrospective_algebraic_fixed_control_checked", "recorded_at_utc": created,
              "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__)),
              "source_files_sha256": bindings, "files_sha256": files, "packet_bindings": packet_bindings,
              "input_ledger_id": LEDGER, "event_groups": 14, "cases": len(output_rows),
              "status_counts": dict(Counter(row["status"] for row in output_rows)),
              "fixed_initial_coefficients": INITIAL, "fixed_control_identity": "unchanged initial coefficient state, hence last own observed Yes trade price",
              "fixed_state_values_checked": len(valid), "saved_online_dot_products_checked": len(valid),
              "dot_comparison_relative_tolerance": TOLERANCE, "dot_comparison_absolute_tolerance": TOLERANCE,
              "original_recorded_online_updates": sum(row["recorded_online_updates"] for row in output_rows),
              "original_updates_reexecuted": 0, "kalman_fits_or_updates_run": 0, "llm_calls": 0,
              "new_market_data_downloaded": False, "network_calls": 0, "outcome_labels_read": False,
              "predictive_performance_metrics_computed": False, "strategy_returns_computed": False,
              "hyperparameters_selected": False, "formal_protocol_frozen": False,
              "student_owned_core_decisions_made": False, "artificial_checks_passed": checks["checks_passed"],
              "limits": ["This control is derived now from already authorized development packets. It was not issued prospectively or alongside the original online run.",
                         "The frozen vector [0,1,0] is the original engineering prior, not an estimated static regression or a selected optimal control.",
                         "The online vector and output are read from recorded diagnostics. The audit checks the final dot product and clipping, not all earlier filter state transitions.",
                         "Both outputs are uncalibrated next-observed-price proxies; neither is established as a settlement probability or an executable trading signal.",
                         "Positive or negative raw shifts describe changed outputs, not accuracy, profitability, or model improvement. No targets or settlements were opened.",
                         "The existing 19 empty-history abstentions are retained. No new stale-data rule, outcome link, action mapping or fee policy is introduced.",
                         "Input event times are historical archive times; original issue times are November offline times. Actual historical research receipt, common execution readiness and fills remain unverified."]}
    save(args.output / "completion.json", result)
    require(all(digest(args.output / name) == expected for name, expected in files.items()), "Output hash changed")
    require(all(digest(Path(path)) == expected for path, expected in bindings.items()), "Input hash changed")
    require(digest(Path(__file__)) == result["runner_sha256"], "Runner changed")
    print(json.dumps({"state": result["state"], "event_groups": 14, "cases": len(output_rows),
                      "status_counts": result["status_counts"], "fixed_state_values_checked": len(valid),
                      "saved_online_dot_products_checked": len(valid), "artificial_checks_passed": checks["checks_passed"],
                      "raw_distribution": summary["all_cases"], "artifact_hashes_verified": True}, sort_keys=True))


if __name__ == "__main__":
    main()
