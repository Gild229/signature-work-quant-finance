import argparse
import json
import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import combinations
from pathlib import Path
from zoneinfo import ZoneInfo


COVERAGE_NAME = "polymarket_v2_archive_coverage_20261125"
INVENTORY_NAME = "polymarket_metadata_inventory_20261125"
DEVELOPMENT_NAME = "polymarket_v2_development_panel_20261125"
CONDITION_ID = re.compile(r"0x[0-9a-f]{64}\Z")
DEVELOPMENT_START = "2026-04-29"
CALIBRATION_START = "2026-05-13"
EVALUATION_START = "2026-07-01"
EMBARGO_END_EXCLUSIVE = "2026-07-08"
END_EXCLUSIVE = "2026-10-07"


def read_json(path):
    return json.loads(path.read_bytes())


def file_sha(path):
    return sha256(path.read_bytes()).hexdigest()


def read_bound(directory, name, receipt):
    path = directory / name
    data = path.read_bytes()
    if sha256(data).hexdigest() != receipt["files_sha256"][name]:
        raise ValueError(f"Changed input: {path}")
    return data


def dates_between(start, end):
    first = date.fromisoformat(start)
    stop = date.fromisoformat(end)
    return [(first + timedelta(days=i)).isoformat() for i in range((stop - first).days)]


def read_coverage(directory, inventory):
    receipt_path = directory / "completion.json"
    receipt = read_json(receipt_path)
    coverage = json.loads(read_bound(directory, "coverage.json", receipt))
    if coverage["inventory_receipt_sha256"] != file_sha(inventory / "completion.json"):
        raise ValueError("Coverage inventory receipt changed")
    inventory_relative = "v2-resolved/event_inventory.jsonl"
    inventory_digest = file_sha(inventory / inventory_relative)
    inventory_manifest = read_json(inventory / "completion.json")
    if (inventory_digest != coverage["inventory_sha256"] or
            inventory_digest != inventory_manifest["files_sha256"][inventory_relative]):
        raise ValueError("Coverage inventory hash disagrees with source")
    days = coverage["calendar_dates_et"]
    if (len(days) != 157 or days != sorted(set(days)) or
            set(days) - set(dates_between(DEVELOPMENT_START, END_EXCLUSIVE)) or
            coverage["successful_archive_reads"] != len(days) or coverage["failed_archive_reads"] or
            coverage["archive_body_columns"] != ["condition_id", "block_timestamp"]):
        raise ValueError("Coverage is no longer the completed outcome-blind V2 cohort")
    groups = {}
    owners = set()
    for day in days:
        daily = json.loads(read_bound(directory, f"days/{day}.json", receipt))
        start, cutoff = [datetime.fromisoformat(v) for v in daily["candidate_window_utc"]]
        if (daily["event_date_et"] != day or cutoff.astimezone(UTC).date().isoformat() != day or
                cutoff - start != timedelta(hours=6) or not daily["contracts"]):
            raise ValueError(f"Unexpected daily coverage window: {day}")
        group = daily["event_group"]
        if group in groups:
            raise ValueError(f"Repeated event group: {group}")
        for row in daily["contracts"]:
            condition = row["condition_id"]
            count = row["archived_fills_in_window"]
            seconds = row["distinct_trade_seconds"]
            if (not CONDITION_ID.fullmatch(condition) or condition in owners or
                    not isinstance(count, int) or not isinstance(seconds, int) or
                    not 0 <= seconds <= count or (count > 0) != (seconds > 0)):
                raise ValueError(f"Invalid coverage roster or counts: {day}, {condition}")
            owners.add(condition)
        groups[group] = daily
    contracts = [r for daily in groups.values() for r in daily["contracts"]]
    if (len(contracts) != coverage["roster_contracts_on_read_days"] or
            sum(r["archived_fills_in_window"] > 0 for r in contracts) != coverage["contracts_with_any_fill"] or
            sum(r["archived_fills_in_window"] for r in contracts) != coverage["archived_fills_in_window"]):
        raise ValueError("Coverage day totals do not reconcile to the receipt")
    return groups, coverage


def summarize_window(groups, start, end):
    known = {r["event_date_et"]: r for r in groups.values()}
    days = dates_between(start, end)
    present = [known[day] for day in days if day in known]
    rows = [r for group in present for r in group["contracts"]]
    return {
        "start_et_inclusive": start,
        "end_et_exclusive": end,
        "event_count": len(present),
        "event_dates_et": [r["event_date_et"] for r in present],
        "event_group_ids": [r["event_group"] for r in present],
        "dates_absent_from_bound_roster_et": [day for day in days if day not in known],
        "roster_contract_count": len(rows),
        "contracts_with_archived_fills": sum(r["archived_fills_in_window"] > 0 for r in rows),
        "contracts_with_multiple_archived_trade_seconds": sum(r["distinct_trade_seconds"] >= 2 for r in rows),
        "archived_fill_occurrences": sum(r["archived_fills_in_window"] for r in rows),
    }


def verify_partition(windows, groups):
    group_sets = [set(w["event_group_ids"]) for w in windows.values()]
    ids = [set(c["condition_id"] for g in keys for c in groups[g]["contracts"]) for keys in group_sets]
    if (set.union(*group_sets) != groups.keys() or
            any(a & b for a, b in combinations(group_sets, 2)) or
            any(a & b for a, b in combinations(ids, 2))):
        raise ValueError("Date scenario does not partition event groups and contracts exactly once")


