import argparse
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
import re
import runpy
import subprocess
from time import sleep

import pyarrow as pa


SCAN_PATH = Path(__file__).with_name("62_audit_polymarket_later_friday_depth.py")
SCAN = runpy.run_path(str(SCAN_PATH))
BOOKS = SCAN["BOOKS"]
LEVELS = SCAN["LEVELS"]
ROOT = BOOKS["ROOT"]
CATALOG = ROOT / "polymarket_nov21_25_v31_manifest_20261126"
IDENTITIES = ROOT / "polymarket_post_fee_threshold_identity_20261126"
CALIBRATION = ROOT / "polymarket_later_friday_depth_20261126"
EXPECTED_DATES = ("2026-11-21", "2026-11-22", "2026-11-23", "2026-11-24")
RANGE_PAUSE_SECONDS = 0.25
DATE_PAUSE_SECONDS = 1.0


def paced_scan(context, roster, start):
    read = LEVELS["read_range"]

    def paced_read(*args):
        sleep(RANGE_PAUSE_SECONDS)
        before = len(context["ranges"])
        try:
            return read(*args)
        finally:
            for transfer in context["ranges"][before:]:
                transfer["archive_file"] = context["url"].rsplit("/", 1)[-1]

    LEVELS["read_range"] = paced_read
    try:
        return SCAN["scan_books"](context, roster, start)
    finally:
        LEVELS["read_range"] = read


def map_roster(item):
    day = date.fromisoformat(item["event_date_et"])
    slug = f"bitcoin-above-on-{day:%B}-{day.day}-{day.year}".lower()
    rule_hash = item.get("operative_clause_sha256")
    if (item["event_slug"] != slug or item["rule_status"] != "exact_later_rule"
            or (rule_hash is not None and rule_hash != SCAN["RULE"])):
        raise ValueError("Unexpected event family or later noon-price rule")
    roster = {}
    used = set()
    for row in item["contracts"]:
        condition = row["condition_id"]
        tokens = {side: row[f"{side}_asset_id"] for side in ("yes", "no")}
        if not re.fullmatch(r"0x[0-9a-f]{64}", condition) or condition in roster:
            raise ValueError("Invalid or repeated condition ID")
        if (len(set(tokens.values())) != 2 or any(not isinstance(token, str) or not token.isdecimal()
                or not 0 < int(token) < 2**256 or token in used for token in tokens.values())):
            raise ValueError("Invalid or repeated Yes/No position ID")
        roster[condition] = tokens
        used.update(tokens.values())
    if len(roster) != 11:
        raise ValueError("The sealed identity input does not have 11 distinct threshold contracts for this date")
    return roster


def exact_partitions(metadata, start):
    hour = start.strftime("%Y-%m-%dT%H")
    names = {None: f"{hour}.crypto.parquet", "bitcoin": f"{hour}.crypto.bitcoin.parquet"}
    by_tag = defaultdict(dict)
    for item in metadata["crypto_files"]:
        tag, role = item["sub_tag"], item["role"]
        if tag not in names or role not in ("lean", "provenance") or item["part"] is not None or role in by_tag[tag]:
            raise ValueError("Unexpected crypto layout, unpaired role or ambiguous partition")
        expected = names[tag] if role == "lean" else names[tag].replace(".parquet", ".provenance.parquet")
        if item["file"] != expected or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise ValueError("Unexpected source partition path or advertised SHA-256")
        by_tag[tag][role] = item
    if None not in by_tag or any(set(entries) != {"lean", "provenance"} for entries in by_tag.values()):
        raise ValueError("Missing required crypto lean/provenance partition pair")
    return [by_tag[tag]["lean"] for tag in names if tag in by_tag]


def summarize(rows):
    by_condition, by_time = defaultdict(set), defaultdict(set)
    for row in rows:
        if row["result"] == "valid_uncrossed_two_sided_depth":
            condition, side = row["condition_id"], row["outcome_token_side"]
            by_condition[condition].add(side)
            by_time[condition, row["collector_time_utc"]].add(side)
    paired = sorted(key for key, sides in by_time.items() if len(sides) == 2)
    counts = {"matched_book_records": len(rows),
              "records_by_status": dict(Counter(row["result"] for row in rows)),
              "valid_uncrossed_records_by_token_side": {side: sum(
                  row["outcome_token_side"] == side and row["result"] == "valid_uncrossed_two_sided_depth"
                  for row in rows) for side in ("yes", "no")},
              "tokens_with_valid_depth": sum(map(len, by_condition.values())),
              "conditions_with_either_token_valid": len(by_condition),
              "conditions_with_both_tokens_valid_somewhere": sum(len(sides) == 2 for sides in by_condition.values()),
              "conditions_with_both_tokens_valid_at_same_collector_ms": len({key[0] for key in paired}),
              "condition_collector_ms_pairs_both_tokens_valid": len(paired)}
    return counts, paired


