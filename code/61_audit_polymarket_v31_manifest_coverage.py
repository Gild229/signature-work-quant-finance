import argparse
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from time import sleep
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
INVENTORY = ROOT / "polymarket_metadata_inventory_20261125"
PRIOR = ROOT / "polymarket_later_v31_coverage_20261126"
INVENTORY_NAME = "v2-resolved/event_inventory.jsonl"
RULE_NAME = "v2_rule_transition_check.json"
START = date(2026, 10, 27)
END = date(2026, 11, 20)
NY = ZoneInfo("America/New_York")
BASE = "https://dl.pendulumflow.com/v3.1"
FORMAT = "https://archive.pendulumflow.com/formats/v3.1"
MAX_MANIFEST_BYTES = 1_000_000
INTERVAL_SECONDS = 1.0


def digest(data):
    return sha256(data).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


def read_bound(folder, receipt, name):
    data = (folder / name).read_bytes()
    if digest(data) != receipt["files_sha256"][name]:
        raise ValueError(f"Bound input changed: {name}")
    return data


def fixed_roster():
    receipt_payload = (INVENTORY / "completion.json").read_bytes()
    receipt = json.loads(receipt_payload)
    inventory = read_bound(INVENTORY, receipt, INVENTORY_NAME)
    rule_evidence = read_bound(INVENTORY, receipt, RULE_NAME)
    examples = json.loads(rule_evidence)["verified_source_examples"]
    later_hashes = {row["clause_sha256"] for row in examples if row["explicit_closing_at_noon"]}
    if len(later_hashes) != 1:
        raise ValueError("Later exact settlement clause evidence changed")
    rule_hash = later_hashes.pop()
    by_date = {row["event_date_et"]: row for line in inventory.splitlines() if (row := json.loads(line))}
    dates = (START + timedelta(days=offset) for offset in range((END - START).days + 1))
    output = []
    for day in dates:
        label = day.isoformat()
        cutoff_local = datetime.combine(day, time(6), NY)
        cutoff = cutoff_local.astimezone(UTC)
        row = by_date.get(label, {})
        contracts = row.get("contracts", [])
        conditions = sorted({market["condition_id"] for market in contracts
                             if re.fullmatch(r"0x[0-9a-f]{64}", market.get("condition_id") or "")})
        verified = [market for market in contracts if market.get("condition_id") in conditions
                    and market.get("operative_clause_sha256") == rule_hash
                    and not set(market.get("metadata_issues", [])) - {"different_operative_settlement_clause"}]
        issues = row.get("event_metadata_issues", [])
        complete = (len(conditions) == len(verified) == len(contracts) == 11
                    and row.get("candidate_cutoff_utc") == cutoff.isoformat()
                    and not set(issues) - {"archive_shard_unlisted"})
        output.append({"event_date_et": label, "event_slug": row.get("event_slug"),
                       "condition_ids": conditions, "verified_later_rule_conditions": len(verified),
                       "market_rule_status": "exact_later_clause_roster" if complete else "unverified_roster",
                       "prior_protocol_metadata_ready": row.get("metadata_ready"),
                       "prior_inventory_event_issues": issues,
                       "inventory_gamma_fetch_status": row.get("gamma_fetch_status"),
                       "inventory_reported_candidate_cutoff_utc": row.get("candidate_cutoff_utc"),
                       "diagnostic_cutoff_et": cutoff_local.isoformat(), "diagnostic_cutoff_utc": cutoff.isoformat(),
                       "manifest_url": f"{BASE}/{cutoff:%Y-%m-%d/%H/%Y-%m-%dT%H}.manifest.json"})
    return output, {"inventory_file_sha256": digest(inventory), "inventory_receipt_sha256": digest(receipt_payload),
                    "rule_transition_file_sha256": digest(rule_evidence), "operative_clause_sha256": rule_hash}


