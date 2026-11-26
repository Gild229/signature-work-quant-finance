import argparse
from collections import Counter
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path
from zoneinfo import ZoneInfo


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
OUTPUT = ROOT / "polymarket_later_rule_exposure_inventory_20261126"
NY = ZoneInfo("America/New_York")
UTC_ZONE = ZoneInfo("UTC")
FIRST, LAST = date(2026, 10, 7), date(2026, 11, 25)
FEE_ANNOUNCEMENT = datetime.fromisoformat("2026-11-20T23:59:00+00:00")
INVENTORY_FIELDS = {"event_date_et", "event_slug", "gamma_fetch_status", "archive_shard_listed", "archive_file",
                    "candidate_cutoff_utc", "event_metadata_issues", "contracts", "condition_id", "strike_usdt",
                    "operative_clause_sha256", "metadata_issues"}
CHAIN_FIELDS = {"event_date_et", "event_group", "condition_id", "status", "normalized_operative_clause_sha256",
                "normalized_operative_clause_matches_65", "question_id_recomputed", "posting_before_diagnostic_cutoff"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def tracked(path, bindings, expected=None):
    raw = path.read_bytes()
    actual = digest(raw)
    require(expected is None or expected == actual, f"Pinned data changed: {path}")
    bindings[str(path)] = actual
    return raw


def receipt(folder_name, bindings, runner=None):
    path = ROOT / folder_name
    report = json.loads(tracked(path / "completion.json", bindings))
    if runner:
        tracked(HERE / runner, bindings, report["runner_sha256"])
    return path, report


def project(fields):
    if fields is None:
        return None
    return lambda row: {key: value for key, value in row.items() if key in fields}


def artifact(folder, report, filename, bindings, fields=None):
    raw = tracked(folder / filename, bindings, report["files_sha256"][filename])
    if filename.endswith(".jsonl"):
        return [json.loads(line, object_hook=project(fields)) for line in raw.splitlines()]
    return json.loads(raw, object_hook=project(fields))


def by_date(rows):
    result = {row["event_date_et"]: row for row in rows}
    require(len(result) == len(rows), "Repeated calendar day in an earlier receipt")
    return result


def assemble_rule_rosters(inventory, fresh, older_catalog, later_catalog, rule):
    historic = by_date([row for row in inventory if "2026-10-07" <= row["event_date_et"] <= "2026-11-20"])
    current = by_date(fresh)
    catalog = by_date(older_catalog + later_catalog)
    expected = {(FIRST + timedelta(days=offset)).isoformat() for offset in range((LAST - FIRST).days + 1)}
    require(len(historic) == 45 and len(current) == 5 and not historic.keys() & current.keys()
            and (historic.keys() | current.keys()) == expected and len(catalog) == 30 and catalog.keys() <= expected,
            "Unexpected rule calendar or overlap between the two exact Gamma inventories")
    dates, condition_ids = {}, set()
    for day in sorted(expected):
        is_extended = day in current
        source = (current if is_extended else historic)[day]
        fields = {row["condition_id"]: row for row in source["contracts"]}
        local = datetime.combine(date.fromisoformat(day), time(6), NY)
        cutoff = local.astimezone(UTC_ZONE)
        source_cutoff = "diagnostic_cutoff_utc" if is_extended else "candidate_cutoff_utc"
        require(len(source["contracts"]) == len(fields) == 11 and not condition_ids & fields.keys()
                and source[source_cutoff] == cutoff.isoformat(), "Wrong exact condition roster or Eastern diagnostic clock")
        condition_ids.update(fields)
        if is_extended:
            require(source["rule_status"] == "exact_later_rule" and source["operative_clause_sha256"] == rule,
                    "The 65 static Gamma rule is not the common clause fingerprint")
            v2_listing = "outside_bound_timeseventeen_inventory"
        else:
            require(source["gamma_fetch_status"] == "http_200"
                    and not set(source["event_metadata_issues"]) - {"archive_shard_unlisted"}
                    and all(row["operative_clause_sha256"] == rule and
                            not set(row["metadata_issues"]) - {"different_operative_settlement_clause"}
                            for row in fields.values()), "Earlier Gamma conditions differ from the common closing clause")
            v2_listing = "listed_in_retained_timeseventeen_metadata" if source["archive_shard_listed"] else "not_listed_in_retained_timeseventeen_metadata"
        if day in catalog:
            archived = catalog[day]
            require(archived["diagnostic_cutoff_utc"] == cutoff.isoformat(),
                    "PendulumFlow manifest hour differs from the Eastern diagnostic clock")
            if day in historic:
                require(archived["market_rule_status"] == "exact_later_clause_roster"
                        and set(archived["condition_ids"]) == fields.keys()
                        and archived["verified_later_rule_conditions"] == 11, "61 archive catalog checked another condition roster")
        dates[day] = {"event_group": source["event_slug"], "condition_ids": sorted(fields), "event_date_et": day,
                      "cutoff_et": local.isoformat(), "cutoff_utc": cutoff.isoformat(),
                      "timeseventeen_listing_status": v2_listing, "pendulum_manifest": catalog.get(day)}
    require(len(condition_ids) == 550, "The clause-matched days do not have 550 distinct conditions")
    return dates


def assemble_exposure(dates, chain, friday, nov20_witness, early_postfee, index, preflight, fee_epoch):
    grouped = {}
    for row in chain:
        grouped.setdefault(row["event_date_et"], []).append(row)
    shared = by_date(index["events"])
    benchmark = by_date(preflight["events"])
    early, old_point = by_date(early_postfee), by_date(friday)
    require(set(early) == set(shared) == set(benchmark) == set(grouped) == {f"2026-11-{day}" for day in range(21, 25)}
            and len(chain) == 44 and not old_point.keys() & early.keys(), "Crossed distinct earlier and later development cohorts")
    result = []
    for day, entry in dates.items():
        manifest = entry["pendulum_manifest"]
        original = grouped.get(day, [])
        cutoff = datetime.fromisoformat(entry["cutoff_utc"])
        if original:
            require({row["condition_id"] for row in original} == set(entry["condition_ids"])
                    and len(original) == 11
                    and all(row["status"] == "exact_rule_fingerprint_match" and row["normalized_operative_clause_matches_65"]
                            and row["question_id_recomputed"] and row["posting_before_diagnostic_cutoff"]
                            and row["event_group"] == entry["event_group"] for row in original),
                    "Original chain clauses are not exactly bound to the Gamma roster")
        if day in old_point:
            row = old_point[day]
            require(manifest is not None and all(row[field] == manifest[field] for field in ("manifest_generation", "manifest_sha256"))
                    and row["status"] in {"bounded_book_rows_checked", "previous_development_observation_reused"},
                    "Earlier Friday depth receipt has a different catalog seal")
            depth = {"status": "isolated_archive_book_diagnostic_observed", "recorded_rows": row["counts"]["matched_book_records"]}
        elif day in early:
            observed, linked, pre = early[day], shared[day], benchmark[day]
            require(manifest is not None and all(observed[field] == manifest[field] for field in ("manifest_generation", "manifest_sha256"))
                    and linked["event_group"] == pre["event_group"] == entry["event_group"]
                    and linked["decision_time_utc"] == pre["decision_time_utc"] == entry["cutoff_utc"]
                    and linked["packet_sha256"] == pre["common_input_sha256"]
                    and linked["precutoff_status"] == "complete_projection" and len(linked["verified_archive_hours"]) == 6
                    and not pre["net_return_available"] and pre["net_return"] is None
                    and not pre["fixed_time_whole_roster_diagnostic"]["authenticated_fixed_time_arrival_state"],
                    "Four-date archive input or otherwise scoped full benchmark preflight differs")
            depth = {"status": "bounded_shared_benchmark_book_diagnostics_observed",
                     "recorded_early_rows": observed["counts"]["matched_book_records"],
                     "paired_archive_quote_coordinates": pre["exact_same_millisecond_token_pairs"]}
        else:
            depth = {"status": "no_followup_depth_projection_in_bound_receipts"}
        if day == "2026-11-20":
            require(manifest is not None and nov20_witness["status"] == "completed"
                    and all(nov20_witness[field] == manifest[field] for field in ("manifest_generation", "manifest_sha256")),
                    "Nov20 isolated companion evidence does not bind the prior lean catalog generation")
        manifest_status = manifest["manifest_state"] if manifest else "no_pendulum_manifest_check_in_bound_receipts"
        bounded_unavailable = day == "2026-11-25" and manifest_status == "manifest_not_found" and manifest["http_status"] == 404
        result.append({key: value for key, value in entry.items() if key != "pendulum_manifest"} | {
            "rule_evidence_tier": "original_on_chain_initialization_and_gamma_match" if original else "gamma_exact_clause_only",
            "chain_original_rule_conditions_verified": len(original), "gamma_static_rule_conditions_verified": len(entry["condition_ids"]),
            "recorded_fee_epoch_reference": "before_announcement_effective_time" if cutoff < fee_epoch else "at_or_after_announcement_effective_time",
            "historical_contract_tariff_assumed": False,
            "pendulum_catalog_status": manifest_status,
            "pendulum_manifest_http_status": manifest.get("http_status") if manifest else None,
            "pendulum_catalog_reason": manifest.get("unknown_reason") if manifest else None,
            "pendulum_manifest_scope_status": ("public_manifest_missing_at_captured_check" if bounded_unavailable else
                                                "catalog_check_failed_transport_unknown" if manifest_status == "request_failed" else
                                                "no_check_in_bound_manifest_receipts" if manifest is None else
                                                "catalog_result_observed"),
            "depth_projection": depth,
            "targeted_point_companion_provenance_known": day == "2026-11-20" or day in shared,
            "shared_precutoff_market_packet_available": day in shared,
            "shared_preflight_known": day in benchmark,
            "historical_execution_eligibility": (
                "preflight_performed_and_fixed_time_arrival_state_not_authenticated" if day in benchmark else
                "no_followup_full_benchmark_preflight_in_bound_receipts"
            ),
            "scope_exposure_tag": ("shared_benchmark_development_and_rule_initialization_observed" if original else
                                    "explicit_venue_results_page_exposure_in_source_review" if day == "2026-11-20" else
                                    "isolated_early_ladder_development_observation" if day in old_point else
                                    "gamma_static_metadata_inspected_additional_exposure_unclassified"),
            "separate_held_out_designation": None,
        })
    return result


def evaluate():
    bindings = {}
    name = lambda tag: f"polymarket_{tag}_20261126"
    store, inv = receipt("polymarket_metadata_inventory_20261125", bindings, "14_inventory_polymarket_event_metadata.py")
    transition = artifact(store, inv, "v2_rule_transition_check.json", bindings)
    inv_rows = artifact(store, inv, "v2-resolved/event_inventory.jsonl", bindings, INVENTORY_FIELDS)
    examples = transition["verified_source_examples"]
    later_hashes = {row["clause_sha256"] for row in examples if row["explicit_closing_at_noon"]}
    earlier_hashes = {row["clause_sha256"] for row in examples if not row["explicit_closing_at_noon"]}
    rule, = later_hashes
    earlier_rule, = earlier_hashes
    require(rule != earlier_rule, "Later and earlier operative wording cannot be pooled by date alone")
    old, old_catalog = receipt(name("later_v31_manifest_coverage"), bindings, "61_audit_polymarket_v31_manifest_coverage.py")
    old_rows = artifact(old, old_catalog, "date_coverage.jsonl", bindings)
    new, current_catalog = receipt(name("nov21_25_v31_manifest"), bindings, "64_audit_polymarket_post_fee_manifests.py")
    new_rows = artifact(new, current_catalog, "date_coverage.jsonl", bindings)
    roster, fresh = receipt(name("post_fee_threshold_identity"), bindings, "65_audit_polymarket_post_fee_threshold_identity.py")
    fresh_rows = artifact(roster, fresh, "event_rosters.json", bindings)
    native, original = receipt(name("nov21_24_original_rule_clauses"), bindings, "108_bind_polymarket_initialization_rule_clauses.py")
    chain = artifact(native, original, "oracle_rule_clause_by_condition.json", bindings, CHAIN_FIELDS)
    fridays, prior_depth = receipt(name("later_friday_depth"), bindings, "62_audit_polymarket_later_friday_depth.py")
    friday = artifact(fridays, prior_depth, "date_depth_summary.json", bindings,
                      {"event_date_et", "manifest_sha256", "manifest_generation", "status", "counts", "matched_book_records"})
    _, witness = receipt(name("nov20_v31_book_witnesses"), bindings, "63_audit_polymarket_nov20_book_witnesses.py")
    later_depth, points = receipt(name("nov21_24_v31_depth"), bindings, "66_audit_polymarket_post_fee_depth.py")
    early = artifact(later_depth, points, "date_depth_summary.json", bindings,
                     {"event_date_et", "manifest_sha256", "manifest_generation", "status", "counts", "matched_book_records"})
    packets, packet_receipt = receipt(name("nov21_24_shared_development_events"), bindings, "83_index_polymarket_shared_development_events.py")
    index = artifact(packets, packet_receipt, "event_index.json", bindings)
    _, preflight = receipt(name("nov21_24_paired_benchmark_preflight"), bindings, "120_build_polymarket_paired_benchmark_preflight.py")
    _, params = receipt(name("nov21_24_execution_parameter_admission"), bindings, "123_audit_polymarket_historical_execution_parameters.py")
    _, old_trade = receipt("polymarket_v2_archive_coverage_20261125", bindings, "15_profile_polymarket_v2_pre_cutoff_coverage.py")
    expected_upstream = old_catalog["upstream_receipts"]
    require(expected_upstream["inventory_file_sha256"] == bindings[str(store / "v2-resolved/event_inventory.jsonl")]
            and expected_upstream["inventory_receipt_sha256"] == bindings[str(store / "completion.json")]
            and expected_upstream["rule_transition_file_sha256"] == bindings[str(store / "v2_rule_transition_check.json")]
            and expected_upstream["operative_clause_sha256"] == fresh["operative_clause_sha256"] == original["normalized_expected_hash"] == rule
            and original["exact_rule_matches_65"] == 44 and not original["outcome_or_answer_fields_projected"]
            and fresh["official_fee_epoch_reference_utc"] == current_catalog["venue_fee_change_announced_effective_utc"]
            and datetime.fromisoformat(fresh["official_fee_epoch_reference_utc"]) == FEE_ANNOUNCEMENT
            and params["quote_coordinates_with_admissible_execution_parameters"] == 0 and not params["net_returns_computed"],
            "The source generations do not agree on the rule family or scoped preflight")
    require("The venue results page for this date was exposed during source review." in receipt(
        name("later_v31_coverage"), bindings, "59_audit_polymarket_nov20_v31_books.py"
    )[1]["limits"], "The explicit Nov20 source-review exposure annotation is no longer present")
    dates = assemble_rule_rosters(inv_rows, fresh_rows, old_rows, new_rows, rule)
    rows = assemble_exposure(dates, chain, friday, witness, early, index, preflight, FEE_ANNOUNCEMENT)
    earlier_rows = [row for row in inv_rows if row["event_date_et"] < FIRST.isoformat() and row["contracts"]]
    require(all(contract["operative_clause_sha256"] == earlier_rule for row in earlier_rows for contract in row["contracts"])
            and len(earlier_rows) == old_trade["observed"]["planned_event_days"] == old_trade["observed"]["successful_archive_reads"]
            and sum(len(row["contracts"]) for row in earlier_rows) == old_trade["observed"]["roster_contracts_on_read_days"],
            "Earlier V2 archive counts do not reconcile to a separate clause family")
    return rows, rule, earlier_rule, old_trade, params, bindings


def run(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    rows, rule, earlier_rule, old_trade, params, bindings = evaluate()
    cohorts = {}
    for size, match in (("all_bound_dates", lambda row: True),
                        ("preannouncement_cutoffs", lambda row: row["recorded_fee_epoch_reference"] == "before_announcement_effective_time"),
                        ("postannouncement_cutoffs", lambda row: row["recorded_fee_epoch_reference"] == "at_or_after_announcement_effective_time")):
        items = [row for row in rows if match(row)]
        cohorts[size] = {"dates": len(items), "condition_identities": sum(len(row["condition_ids"]) for row in items),
                         "rule_evidence_tiers": dict(Counter(row["rule_evidence_tier"] for row in items)),
                         "timeseventeen_catalog_status": dict(Counter(row["timeseventeen_listing_status"] for row in items)),
                         "pendulum_catalog_status": dict(Counter(row["pendulum_catalog_status"] for row in items)),
                         "development_depth_check_status": dict(Counter(row["depth_projection"]["status"] for row in items)),
                         "shared_market_input_dates": sum(row["shared_precutoff_market_packet_available"] for row in items),
                         "full_shared_benchmark_preflight_dates": sum(row["shared_preflight_known"] for row in items)}
    inventory = {"schema": "archived_later_rule_exposure_inventory_v1",
                 "observed_calendar_et_inclusive": [FIRST.isoformat(), LAST.isoformat()],
                 "later_gamma_operative_clause_sha256": rule, "formal_evaluation_dates_selected": None,
                 "fee_epoch_announcement_effective_utc": FEE_ANNOUNCEMENT.isoformat(), "groups": cohorts,
                 "earlier_nonpooled_v2_family": {"gamma_operative_clause_sha256": earlier_rule,
                                                  "archive_read_dates": old_trade["observed"]["successful_archive_reads"],
                                                  "roster_conditions": old_trade["observed"]["roster_contracts_on_read_days"],
                                                  "meaning": "Earlier distinct wording. Trade-projection coverage is not execution eligibility."},
                 "shared_benchmark_preflight_subset": {"dates_with_preflight": 4, "authenticated_fixed_time_arrival_dates": 0,
                                                        "paired_quote_coordinates_with_all_historical_terms":
                                                            params["quote_coordinates_with_admissible_execution_parameters"]},
                 "events": rows,
                 "interpretation": ["The 50-day rule-consistency count is Gamma evidence. Original-chain rule proof independently covers four dates only.",
                                    "No listing, a failed request, and a known 404 describe different observed states. Unchecked dates are unknown, not absent.",
                                    "Registry match, provider manifest listing, selected quote/depth diagnostics, and executable sample eligibility are separate facts.",
                                    "Fee epoch is classified by the documented change timestamp. Historical contract fees, Binance minute keys, and eligibility remain unassigned.",
                                    "Unclassified exposure never means holdout. No new source requests were made."]}
    output.mkdir(parents=True, exist_ok=False)
    path = output / "later_rule_exposure_inventory.json"
    path.write_bytes(canonical(inventory))
    completion = {"state": "bound_rule_and_exposure_inventory_verified", "recorded_at_utc": datetime.now(UTC_ZONE).isoformat(),
                  "gamma_exact_rule_date_groups": len(rows), "gamma_exact_rule_condition_identities": 550,
                  "original_chain_rule_date_groups": sum(row["chain_original_rule_conditions_verified"] == 11 for row in rows),
                  "pendulum_catalog_checks_in_bound_receipts": sum(row["pendulum_manifest_scope_status"]
                                                                    != "no_check_in_bound_manifest_receipts" for row in rows),
                  "no_holdout_dates_declared": True, "network_requests": 0, "outcomes_read": False,
                  "quote_or_trade_rows_read": 0, "model_runs": 0, "orders_placed": 0, "returns_computed": False,
                  "source_files_sha256": bindings, "runner_sha256": digest(Path(__file__).read_bytes()),
                  "files_sha256": {path.name: digest(path.read_bytes())}}
    (output / "completion.json").write_bytes(canonical(completion))
    print(f"{len(rows)} rule-matched groups; 550 condition IDs; 4 dates original-chain-authenticated")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    run(parser.parse_args().output)