def observe(metadata, item, context):
    base, start = SCAN["site_base"](metadata)
    if metadata["manifest_state"] != "published_crypto_pair" or not metadata["manifest_generation"]:
        raise ValueError("The sealed manifest catalog does not publish this crypto pair")
    if metadata["fee_epoch_status"] != "after_announced_defi_fee_change":
        raise ValueError("Unexpected fee-regime anchor")
    if item["diagnostic_cutoff_utc"] != start.isoformat():
        raise ValueError("The static roster and manifest bind different diagnostic cutoffs")
    roster = map_roster(item)
    rows, excluded = [], Counter()
    groups = {}
    for file in exact_partitions(metadata, start):
        entry = {"file": file["file"], "size": file["bytes"], "sha256": file["sha256"]}
        url = f"{base}/{entry['file']}"
        header = BOOKS["archive_head"](url, entry)
        context.update(url=url, size=entry["size"], identity=header)
        projected, summary = paced_scan(context, roster, start)
        if BOOKS["archive_head"](url, entry) != header:
            raise ValueError("Archive object changed during the bounded scan")
        groups[file["file"]] = summary["book_groups_checked"]
        excluded.update(summary["excluded_identity_rows"])
        context["completed_partitions"].append({"file": file["file"], "archive_url": url,
                                                 "source_object_metadata": header, "counts": summary["counts"]})
        rows.extend({**row, "archive_partition": file["file"]} for row in projected)
    counts, paired = summarize(rows)
    rows.sort(key=lambda row: (row["collector_time_utc"], row["condition_id"], row["asset_id"]))
    return rows, {"book_groups_checked": groups, "excluded_identity_rows": dict(excluded), "counts": counts,
                  "same_collector_millisecond_pairs": paired, "roster_conditions": len(roster),
                  "roster_outcome_tokens": 2 * len(roster), "archive_partition_summaries": context["completed_partitions"]}


def bound_inputs():
    bindings = {}
    digest = SCAN["digest"]
    prior_scan = (CALIBRATION / "completion.json").read_bytes()
    expected_hashes = json.loads(prior_scan)
    if digest(SCAN_PATH.read_bytes()) != expected_hashes["runner_sha256"]:
        raise ValueError("Prior book scan code no longer matches its completion receipt")
    for path, expected in expected_hashes["libraries_sha256"].items():
        if digest(Path(path).read_bytes()) != expected:
            raise ValueError("Prior book scan library no longer matches its completion receipt")
    bindings[str(CALIBRATION / "completion.json")] = digest(prior_scan)
    catalog = SCAN["read_bound"](CATALOG, "date_coverage.jsonl", bindings)
    identities = SCAN["read_bound"](IDENTITIES, "event_rosters.json", bindings)
    rows = [json.loads(line) for line in catalog.splitlines()]
    by_date = {row["event_date_et"]: row for row in rows}
    rosters = json.loads(identities)
    joined = {item["event_date_et"]: item for item in rosters}
    if len(by_date) != len(rows) or len(joined) != len(rosters) or not set(EXPECTED_DATES).issubset(by_date):
        raise ValueError("Missing or duplicate calendar dates in the bound inputs")
    return by_date, joined, bindings


def read_completed_first_pass(folder, bindings):
    if folder is None:
        return {}, []
    summaries = json.loads(SCAN["read_bound"](folder, "date_depth_summary.json", bindings))
    records = json.loads(SCAN["read_bound"](folder, "snapshot_depth_summary.json", bindings))
    previous = json.loads((folder / "completion.json").read_bytes())
    script = folder / "runner_66_initial.py"
    digest = SCAN["digest"](script.read_bytes())
    if digest != previous["runner_sha256"]:
        raise ValueError("The first pass runner no longer matches its receipt")
    bindings[str(script)] = digest
    retained = {row["event_date_et"]: row for row in summaries if row["status"] == "bounded_book_rows_checked"}
    return retained, records