def file_record(entry):
    return {"file": entry["file"], "role": entry["role"], "category": "crypto",
            "sub_tag": entry.get("sub_tag"), "part": entry.get("part"),
            "bytes": entry["size"], "sha256": entry["sha256"]}


def file_totals(files):
    return {"published_crypto_lean_bytes": sum(f["bytes"] for f in files if f["role"] == "lean"),
            "published_crypto_provenance_bytes": sum(f["bytes"] for f in files if f["role"] == "provenance"),
            "published_crypto_total_bytes": sum(f["bytes"] for f in files)}


def use_prior(row):
    payload = (PRIOR / "completion.json").read_bytes()
    receipt = json.loads(payload)
    roster = json.loads(read_bound(PRIOR, receipt, "roster.json"))
    if (receipt["status"] != "completed" or receipt["manifest_url"] != row["manifest_url"]
            or receipt["window_utc"][0] != row["diagnostic_cutoff_utc"]
            or roster["event_slug"] != row["event_slug"]
            or sorted(m["condition_id"] for m in roster["markets"]) != row["condition_ids"]):
        raise ValueError("Prior manifest/rule receipt does not match the fixed date and conditions")
    metadata = receipt["source_object_metadata"]
    lean = [{"file": Path(urlsplit(receipt["archive_url"]).path).name, "role": "lean", "category": "crypto",
             "sub_tag": None, "part": None, "bytes": int(metadata["content-length"]),
             "sha256": metadata["x-bz-info-sha256"]}]
    return {"manifest_state": "prior_crypto_lean_confirmed_provenance_unbound", "manifest_source": "reused_prior_receipt",
            "prior_receipt_sha256": digest(payload), "http_status": None,
            "manifest_generation": receipt["manifest_generation"], "manifest_sha256": receipt["manifest_sha256"],
            "crypto_files": lean, "published_crypto_lean_bytes": lean[0]["bytes"],
            "published_crypto_provenance_bytes": None, "published_crypto_total_bytes": None,
            "unknown_reason": "The prior receipt binds the lean file and manifest identity only; no new request was made."}


