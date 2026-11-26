import argparse
import json
import re
import subprocess
from collections import Counter
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlencode
from zoneinfo import ZoneInfo


DATES = ("2026-04-30", "2026-05-06", "2026-05-12")
URL = "https://api.telonex.io/v1/availability/polymarket"
CHANNEL = "book_snapshot_full"
SEED = "23449353131974161732523870292333170466257573546531573923122890951531159749221"
INTERVAL_SECONDS = 0.5
ACCESS_BLOCKS = {401, 403, 429}
SHANGHAI = ZoneInfo("Asia/Shanghai")
PREVIOUS_LOOKUPS = {
    "bitcoin-above-76k-on-april-30": (
        "2026-04-23", "2026-05-01", SEED,
        "23425401284403919602339651961969930631596697416103709022616115912419476610998",
    ),
    "bitcoin-above-76k-on-may-6": (
        "2026-04-29", "2026-05-07",
        "46281795527589429441614575969853985902239182436371494710832515286143463420418",
        "105051208521755576317236505247591843633240797126681939550505402308659583083094",
    ),
    "bitcoin-above-76k-on-may-12": (
        "2026-05-05", "2026-05-13",
        "86067606219539185440795457921021535576415847602548310121817958475424128365748",
        "32357403692139110136992347369006965497928368500991566667388029750066521886209",
    ),
}


def digest(payload):
    return sha256(payload).hexdigest()


def read_bound(root, name):
    receipt = (root / "completion.json").read_bytes()
    content = (root / name).read_bytes()
    if digest(content) != json.loads(receipt)["files_sha256"][name]:
        raise ValueError(f"Source differs from its completion record: {root / name}")
    return content, {"path": str(root / name), "sha256": digest(content), "receipt_sha256": digest(receipt)}


def load_roster(quote_root, inventory_root):
    quote_bytes, quotes_source = read_bound(quote_root, "development_quote_coverage.json")
    inventory_bytes, inventory_source = read_bound(inventory_root, "v2-resolved/event_inventory.jsonl")
    quotes = json.loads(quote_bytes)
    inventory = [json.loads(line) for line in inventory_bytes.splitlines()]
    if quotes["development_only"] is not True or quotes["inventory_sha256"] != inventory_source["sha256"]:
        raise ValueError("Quote roster and V2 inventory are not bound to the same development evidence")
    if tuple(entry["event_date_et"] for entry in quotes["observations"]) != DATES:
        raise ValueError("Unexpected dates in the quote roster")
    events = {entry["event_date_et"]: entry for entry in inventory if entry["event_date_et"] in DATES}
    roster = {}
    for observed in quotes["observations"]:
        day, group = observed["event_date_et"], observed["event_group"]
        event = events[day]
        conditions = {item["condition_id"]: item["market_slug"] for item in event["contracts"]}
        pairs = Counter(row["condition_id"] for row in observed["assets"])
        if (event["event_slug"] != group
                or observed["candidate_cutoff_utc"] != event["candidate_cutoff_utc"]
                or len(conditions) != len(event["contracts"]) or len(conditions) != 11
                or set(conditions) != set(pairs) or set(pairs.values()) != {2}):
            raise ValueError(f"Invalid condition counts or cutoff for {day}")
        for row in observed["assets"]:
            condition, asset = row["condition_id"], row["asset_id"]
            if asset in roster or not re.fullmatch(r"[0-9]+", asset) or not re.fullmatch(r"0x[0-9a-f]{64}", condition):
                raise ValueError(f"Invalid or duplicate token ID in {group}")
            roster[asset] = {"event_date_et": day, "condition_id": condition,
                             "market_slug": conditions[condition], "asset_id": asset}
    if len(roster) != 66 or SEED not in roster:
        raise ValueError("Expected 66 immutable token IDs and the preselected verification token")
    return roster, {"quote_roster": quotes_source, "event_inventory": inventory_source}