def run(output, first_pass):
    catalog, rosters, bindings = bound_inputs()
    checks = SCAN["artificial"]()
    retained, old_rows = read_completed_first_pass(first_pass, bindings)
    output.mkdir(parents=True, exist_ok=first_pass is not None)
    events, observations = [], []
    limited = False
    for day in EXPECTED_DATES:
        metadata = catalog[day]
        summary = {key: metadata[key] for key in ("event_date_et", "manifest_url", "manifest_generation",
                                                    "manifest_sha256", "manifest_state", "fee_epoch_status",
                                                    "protocol_rollout_context")}
        start = datetime.fromisoformat(metadata["diagnostic_cutoff_utc"])
        summary.update(window_start_utc=start.isoformat(), window_end_utc=(start + timedelta(minutes=15)).isoformat(),
                       event_slug=rosters.get(day, {}).get("event_slug"), counts=None)
        context = {"bytes": 0, "ranges": [], "completed_partitions": []}
        results = []
        if day in retained:
            prior = retained[day]
            if any(prior[key] != summary[key] for key in ("manifest_generation", "manifest_sha256", "window_start_utc")):
                raise ValueError("Previously completed scan no longer matches the bound diagnostic hour")
            prior_objects = {"archive_url": prior["archive_url"], "source_object_metadata": prior["source_object_metadata"]}
            archive_file = prior["archive_url"].rsplit("/", 1)[-1]
            summary = {**prior, "status": "bounded_book_rows_checked_reused",
                       "retained_new_range_bytes": prior["new_range_bytes"],
                       "book_groups_checked": {archive_file: prior["book_groups_checked"]},
                       "archive_partition_summaries": [{**prior_objects, "file": archive_file, "counts": prior["counts"]}]}
            results = [{**row, "archive_partition": archive_file} for row in old_rows if row["event_date_et"] == day]
            if len(results) != prior["counts"]["matched_book_records"]:
                raise ValueError("Retained first-pass rows do not match their count")
        elif limited:
            summary["status"] = "not_attempted_after_access_limit"
        elif day not in rosters:
            summary["status"] = "sealed_roster_unavailable"
        elif rosters[day].get("rule_status") != "exact_later_rule":
            summary.update(status="sealed_roster_rule_unverified", rule_status=rosters[day].get("rule_status"))
        else:
            if events:
                sleep(DATE_PAUSE_SECONDS)
            try:
                results, details = observe(metadata, rosters[day], context)
                summary.update(status="bounded_book_rows_checked", **details)
            except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError, pa.ArrowException) as error:
                stderr = getattr(error, "stderr", None)
                message = stderr.decode(errors="replace") if isinstance(stderr, bytes) else str(error)
                limited = bool(re.search(r"\b(?:HTTP|error)\D{0,16}(?:401|403|429)\b", message, flags=re.I))
                summary.update(status="archive_window_unverified", error=message[:550],
                               partial_partition_summaries=context["completed_partitions"])
        summary.update(new_range_bytes=context["bytes"], range_reads=context["ranges"])
        events.append(summary)
        observations.extend({**row, "event_date_et": day} for row in results)
    digest = SCAN["digest"]
    hashes = {}
    for filename, data in (("date_depth_summary.json", events), ("snapshot_depth_summary.json", observations)):
        path = output / filename
        temporary = path.with_suffix(".json.new")
        BOOKS["write_json"](temporary, data)
        hashes[filename] = digest(temporary.read_bytes())
        temporary.replace(path)
    report = {"state": "post_fee_bounded_development_diagnostics", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "fixed_pilot_dates": EXPECTED_DATES, "selection_basis": "All four previously published hours in the predeclared Nov21–25 manifest-only check; no Nov25 retry.",
              "runner_sha256": digest(Path(__file__).read_bytes()), "scan_runner_sha256": digest(SCAN_PATH.read_bytes()),
              "input_files_sha256": bindings, "files_sha256": hashes,
              "status_counts": dict(Counter(row["status"] for row in events)), "artificial_checks": checks,
              "parquet_bytes_per_day_cap": LEVELS["MAX_BYTES"], "total_new_range_bytes": sum(r["new_range_bytes"] for r in events),
              "retained_prior_range_bytes": sum(r.get("retained_new_range_bytes", 0) for r in events),
              "range_pause_seconds": RANGE_PAUSE_SECONDS, "date_pause_seconds": DATE_PAUSE_SECONDS,
              "source_docs": [BOOKS["FORMAT"], "https://docs.polymarket.com/changelog/predictions#defi-fee-and-rebate-changes"],
              "gamma_requests": 0, "settlement_labels_read": False, "formal_evaluation_cohort_selected": False,
              "orders_simulated": 0, "returns_calculated": False,
              "limits": ["Counts cover directly stored lean point snapshots. The archive may omit mirrored and repeated rows.",
                         "Only the bound threshold conditions and outcome token IDs were interpreted after range projection.",
                         "Collector time equivalence is not same-witness evidence or synchronous execution.",
                         "These four dates are distinct post-fee development diagnostics. No market fee, exchange, continuous book or execution is inferred."]}
    BOOKS["write_json"](output / "completion.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_nov21_24_v31_depth_20261126")
    parser.add_argument("--retain-first-pass", type=Path)
    args = parser.parse_args()
    run(args.output, args.retain_first_pass)
