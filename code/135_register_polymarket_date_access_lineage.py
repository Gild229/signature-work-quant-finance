import argparse
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
OUTPUT = ROOT / "polymarket_date_access_lineage_20261126"
META_FIELDS = {"event_date_et", "event_slug", "gamma_fetch_status", "event_metadata_issues", "listed_contract_count"}
EARLY_ACCESS = {
    "exact_labels_audited": "whole_development_date_canonical_label_audit_receipt",
    "public_context": "public_result_page_or_excerpt_access_attested_exact_labels_unverified",
    "market_price": "polymarket_price_trade_or_orderbook_access_attested",
    "timestamps": "archive_condition_and_fill_timestamp_projection_attested_without_prices_in_that_scan",
    "metadata": "static_or_rule_metadata_access_attested_without_market_price_access_in_that_receipt",
    "unknown": "metadata_lookup_attempt_attested_roster_and_broader_access_unverified",
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(body):
    return sha256(body).hexdigest()


def canonical(item):
    return (json.dumps(item, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def date_range(first, last):
    start, end = (date.fromisoformat(value) for value in (first, last))
    return [(start + timedelta(days=offset)).isoformat() for offset in range((end - start).days + 1)]


def fields(keep):
    if keep is None:
        return None
    return lambda item: {key: item[key] for key in item.keys() & keep}


def tracked(path, bindings, expected=None):
    raw = path.read_bytes()
    value = sha(raw)
    require(expected is None or value == expected, f"Source hash changed: {path.name}")
    bindings[str(path)] = value
    return raw


def read_receipt(name, bindings, runner=None, runner_key="runner_sha256"):
    path = ROOT / name
    claim = json.loads(tracked(path / "completion.json", bindings))
    if runner:
        tracked(HERE / runner, bindings, claim[runner_key])
    return path, claim


def read_artifact(folder, filename, receipt, bindings, keep=None):
    body = tracked(folder / filename, bindings, receipt["files_sha256"][filename])
    decoder = fields(keep)
    if filename.endswith(".jsonl"):
        return [json.loads(line, object_hook=decoder) for line in body.splitlines()]
    return json.loads(body, object_hook=decoder)


def date_index(rows):
    indexed = {row["event_date_et"]: row for row in rows}
    require(len(indexed) == len(rows), "A versioned date appears more than once")
    return indexed


def load(bindings):
    metadata_dir, metadata_receipt = read_receipt("polymarket_metadata_inventory_20261125", bindings,
                                               "14_inventory_polymarket_event_metadata.py")
    v1 = read_artifact(metadata_dir, "v1-resolved/event_inventory.jsonl", metadata_receipt, bindings, META_FIELDS)
    v2 = read_artifact(metadata_dir, "v2-resolved/event_inventory.jsonl", metadata_receipt, bindings, META_FIELDS)
    require(any("Public web result excerpts" in note and "October 19 and November 20, 2026" in note
                for note in metadata_receipt["limits"]), "The two attested venue result-excerpt dates were not found")
    public_context = {"2026-10-19", "2026-11-20"}
    _, november20 = read_receipt("polymarket_later_v31_coverage_20261126", bindings, "59_audit_polymarket_nov20_v31_books.py")
    require(any("venue results page for this date was exposed" in note for note in november20["limits"]),
            "The exact November 20 results-page exposure citation changed")
    v1_pilot_dir, v1_pilot = read_receipt("polymarket_btc_coverage_expansion_20261125", bindings,
                                        "11_profile_polymarket_btc_coverage.py", "student_runner_sha256")
    v1_labels = read_artifact(v1_pilot_dir, "coverage.json", v1_pilot, bindings, {"event_dates_et", "failures"})
    require(v1_labels["event_dates_et"] == date_range("2026-04-13", "2026-04-26") and not v1_labels["failures"]
            and v1_pilot["observed"]["completed_event_days"] == 14 and v1_pilot["observed"]["contracts"] == 154
            and any("Gamma and Binance labels for all 14 dates and 154 contracts" in row for row in v1_pilot["verification"]),
            "V1 label exposure needs the archived audit receipt for all 14 dates")
    panel, completed_panel = read_receipt("polymarket_v2_development_panel_20261125", bindings,
                                         "20_materialize_polymarket_v2_development.py")
    _, outcomes = read_receipt("polymarket_v2_development_labels_20261125", bindings,
                               "22_audit_polymarket_v2_development_labels.py")
    source_panel = outcomes["verification"]["inputs"]["panel"]
    v2_labels = completed_panel["predeclared_dates_et"]
    require(v2_labels == date_range("2026-04-29", "2026-05-12") and completed_panel["observed"]["event_groups"] == 14
            and outcomes["observed"]["matches_between_binance_rule_and_gamma_resolution"] == 154
            and outcomes["verification"]["event_groups_reconciled"] == 14 and not outcomes["verification"]["failures"]
            and source_panel["sha256"] == completed_panel["files_sha256"]["contracts.jsonl"]
            and source_panel["receipt_sha256"] == bindings[str(panel / "completion.json")],
            "Outcome audit does not exactly bind the known V2 market panel and dates")
    manifest_dir, shared_pilot = read_receipt("polymarket_shared_benchmark_inputs_20261125", bindings)
    inputs = read_artifact(manifest_dir, "local_pairing_manifest.json", shared_pilot, bindings,
                           {"events", "event_date_et", "event_group", "input_ledger_id", "outcome_files_read"})
    _, methods = read_receipt("polymarket_observed_development_20261126", bindings)
    input_file_id = "evidence/restart_20261009/polymarket_shared_benchmark_inputs_20261125/completion.json"
    require(sorted(date_index(inputs["events"])) == v2_labels and not inputs["outcome_files_read"]
            and methods["event_groups"] == methods["agent_runtime_responses"] == methods["verified_same_packet_per_event"] == 14
            and methods["input_ledger_id"] == shared_pilot["input_ledger_id"] == inputs["input_ledger_id"]
            and methods["files_sha256"][input_file_id] == bindings[str(manifest_dir / "completion.json")]
            and not methods["settlement_label_files_accessed"] and not methods["scoring_performed"],
            "The method run cannot be attributed safely to the exact label-audited V2 development dates")
    date_dir, preflight = read_receipt("polymarket_protocol_date_preflight_20261126", bindings,
                                      "41_preflight_polymarket_protocol_dates.py")
    phase_keys = {"scenarios", "quarter_boundary", "calendar_gap_variant", "fixed_development", "candidate_calibration",
                  "candidate_evaluation", "excluded_calendar_interval", "event_dates_et", "event_group_ids",
                  "dates_absent_from_bound_roster_et", "archive_columns_previously_read", "search_exposed_ready_days_et"}
    draft = read_artifact(date_dir, "draft_scenarios.json", preflight, bindings, phase_keys)
    archive_dir, timestamp_receipt = read_receipt("polymarket_v2_archive_coverage_20261125", bindings,
                                                 "15_profile_polymarket_v2_pre_cutoff_coverage.py")
    timestamps = read_artifact(archive_dir, "coverage.json", timestamp_receipt, bindings,
                               {"calendar_dates_et", "archive_body_columns", "successful_archive_reads"})
    require(not preflight["research_evaluation_split_selected"] and not preflight["formal_protocol_frozen"]
            and timestamps["archive_body_columns"] == draft["archive_columns_previously_read"] == ["condition_id", "block_timestamp"]
            and timestamps["successful_archive_reads"] == len(timestamps["calendar_dates_et"]) == 157
            and draft["scenarios"]["quarter_boundary"]["fixed_development"]["event_dates_et"] == v2_labels,
            "Inconsistent or non-draft timestamp coverage lineage")
    require(not set(draft["search_exposed_ready_days_et"]) - public_context,
            "Unexpected additional publicly exposed dates in bound preflight")
    later_dir, later = read_receipt("polymarket_later_rule_exposure_inventory_20261126", bindings,
                                   "129_inventory_polymarket_later_rule_exposure.py")
    later_rows = read_artifact(later_dir, "later_rule_exposure_inventory.json", later, bindings, {
        "events", "event_date_et", "event_group", "gamma_static_rule_conditions_verified", "rule_evidence_tier",
        "scope_exposure_tag", "depth_projection", "status", "shared_precutoff_market_packet_available",
        "shared_preflight_known", "separate_held_out_designation",
    })["events"]
    packet_dir, packet_receipt = read_receipt("polymarket_nov21_24_shared_development_events_20261126", bindings,
                                             "83_index_polymarket_shared_development_events.py")
    packet_keys = {"events", "event_date_et", "event_group", "decision_time_utc", "precutoff_status", "packet_sha256"}
    packaged = read_artifact(packet_dir, "event_index.json", packet_receipt, bindings, packet_keys)
    pre_dir, _ = read_receipt("polymarket_nov21_24_paired_benchmark_preflight_20261126", bindings,
                              "120_build_polymarket_paired_benchmark_preflight.py")
    benchmark = json.loads((pre_dir / "completion.json").read_bytes(), object_hook=fields({
        "events", "event_date_et", "event_group", "common_input_sha256", "net_return_available", "arms", "agent", "kalman",
        "settlement_evidence_coverage", "conditions_with_observed_resolution_record", "development_only",
    }))
    require(benchmark["development_only"] and packet_receipt["complete_packet_dates_et"] == sorted(date_index(benchmark["events"]))
            and set(date_index(packaged["events"])) == set(date_index(benchmark["events"])),
            "Four-date development exposure differs between 83 and 120")
    spot_path, spot = read_receipt("btc_history_20261108", bindings)
    require(spot["period"]["timezone"] == "UTC" and spot["period"]["end"] == "2026-10-31",
            "Separate spot daily-bar coverage window changed")
    values = {"v1": date_index(v1), "v2": date_index(v2), "v1_labels": set(v1_labels["event_dates_et"]), "v2_labels": set(v2_labels),
              "timestamp_dates": set(timestamps["calendar_dates_et"]), "draft": draft["scenarios"],
              "explicit_result_context_dates": public_context, "later": date_index(later_rows), "packets": date_index(packaged["events"]),
              "benchmark": date_index(benchmark["events"]), "spot_period": spot["period"]}
    paths = {"gamma_catalog": metadata_dir / "completion.json", "v1_label_audit": v1_pilot_dir / "completion.json",
             "v2_label_audit": ROOT / "polymarket_v2_development_labels_20261125/completion.json",
             "v2_price_panel": panel / "completion.json", "v2_method_pilot": ROOT / "polymarket_observed_development_20261126/completion.json",
             "timestamp_projection": archive_dir / "completion.json", "draft_date_roles": date_dir / "completion.json",
             "later_point_depth_inventory": later_dir / "later_rule_exposure_inventory.json",
             "nov20_results_page_access": ROOT / "polymarket_later_v31_coverage_20261126/completion.json",
             "later_packets": packet_dir / "event_index.json", "later_benchmark_preflight": pre_dir / "completion.json",
             "separate_spot_daily_bars": spot_path / "completion.json"}
    return values, {key: str(path) for key, path in paths.items()}


def draft_roles(scenarios, timestamp_dates):
    result = {}
    for key, scenario in scenarios.items():
        membership = {}
        for phase, block in scenario.items():
            for day in block["event_dates_et"]:
                require(day not in membership, "Draft calendar partitions overlap")
                membership[day] = phase
        require(membership.keys() == timestamp_dates, "Draft calendar does not preserve all previous timestamp-scan dates")
        result[key] = membership
    return result


def assemble(source):
    v1, v2, later, packets, benchmarks = (source[key] for key in ("v1", "v2", "later", "packets", "benchmark"))
    timestamps, exposed = source["timestamp_dates"], source["explicit_result_context_dates"]
    require(len(v1) == 118 and len(v2) == 206 and len(later) == 50 and len(timestamps) == 157
            and not v1.keys() & v2.keys() and len(set(v2) & set(later)) == 45
            and set(v1) | set(v2) | set(later) == set(date_range("2026-01-01", "2026-11-25")),
            "Unexpected bound calendar, archive era overlap, or missing later date")
    require(source["v1_labels"] <= v1.keys() and source["v2_labels"] <= timestamps <= v2.keys() and exposed <= set(later),
            "An annotated source exposure lies outside its independently bound calendar")
    roles = draft_roles(source["draft"], timestamps)
    result = []
    for day in date_range("2026-01-01", "2026-11-25"):
        row = v1.get(day) or v2.get(day)
        early_label = day in source["v1_labels"]
        new_label = day in source["v2_labels"]
        known_outcome_context = day in exposed
        later_date = later.get(day)
        higher_depth = later_date is not None and later_date["depth_projection"]["status"] in {
            "isolated_archive_book_diagnostic_observed", "bounded_shared_benchmark_book_diagnostics_observed"
        }
        evidence = {"gamma_catalog"}
        if early_label:
            evidence.add("v1_label_audit")
        if new_label:
            evidence.update(("v2_label_audit", "v2_price_panel", "v2_method_pilot"))
        if day in timestamps:
            evidence.update(("timestamp_projection", "draft_date_roles"))
        if later_date:
            evidence.add("later_point_depth_inventory")
        if day == "2026-11-20":
            evidence.add("nov20_results_page_access")
        if day in packets:
            packet, benchmark = packets[day], benchmarks[day]
            require(later_date["shared_precutoff_market_packet_available"] and later_date["shared_preflight_known"]
                    and packet["precutoff_status"] == "complete_projection" and packet["event_group"] == benchmark["event_group"]
                    == later_date["event_group"] and packet["packet_sha256"] == benchmark["common_input_sha256"]
                    and benchmark["arms"] == {"agent": "not_run", "kalman": "not_run"}
                    and benchmark["settlement_evidence_coverage"]["conditions_with_observed_resolution_record"] == 0
                    and benchmark["net_return_available"] is False,
                    "Four-date diagnostic was not purely development inputs and archived price/depth")
            evidence.update(("later_packets", "later_benchmark_preflight"))
        spot = source["spot_period"]["start"] <= day <= source["spot_period"]["end"]
        if spot:
            evidence.add("separate_spot_daily_bars")
        prices = early_label or new_label or higher_depth
        if early_label or new_label:
            access = EARLY_ACCESS["exact_labels_audited"]
        elif known_outcome_context:
            access = EARLY_ACCESS["public_context"]
        elif prices:
            access = EARLY_ACCESS["market_price"]
        elif day in timestamps:
            access = EARLY_ACCESS["timestamps"]
        elif later_date is not None or (row is not None and row["gamma_fetch_status"] == "http_200"):
            access = EARLY_ACCESS["metadata"]
        else:
            access = EARLY_ACCESS["unknown"]
        era = ("later_explicit_closing_rule" if later_date else
               "earlier_v2_rule_family_coverage" if day in v2 else "v1_separate_archive_era")
        result.append({"event_date_et": day, "archive_or_rule_scope": era,
                       "event_group_from_roster": later_date["event_group"] if later_date else row["event_slug"],
                       "retained_gamma_metadata_lookup_status": row["gamma_fetch_status"] if row else "bound_later_static_roster",
                       "rule_provenance_when_later": later_date["rule_evidence_tier"] if later_date else None,
                       "strongest_attested_project_access": access,
                       "exact_outcome_labels_materialized_by_project": "attested_evaluator_audit" if early_label or new_label else "not_attested",
                       "public_result_context_access": ("attested_results_page_and_search_context" if day == "2026-11-20" else
                                                        "attested_public_result_excerpt_context" if known_outcome_context else "not_attested"),
                       "historical_polymarket_price_trade_or_depth_values_inspected": "attested" if prices else "not_attested",
                       "market_access_scope_when_values_inspected": (
                           "earlier_label_and_trade_development_pilot" if early_label or new_label else
                           later_date["depth_projection"]["status"] if higher_depth else None),
                       "archive_fill_timestamp_coverage_projection": "attested" if day in timestamps else "not_attested",
                       "separate_btcusdt_outside_venue_utc_daily_bar_date_overlap": "in_bound_spot_calendar" if spot else "outside_bound_spot_calendar",
                       "actual_development_agent_and_kalman_method_outputs": "attested_v2_pilot_without_scoring" if new_label else "not_attested",
                       "draft_calibration_or_evaluation_roles": {name: values.get(day) for name, values in roles.items()},
                       "research_holdout_eligibility": None, "model_pretraining_or_prior_human_exposure": "unknown",
                       "sources": sorted(evidence)})
    return result


def run(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    bindings = {}
    sources, pointers = load(bindings)
    rows = assemble(sources)
    counts = Counter(row["strongest_attested_project_access"] for row in rows)
    require(counts[EARLY_ACCESS["exact_labels_audited"]] == 28 and counts[EARLY_ACCESS["public_context"]] == 2
            and counts[EARLY_ACCESS["timestamps"]] == 143 and counts[EARLY_ACCESS["market_price"]] == 7
            and all(row["research_holdout_eligibility"] is None for row in rows), "Unexpected exposure counts or inferred holdout")
    report = {"schema": "polymarket_versioned_event_date_access_lineage_v1", "time_zone": "America/New_York",
              "scope_dates_et_inclusive": [rows[0]["event_date_et"], rows[-1]["event_date_et"]],
              "strongest_attested_project_access_counts": dict(counts), "evidence_pointer_by_key": pointers,
              "calendar": rows,
              "interpretation": ["The register checks access evidence, not outcome values. Label audits establish evaluator exposure, not that the models or student saw each value.",
                                 "Two external result-context exposures are attested. No exact label values or counts of seen outcomes are inferred from the public exposure notes.",
                                 "Timestamp-only coverage refers to a specific archive projection and does not establish absence of other human access or pretraining exposure.",
                                 "The BTCUSDT daily calendar is related market context and does not identify Polymarket labels or the venue's one-minute settlement candle.",
                                 "Draft roles are copied as provenance. Unattested, missing, or metadata-only evidence never assigns an eligible holdout."],
              "historical_evaluation_split_selected": None}
    output.mkdir(parents=True, exist_ok=False)
    path = output / "event_date_access_lineage.json"
    path.write_bytes(canonical(report))
    claim = {"state": "documented_event_date_access_lineage_consolidated", "recorded_at_utc": datetime.now(UTC).isoformat(),
             "date_rows": len(rows), "outcome_label_audit_dates": counts[EARLY_ACCESS["exact_labels_audited"]],
             "public_result_context_dates_without_attested_exact_labels": counts[EARLY_ACCESS["public_context"]],
             "v2_pilot_dates_with_actual_unscored_method_outputs": len(sources["v2_labels"]),
             "formal_date_selection": False, "holdout_designated_dates": 0, "raw_market_data_rows_read": 0,
             "settlement_label_rows_read": 0, "method_prediction_or_result_rows_read": 0,
             "network_calls": 0, "models_run": 0, "orders_placed": 0, "returns_computed": False,
             "runner_sha256": sha(Path(__file__).read_bytes()), "source_files_sha256": bindings,
             "files_sha256": {path.name: sha(path.read_bytes())}}
    (output / "completion.json").write_bytes(canonical(claim))
    print(f"{len(rows)} date lineage rows, {claim['outcome_label_audit_dates']} attested label-audit dates and zero assigned holdout dates")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    run(parser.parse_args().output)