def verify_development(directory, window, groups):
    manifest = read_json(directory / "completion.json")
    data = read_bound(directory, "contracts.jsonl", manifest)
    expected = {(g, r["condition_id"]) for g in window["event_group_ids"] for r in groups[g]["contracts"]}
    rows = [json.loads(line) for line in data.splitlines()]
    if (manifest["predeclared_dates_et"] != window["event_dates_et"] or
            len(rows) != 154 or len(expected) != 154 or
            {(r["event_group"], r["condition_id"]) for r in rows} != expected):
        raise ValueError("Day roster does not preserve the original development IDs")
    return manifest["files_sha256"]["contracts.jsonl"]


def write_json(path, value):
    with path.open("x", encoding="utf-8") as file:
        file.write(json.dumps(value, indent=2, allow_nan=False) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.evidence_root.resolve()
    out = args.output.resolve()
    coverage_path = root / COVERAGE_NAME
    inventory_path = root / INVENTORY_NAME
    development_path = root / DEVELOPMENT_NAME
    groups, coverage = read_coverage(coverage_path, inventory_path)
    development = summarize_window(groups, DEVELOPMENT_START, CALIBRATION_START)
    calibration = summarize_window(groups, CALIBRATION_START, EVALUATION_START)
    candidate = summarize_window(groups, EVALUATION_START, END_EXCLUSIVE)
    embargo = summarize_window(groups, EVALUATION_START, EMBARGO_END_EXCLUSIVE)
    later = summarize_window(groups, EMBARGO_END_EXCLUSIVE, END_EXCLUSIVE)
    if ([r["event_count"] for r in (development, calibration, candidate, embargo, later)] != [14, 49, 94, 7, 87] or
            calibration["roster_contract_count"] + candidate["roster_contract_count"] != 1604):
        raise ValueError("Scenario totals differ from the preflight's source specification")
    original_sha = verify_development(development_path, development, groups)
    primary = {"fixed_development": development, "candidate_calibration": calibration, "candidate_evaluation": candidate}
    alternative = {"fixed_development": development, "candidate_calibration": calibration,
                   "excluded_calendar_interval": embargo, "candidate_evaluation": later}
    verify_partition(primary, groups)
    verify_partition(alternative, groups)
    source_files = [coverage_path / "completion.json", coverage_path / "coverage.json",
                    inventory_path / "completion.json", inventory_path / "v2-resolved" / "event_inventory.jsonl",
                    development_path / "completion.json"]
    sources = {str(p): file_sha(p) for p in source_files}
    sources[str(development_path / "contracts.jsonl")] = original_sha
    notes = ["The boundary is a calendar quarter boundary, not fitted or selected using market results.",
             "Counts are potential historical archive coverage. Neither cutoffs as information availability nor evaluator eligibility is established.",
             "The evaluation candidate dates were exposed to metadata and aggregate fill-time coverage. No price or settlement labels are accessed here.",
             "Separate prior Bitcoin daily-candle engineering may overlap calendar dates. The identified tail is retrospective and model pretraining exposure is unknown.",
             "The gap variant excludes a calendar week without assuming it solves publication, receipt or warm-start timing."]
    out.mkdir(parents=True, exist_ok=False)
    draft = out / "draft_scenarios.json"
    write_json(draft, {
        "status": "draft only; neither scenario selected",
        "timezone": "America/New_York",
        "archive_dataset": coverage["dataset"],
        "archive_revision": coverage["revision"],
        "archive_columns_previously_read": coverage["archive_body_columns"],
        "scenarios": {"quarter_boundary": primary, "calendar_gap_variant": alternative},
        "verified_no_event_or_condition_overlap_within_each_scenario": True,
        "search_exposed_ready_days_et": coverage["search_exposed_ready_days_et"],
        "limits": notes,
    })
    completed = datetime.now(UTC)
    write_json(out / "completion.json", {
        "recorded_at_utc": completed.isoformat(),
        "recorded_local_date": completed.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat(),
        "role": "receipt-bound draft protocol date preflight only",
        "runner": str(Path(__file__).resolve()),
        "runner_sha256": file_sha(Path(__file__).resolve()),
        "evidence_root": str(root),
        "output": str(out),
        "source_files_sha256": sources,
        "files_sha256": {draft.name: file_sha(draft)},
        "observed_counts": {"fixed_development_events": 14, "fixed_development_contracts": 154,
                            "coverage_only_events": 143, "coverage_only_contracts": 1604,
                            "candidate_calibration_events": 49, "candidate_evaluation_events": 94,
                            "calendar_gap_events": 7, "calendar_gap_candidate_evaluation_events": 87},
        "original_development_roster_sha256": original_sha,
        "research_evaluation_split_selected": False,
        "primary_endpoint": None,
        "formal_protocol_frozen": False,
        "formal_scoring_runs": 0,
        "model_fits": 0,
        "strategy_runs": 0,
        "llm_calls": 0,
        "paid_api_calls": 0,
        "brokerage_orders": 0,
        "network_requests": 0,
        "limits": notes,
    })
    print(f"Draft date scenarios verified and written to {out}")


if __name__ == "__main__":
    main()