def asset_lookup(target):
    url = URL + "?" + urlencode({"asset_id": target["asset_id"]})
    result = subprocess.run([
        "curl", "-sS", "--proto", "=https", "--max-time", "12", "--max-filesize", "20000",
        "-w", "\n%{http_code}", url,
    ], capture_output=True, check=False)
    body, _, status_bytes = result.stdout.rpartition(b"\n")
    status = int(status_bytes) if status_bytes.isdigit() else 0
    row = {**target, "lookup": "public_asset_id", "http_status": status, "verified_identity": False,
           "outcome_side": None, "full_depth_from_date": None, "full_depth_to_date": None,
           "target_date_in_full_depth_range": None}
    if result.returncode:
        return {**row, "result": f"curl_exit_{result.returncode}"}
    if status != 200:
        return {**row, "result": "catalog_not_found" if status == 404 else f"http_{status}"}
    try:
        data = json.loads(body)
        if (data["exchange"] != "polymarket" or data["market_id"].lower() != row["condition_id"]
                or data["asset_id"] != row["asset_id"] or data["slug"] != row["market_slug"]
                or data["outcome"] not in {"Yes", "No"}):
            return {**row, "result": "identity_mismatch"}
        row.update(verified_identity=True, outcome_side=data["outcome"])
        channel = data["channels"].get(CHANNEL)
        if channel is None:
            return {**row, "result": "full_depth_channel_unlisted", "target_date_in_full_depth_range": False}
        start = date.fromisoformat(channel["from_date"])
        end = date.fromisoformat(channel["to_date"])
        if start > end:
            return {**row, "result": "invalid_full_depth_range"}
        covered = start <= date.fromisoformat(row["event_date_et"]) <= end
        return {**row, "result": "catalog_identity_verified", "full_depth_from_date": start.isoformat(),
                "full_depth_to_date": end.isoformat(), "target_date_in_full_depth_range": covered}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {**row, "result": "invalid_availability_metadata"}


def earlier_checks(roster):
    rows = []
    for slug, (start, end, yes, no) in PREVIOUS_LOOKUPS.items():
        for side, token in (("Yes", yes), ("No", no)):
            target = roster[token]
            if slug != target["market_slug"] or not start <= target["event_date_et"] <= end:
                raise ValueError("Prior public slug check does not match the immutable roster")
            rows.append({**target, "lookup": "previous_observed_public_slug_outcome", "http_status": 200,
                         "verified_identity": True, "outcome_side": side, "full_depth_from_date": start,
                         "full_depth_to_date": end, "target_date_in_full_depth_range": True,
                         "result": "catalog_identity_verified"})
    return rows


def summary(targets, rows):
    sides = Counter((r["condition_id"], r["outcome_side"]) for r in rows if r["verified_identity"])
    ready_sides = Counter((r["condition_id"], r["outcome_side"]) for r in rows
                          if r["verified_identity"] and r["target_date_in_full_depth_range"] is True)
    conditions = {r["condition_id"] for r in targets}
    return {
        "roster_assets": len(targets), "roster_conditions": len(conditions), "assets_checked": len(rows),
        "exact_identity_matches": sum(r["verified_identity"] for r in rows),
        "exact_both_outcome_sides": sum(sides[(c, "Yes")] == sides[(c, "No")] == 1 for c in conditions),
        "assets_with_target_date_in_full_depth_range": sum(r["target_date_in_full_depth_range"] is True for r in rows),
        "conditions_with_both_outcome_dates_in_full_depth_range": sum(
            ready_sides[(c, "Yes")] == ready_sides[(c, "No")] == 1 for c in conditions
        ),
        "http_status_counts": dict(sorted(Counter(str(r["http_status"]) for r in rows).items())),
        "result_counts": dict(sorted(Counter(r["result"] for r in rows).items())),
    }


def stopped_run(roster, attempts, reason):
    rows = {row["asset_id"]: row for row in attempts if row["verified_identity"]}
    added = 0
    overlap = 0
    range_changes = 0
    for earlier in earlier_checks(roster):
        asset = earlier["asset_id"]
        live = rows.get(asset)
        if live is None:
            rows[asset] = earlier
            added += 1
        else:
            if live["outcome_side"] != earlier["outcome_side"]:
                raise ValueError("A repeated identity lookup disagreed about its token side")
            overlap += 1
            if any(live[k] != earlier[k] for k in ("full_depth_from_date", "full_depth_to_date")):
                range_changes += 1
    return list(rows.values()), {
        "status": reason, "terminal_response": attempts[-1], "terminal_http_status": attempts[-1]["http_status"],
        "live_metadata_requests": len(attempts), "live_metadata_unvisited": len(roster) - len(attempts),
        "unique_verified_asset_facts_retained": len(rows), "previous_checks_retained": added,
        "previous_checks_overlapping_live_facts": overlap, "catalog_range_changes_in_overlap": range_changes,
        "live_attempt_totals": summary(list(roster.values()), attempts),
    }


