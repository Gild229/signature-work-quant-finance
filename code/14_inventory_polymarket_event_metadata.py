"""Inventory dated BTC threshold events using metadata fields only."""

import argparse
import json
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo


ARCHIVES = {
    "v1": ("TimeSeventeen/Polymarket-v1", "62f49f613b7bacbdbea80768644db8a965c1de96"),
    "v2": ("TimeSeventeen/Polymarket-v2", "5b1b9153fb6505e4345896dea5d5236c5dbbbf09"),
}
GAMMA = "https://gamma-api.polymarket.com/events/slug"
NY = ZoneInfo("America/New_York")
CONDITION_ID = re.compile(r"0x[0-9a-fA-F]{64}\Z")


def public_json(url, max_bytes=2_000_000):
    reply = subprocess.run(
        ["curl", "-sSL", "--max-time", "18", "--max-filesize", str(max_bytes),
         "--write-out", "\n%{http_code}", url],
        capture_output=True, check=False,
    )
    if reply.returncode:
        return None, f"transport_error_{reply.returncode}"
    payload, status = reply.stdout.rsplit(b"\n", 1)
    if status != b"200":
        return None, f"http_{status.decode()}"
    try:
        doc = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "invalid_json"
    if not isinstance(doc, dict):
        return None, "unexpected_json_type"
    return doc, "http_200"


def rule_clause(description):
    return " ".join(description.partition("\n\n")[0].split()) if isinstance(description, str) else ""


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def iso(value):
    return value.isoformat() if value is not None else None


def pick_market_fields(market, reference, start, cutoff, expected_rule):
    condition = market.get("conditionId")
    valid_id = isinstance(condition, str) and CONDITION_ID.fullmatch(condition) is not None
    strike = None
    raw_strike = market.get("groupItemTitle")
    if isinstance(raw_strike, str):
        try:
            candidate = Decimal(raw_strike.replace(",", "").strip())
            if candidate.is_finite() and candidate > 0:
                strike = candidate.normalize()
        except InvalidOperation:
            pass
    listing = timestamp(market.get("startDate"))
    planned_end = timestamp(market.get("endDate"))
    accepting_since = timestamp(market.get("acceptingOrdersTimestamp"))
    clause = rule_clause(market.get("description"))
    names = market.get("outcomes")
    if isinstance(names, str):
        try:
            names = json.loads(names)
        except json.JSONDecodeError:
            names = None
    tests = {
        "missing_or_invalid_condition_id": valid_id,
        "missing_or_invalid_strike": strike is not None,
        "not_standard_yes_no": names == ["Yes", "No"] and market.get("negRisk") is False,
        "different_operative_settlement_clause": clause == expected_rule,
        "market_reference_time_mismatch": planned_end == reference,
        "market_not_listed_before_candidate_cutoff": listing is not None and listing < cutoff,
    }
    return {
        "market_id": str(market["id"]) if market.get("id") is not None else None,
        "market_slug": market.get("slug"),
        "condition_id": condition.lower() if valid_id else None,
        "strike_usdt": format(strike, "f") if strike is not None else None,
        "listing_metadata_utc": iso(listing),
        "accepting_orders_metadata_utc": iso(accepting_since),
        "planned_end_metadata_utc": iso(planned_end),
        "listed_after_window_start": listing is not None and listing > start,
        "operative_clause_sha256": sha256(clause.encode()).hexdigest() if clause else None,
        "metadata_issues": [key for key, condition_ok in tests.items() if not condition_ok],
    }


