import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
import runpy
from time import sleep


BASE_RUNNER = Path(__file__).with_name("72_audit_polymarket_nov24_precutoff_manifests.py")
BASE = runpy.run_path(str(BASE_RUNNER))
SOURCE = BASE["SOURCE"]
ROOT = BASE["ROOT"]
PREVIOUS = ROOT / "polymarket_nov24_precutoff_manifest_20261126"
IDENTITIES = ROOT / "polymarket_post_fee_threshold_identity_20261126"
DATES = ("2026-11-21", "2026-11-22", "2026-11-23")
HOUR = timedelta(hours=1)


def bound_roster():
    digest = SOURCE["digest"]
    identity_receipt = IDENTITIES / "completion.json"
    identity_roster = IDENTITIES / "event_rosters.json"
    previous_receipt = PREVIOUS / "completion.json"
    previous_inventory = PREVIOUS / "hour_coverage.jsonl"
    raw_receipt, raw_roster, raw_previous, raw_inventory = (
        p.read_bytes() for p in (identity_receipt, identity_roster, previous_receipt, previous_inventory))
    claims, previous = json.loads(raw_receipt), json.loads(raw_previous)
    if (digest(raw_roster) != claims["files_sha256"][identity_roster.name]
            or digest(raw_inventory) != previous["files_sha256"][previous_inventory.name]
            or digest(BASE_RUNNER.read_bytes()) != previous["runner_sha256"]):
        raise ValueError("The retained 65 identities or immutable 72 runner and inventory changed")
    rows = json.loads(raw_roster)
    selected = {}
    for day in DATES:
        event, = [row for row in rows if row["event_date_et"] == day]
        contracts = event["contracts"]
        condition_ids = {row["condition_id"] for row in contracts}
        tokens = {row[f"{side}_asset_id"] for row in contracts for side in ("yes", "no")}
        cutoff = datetime.fromisoformat(event["diagnostic_cutoff_utc"])
        local = cutoff.astimezone(SOURCE["NY"])
        if (event["rule_status"] != "exact_later_rule"
                or event["operative_clause_sha256"] != claims["operative_clause_sha256"]
                or len(contracts) != 11 or len(condition_ids) != 11 or len(tokens) != 22
                or not all(re.fullmatch(r"0x[0-9a-f]{64}", key) for key in condition_ids)
                or cutoff != datetime.fromisoformat(f"{day}T11:00:00+00:00")
                or local.isoformat() != f"{day}T06:00:00-05:00"):
            raise ValueError(f"Unverified exact rule, conditions, tokens or cutoff for {day}")
        selected[day] = {"event_slug": event["event_slug"], "condition_count": len(condition_ids),
                         "token_count": len(tokens), "cutoff": cutoff, "condition_ids": sorted(condition_ids)}
    provenance = {str(path): digest(payload) for path, payload in zip(
        (identity_receipt, identity_roster, previous_receipt, previous_inventory),
        (raw_receipt, raw_roster, raw_previous, raw_inventory), strict=True)}
    return selected, claims["operative_clause_sha256"], provenance


def run(folder):
    roster, rule_hash, provenance = bound_roster()
    folder.mkdir(parents=True, exist_ok=False)
    rows, stopped, attempts = [], False, 0
    for day in DATES:
        event, cutoff = roster[day], roster[day]["cutoff"]
        for hours_before in range(6, 0, -1):
            row = BASE["base_row"](cutoff - hours_before * HOUR)
            row.update(event_date_et=day, event_slug=event["event_slug"], diagnostic_cutoff_utc=cutoff.isoformat(),
                       diagnostic_cutoff_et=cutoff.astimezone(SOURCE["NY"]).isoformat(),
                       bound_conditions=event["condition_count"], bound_outcome_tokens=event["token_count"])
            if stopped:
                row.update(manifest_state="unvisited_after_access_limit", unknown_reason="Earlier request was access-limited.")
            else:
                if attempts:
                    sleep(SOURCE["INTERVAL_SECONDS"])
                row, stopped = BASE["retrieve"](row)
                attempts += 1
            rows.append(row)
    file = folder / "hour_coverage.jsonl"
    file.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))
    digest = SOURCE["digest"]
    report = {"recorded_at_utc": datetime.now(UTC).isoformat(), "scope_et": list(DATES),
              "scope_pre_cutoff_hours_utc": [5, 6, 7, 8, 9, 10], "common_cutoff_clock": "06:00 America/New_York",
              "status": "partial_after_access_limit" if stopped else "completed_manifest_check",
              "live_manifest_requests": attempts, "retries": 0, "seconds_between_requests": SOURCE["INTERVAL_SECONDS"],
              "manifest_response_bytes": sum(row["manifest_response_bytes"] for row in rows),
              "manifest_states": dict(Counter(row["manifest_state"] for row in rows)),
              "manifest_states_by_date": {day: dict(Counter(row["manifest_state"] for row in rows if row["event_date_et"] == day))
                                          for day in DATES},
              "operative_clause_sha256": rule_hash, "bound_static_rosters": {
                  day: {key: value for key, value in event.items() if key != "cutoff"} for day, event in roster.items()},
              "source_docs": [SOURCE["FORMAT"]], "no_nov24_requests": True, "raw_parquet_bytes_fetched": 0,
              "gamma_requests": 0, "settlement_outcomes_read": False, "models_run": 0, "orders_placed": 0,
              "limits": ["Only availability of default crypto and Bitcoin partition metadata was checked.",
                         "A manifest listing does not establish observed contract data or a continuous market stream.",
                         "The existing static identities and diagnostic hours are development evidence, without formal evaluation date selection."],
              "input_files_sha256": provenance, "runner_sha256": digest(Path(__file__).read_bytes()),
              "base_runner_sha256": digest(BASE_RUNNER.read_bytes()), "files_sha256": {file.name: digest(file.read_bytes())}}
    SOURCE["write_json"](folder / "completion.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_nov21_23_precutoff_manifest_20261126")
    run(parser.parse_args().output)