def get_manifest(row):
    process = subprocess.run(["curl", "--silent", "--show-error", "--max-time", "15", "--max-filesize",
                              str(MAX_MANIFEST_BYTES), "--dump-header", "/dev/stderr", row["manifest_url"]],
                             capture_output=True, check=False)
    report = process.stderr.decode("iso-8859-1")
    statuses = re.findall(r"^HTTP/\S+ (\d{3})", report, re.MULTILINE)
    status = int(statuses[-1]) if statuses else None
    result = {"manifest_source": "public_manifest_get", "http_status": status, "manifest_generation": None,
              "manifest_sha256": None, "crypto_files": [], "published_crypto_lean_bytes": None,
              "published_crypto_provenance_bytes": None, "published_crypto_total_bytes": None,
              "unknown_reason": None, "manifest_response_bytes": len(process.stdout)}
    if status in (401, 403, 429):
        return {**result, "manifest_state": "access_limited", "unknown_reason": f"HTTP {status}"}, True
    if process.returncode:
        return {**result, "manifest_state": "request_failed",
                "unknown_reason": f"curl exit {process.returncode}"}, False
    if status != 200:
        state = "manifest_not_found" if status == 404 else "unexpected_http_status"
        return {**result, "manifest_state": state, "unknown_reason": f"HTTP {status}"}, False
    try:
        payload = json.loads(process.stdout)
        hour = datetime.fromisoformat(row["diagnostic_cutoff_utc"]).strftime("%Y-%m-%dT%H")
        hour_fields = [str(payload.get(key, "")).replace(" ", "T")[:13] for key in ("hour", "hour_utc")]
        if hour not in hour_fields or not payload["generation"]:
            raise ValueError("Manifest hour or generation differs")
        files = [file_record(entry) for entry in payload["files"]
                 if entry.get("category") == "crypto" and entry.get("role") in ("lean", "provenance")]
        if (any(not f["file"].startswith(f"{hour}.") or type(f["bytes"]) is not int or f["bytes"] <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", f["sha256"]) for f in files)
                or len({f["file"] for f in files}) != len(files)):
            raise ValueError("Unexpected crypto file entry")
        sets = {role: Counter((f["sub_tag"], f["part"]) for f in files if f["role"] == role)
                for role in ("lean", "provenance")}
        paired = bool(files) and sets["lean"] == sets["provenance"] and all(
            count == 1 for count in sets["lean"].values())
    except (ValueError, KeyError, TypeError) as error:
        return {**result, "manifest_state": "manifest_unverified",
                "unknown_reason": f"{type(error).__name__}: {error}"}, False
    state = "published_crypto_pair" if paired else ("published_crypto_pair_incomplete" if files else "no_crypto_listed")
    return {**result, **file_totals(files), "manifest_state": state, "manifest_generation": payload["generation"],
            "manifest_sha256": digest(process.stdout), "crypto_files": files}, False


def run(folder):
    folder.mkdir(parents=True, exist_ok=False)
    roster, hashes = fixed_roster()
    rows = []
    stopped = False
    failures = 0
    live_requests = 0
    for row in roster:
        if row["event_date_et"] == END.isoformat():
            result = use_prior(row)
        elif stopped:
            result = {"manifest_state": "unvisited_after_stop", "manifest_source": None, "http_status": None,
                      "manifest_generation": None, "manifest_sha256": None, "crypto_files": [],
                      "published_crypto_lean_bytes": None, "published_crypto_provenance_bytes": None,
                      "published_crypto_total_bytes": None, "unknown_reason": "Earlier manifest requests stopped."}
        else:
            if live_requests:
                sleep(INTERVAL_SECONDS)
            result, stop_for_limit = get_manifest(row)
            live_requests += 1
            failed = result["manifest_state"] == "request_failed" or (result.get("http_status") or 0) >= 500
            failures = failures + 1 if failed else 0
            stopped = stop_for_limit or failures >= 2
        rows.append({**row, **result})
    path = folder / "date_coverage.jsonl"
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))
    report = {"recorded_at_utc": datetime.now(UTC).isoformat(),
              "scope": {"first_et_date": str(START), "last_et_date": str(END), "local_cutoff": "06:00 America/New_York"},
              "status": "partial_after_stop" if stopped else "completed_availability_check",
              "days": len(rows), "live_manifest_requests": live_requests, "seconds_between_live_requests": INTERVAL_SECONDS,
              "upstream_receipts": hashes, "manifest_states": dict(Counter(row["manifest_state"] for row in rows)),
              "roster_states": dict(Counter(row["market_rule_status"] for row in rows)),
              "utc_cutoff_hour_counts": dict(Counter(row["diagnostic_cutoff_utc"][11:13] for row in rows)),
              "dated_conditions": sum(len(row["condition_ids"]) for row in rows),
              "new_gamma_requests": 0, "parquet_data_bytes_fetched": 0, "settlement_outcomes_read": False,
              "strategy_runs": 0, "formal_date_selection": False, "source_docs": [FORMAT],
              "limits": ["This is a fixed archive-period inventory, not a selected inference or evaluation window.",
                         "A published file listing and advertised bytes do not establish presence, valid depth, executable liquidity or market-level completeness.",
                         "A 404 gives the public manifest response only, not proof that a collector had no data.",
                         "No new contract rules were collected. The cohort uses the already-bound later clause and static IDs.",
                         "The contract rule names the final close price; no candle-key, data-availability or settlement timestamp is inferred.",
                         "The publisher may regenerate the hour, so reuse requires the retained generation and hash."],
              "runner_sha256": digest(Path(__file__).read_bytes()), "files_sha256": {path.name: digest(path.read_bytes())}}
    write_json(folder / "completion.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_later_v31_manifest_coverage_20261126")
    run(parser.parse_args().output)