def inspect_day(day, archives, expected_rule, development_dates, preliminary=None):
    reference = datetime.combine(day, time(12), NY).astimezone(UTC)
    cutoff = reference - timedelta(hours=6)
    start = cutoff - timedelta(hours=6)
    slug = f"bitcoin-above-on-{day.strftime('%B').lower()}-{day.day}"
    archive = f"daily_aligned/{day:%Y_%m_%d}.parquet"
    attempts = []
    if preliminary is not None:
        if (preliminary["gamma_fetch_status"] != "http_404" and
                "event_identity_or_reference_time_mismatch" not in preliminary["event_metadata_issues"]):
            return preliminary
        attempts.append({"url": preliminary["gamma_url"], "status": preliminary["gamma_fetch_status"],
                         "event_metadata_issues": preliminary["event_metadata_issues"]})
        slug = f"{slug}-{day.year}"
    source = f"{GAMMA}/{slug}"
    event, status = public_json(source)
    issues = []
    roster = []
    if event is None:
        issues.append(status)
    else:
        if event.get("slug") != slug or timestamp(event.get("endDate")) != reference:
            issues.append("event_identity_or_reference_time_mismatch")
        if event.get("negRisk") is not False:
            issues.append("event_not_standard_binary_group")
        markets = event.get("markets")
        if not isinstance(markets, list) or not markets or any(not isinstance(m, dict) for m in markets):
            issues.append("missing_market_roster")
        else:
            roster = [pick_market_fields(m, reference, start, cutoff, expected_rule) for m in markets]
            identifiers = [r["condition_id"] for r in roster if r["condition_id"] is not None]
            strikes = [r["strike_usdt"] for r in roster if r["strike_usdt"] is not None]
            if len(identifiers) != len(set(identifiers)):
                issues.append("duplicate_condition_id_within_event")
            if len(strikes) != len(set(strikes)):
                issues.append("duplicate_strike_within_event")
    if archive not in archives:
        issues.append("archive_shard_unlisted")
    market_issues = Counter(issue for row in roster for issue in row["metadata_issues"])
    return {
        "event_date_et": str(day),
        "event_slug": slug,
        "gamma_url": source,
        "gamma_fetch_status": status,
        "prior_slug_attempts": attempts,
        "expected_reference_open_utc": iso(reference),
        "candidate_cutoff_utc": iso(cutoff),
        "candidate_window_start_utc": iso(start),
        "archive_file": archive,
        "archive_shard_listed": archive in archives,
        "already_inspected_development_date": str(day) in development_dates,
        "listed_contract_count": len(roster),
        "event_metadata_issues": issues,
        "contract_issue_counts": dict(market_issues),
        "metadata_ready": bool(roster) and not issues and not market_issues,
        "contracts": roster,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--archive", choices=ARCHIVES, required=True)
    parser.add_argument("--prior-coverage", required=True, type=Path)
    parser.add_argument("--preliminary", type=Path,
                        help="Preserve a prior unqualified-slug pass and check year-qualified alternatives for identity failures")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    span = (args.end - args.start).days + 1
    if not 1 <= span <= 240 or args.output.exists():
        parser.error("Use a new output path and a date span of 1–240 days")

    receipt_file = args.prior_coverage / "completion.json"
    receipt = json.loads(receipt_file.read_bytes())
    previous_days = set()
    clauses = set()
    for file in sorted((args.prior_coverage / "days").glob("*.json")):
        relative = str(file.relative_to(args.prior_coverage))
        content = file.read_bytes()
        if sha256(content).hexdigest() != receipt["files_sha256"][relative]:
            raise ValueError(f"Previous evidence hash mismatch: {file}")
        prior = json.loads(content)
        previous_days.add(prior["summary"]["event_date_et"])
        gamma = json.loads(prior["gamma_source_text"])
        clauses.update(rule_clause(m.get("description")) for m in gamma["markets"])
    if len(clauses) != 1 or not next(iter(clauses)):
        raise ValueError("Cannot identify one operative clause from the previous development cohort")
    expected_rule, = clauses

    dataset_id, revision = ARCHIVES[args.archive]
    metadata_url = f"https://huggingface.co/api/datasets/{dataset_id}/revision/{revision}"
    dataset, status = public_json(metadata_url, max_bytes=10_000_000)
    if dataset is None or dataset.get("sha") != revision or not isinstance(dataset.get("siblings"), list):
        raise ValueError(f"Cannot read the pinned Hugging Face file index ({status})")
    archives = {row["rfilename"] for row in dataset["siblings"]
                if isinstance(row.get("rfilename"), str) and row["rfilename"].startswith("daily_aligned/")}
    days = [args.start + timedelta(days=i) for i in range(span)]
    preliminary = {}
    if args.preliminary:
        old = json.loads((args.preliminary / "coverage.json").read_bytes())
        if (old["archive_revision"] != revision or old["sample_bounds_et"] != [str(args.start), str(args.end)]
                or old["operative_rule_clause"] != expected_rule
                or old["prior_coverage_receipt_sha256"] != sha256(receipt_file.read_bytes()).hexdigest()):
            raise ValueError("Preliminary scan differs in source, rule, or dates")
        with (args.preliminary / "event_inventory.jsonl").open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream]
        preliminary = {r["event_date_et"]: r for r in rows}
        if len(rows) != span or set(preliminary) != {str(d) for d in days}:
            raise ValueError("Preliminary scan lacks a unique row per calendar date")
    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(lambda d: inspect_day(d, archives, expected_rule, previous_days,
                                                          preliminary.get(str(d))), days))

    owners = Counter(m["condition_id"] for d in results if d["metadata_ready"] for m in d["contracts"])
    for d in results:
        if d["metadata_ready"] and any(owners[m["condition_id"]] > 1 for m in d["contracts"]):
            d["event_metadata_issues"].append("condition_id_reused_across_events")
            d["metadata_ready"] = False
    ready = [d for d in results if d["metadata_ready"]]
    expired = [d for d in ready if d["already_inspected_development_date"]]
    report = {
        "created_utc": datetime.now(UTC).isoformat(),
        "role": "metadata-only admission scout, with no split or endpoint chosen",
        "archive_dataset": dataset_id,
        "archive_revision": revision,
        "archive_metadata_url": metadata_url,
        "archive_listing_path_count": len(archives),
        "prior_coverage_receipt_sha256": sha256(receipt_file.read_bytes()).hexdigest(),
        "sample_bounds_et": [str(args.start), str(args.end)],
        "operative_rule_clause": expected_rule,
        "planned_days": len(results),
        "gamma_http_200": sum(d["gamma_fetch_status"] == "http_200" for d in results),
        "archive_shard_listed_days": sum(d["archive_shard_listed"] for d in results),
        "metadata_ready_days": len(ready),
        "metadata_ready_contracts": sum(d["listed_contract_count"] for d in ready),
        "ready_days_in_previous_development": len(expired),
        "ready_days_outside_previous_development": len(ready) - len(expired),
        "year_qualified_lookups": sum(bool(d.get("prior_slug_attempts")) for d in results),
        "year_qualified_metadata_ready": sum(bool(d.get("prior_slug_attempts")) for d in ready),
        "event_issue_counts": dict(Counter(k for d in results for k in d["event_metadata_issues"])),
        "contract_issue_counts": dict(sum((Counter(d["contract_issue_counts"]) for d in results), Counter())),
        "limits": ["Only market metadata was checked. Gamma outcome names may be read to verify binary semantics; outcome values and any trading fields are excluded from the extraction and outputs.",
                   "Pinned archive filenames are registration evidence only. No archive bodies or fills were loaded.",
                   "This is current metadata, not proof of historical availability, eligible trade coverage, or executable prices.",
                   "Dates outside the development cohort are only candidates; holdout status and statistical power are unverified."],
    }
    args.output.mkdir(parents=True)
    with (args.output / "event_inventory.jsonl").open("x", encoding="utf-8") as f:
        for row in results:
            f.write(json.dumps(row, allow_nan=False) + "\n")
    (args.output / "coverage.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