def audit(roster):
    started = monotonic()
    seed = asset_lookup(roster[SEED])
    print(f"Seed metadata check: {seed['http_status']} {seed['result']}", flush=True)
    if not seed["verified_identity"]:
        return stopped_run(roster, [seed], "asset_id_probe_not_supported_or_access_failed")
    rows = [seed]
    consecutive_failures = 0
    for asset, target in sorted(roster.items(), key=lambda pair: (pair[1]["event_date_et"], pair[0])):
        if asset == SEED:
            continue
        sleep(max(0.0, started + INTERVAL_SECONDS - monotonic()))
        started = monotonic()
        row = asset_lookup(target)
        rows.append(row)
        consecutive_failures = 0 if row["http_status"] in {200, 404} else consecutive_failures + 1
        if row["http_status"] in ACCESS_BLOCKS or consecutive_failures >= 3:
            return stopped_run(roster, rows, "stopped_at_access_limit_or_repeated_failures")
        if len(rows) % 11 == 0:
            print(f"Checked {len(rows)} / {len(roster)} public catalog identities", flush=True)
    return rows, {"status": "full_roster_checked", "live_metadata_requests": len(rows),
                  "live_metadata_unvisited": 0, "previous_checks_retained": 0}


def persist(output, roster, bindings, rows, run):
    ordered = sorted(rows, key=lambda row: (row["event_date_et"], row["market_slug"], row["asset_id"]))
    if len(ordered) != len({row["asset_id"] for row in ordered}):
        raise ValueError("Duplicate token facts in the result")
    payload = b"".join(json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n" for row in ordered)
    output.mkdir(parents=True, exist_ok=False)
    (output / "availability.jsonl").write_bytes(payload)
    now = datetime.now(UTC)
    runner = Path(__file__).resolve()
    record = {
        "recorded_at_utc": now.isoformat(), "recorded_at_shanghai": now.astimezone(SHANGHAI).isoformat(),
        "state": "public_catalog_metadata_only", "runner": str(runner), "runner_sha256": digest(runner.read_bytes()),
        "source_bindings": bindings, "run": run, "days_utc": DATES,
        "observed": summary(list(roster.values()), ordered),
        "by_date": {day: summary([row for row in roster.values() if row["event_date_et"] == day],
                                 [row for row in ordered if row["event_date_et"] == day]) for day in DATES},
        "provider_docs": {"catalog": "https://telonex.io/docs/api/availability",
                          "collection": "https://telonex.io/docs/exchanges/polymarket",
                          "downloads": "https://telonex.io/docs/api/download-endpoint",
                          "pricing": "https://telonex.io/pricing", "licence": "https://telonex.io/terms"},
        "limits": ["Full-depth dates are provider-reported channel ranges, not evidence of files or observations at a particular cutoff.",
                   "No continuity, tradeability, fee, fill, or historical participant receipt was evaluated.",
                   "The public endpoint returns date ranges without a key. Per-asset historical data is a separate service."],
        "raw_book_files_requested": 0, "raw_book_rows_read": 0, "outcomes_read": False,
        "paid_api_calls": 0, "accounts_created": 0, "trades_placed": 0, "formal_scoring_runs": 0,
        "minimum_request_interval_seconds": INTERVAL_SECONDS, "automatic_request_retries": 0,
        "files_sha256": {"availability.jsonl": digest(payload)},
    }
    (output / "completion.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": run["status"], "observed": record["observed"]}, sort_keys=True))


def main():
    parser = argparse.ArgumentParser()
    for name in ("quote-audit", "inventory", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(f"Refusing to overwrite existing output: {args.output}")
    roster, bindings = load_roster(args.quote_audit.resolve(), args.inventory.resolve())
    rows, run = audit(roster)
    persist(args.output, roster, bindings, rows, run)


if __name__ == "__main__":
    main()
