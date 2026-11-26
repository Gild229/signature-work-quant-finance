"""Build a label-free event clock and check candidate label-update dependencies."""

import argparse
import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path


EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def checked_path(folder, relative, receipt):
    path = folder / relative
    if digest(path) != receipt["files_sha256"][relative]:
        raise ValueError(f"Source file differs from audited receipt: {path}")
    return path


def utc_stamp(value):
    if not isinstance(value, str):
        raise ValueError("Expected an ISO timestamp string")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != UTC.utcoffset(None):
        raise ValueError(f"Expected explicitly UTC timestamp: {value}")
    return stamp.astimezone(UTC)


def read_json(file):
    return json.loads(file.read_text(encoding="utf-8"))


def build_development_clock(panel, coverage):
    pane = read_json(panel / "completion.json")
    cov = read_json(coverage / "completion.json")
    roster_file = checked_path(panel, "contracts.jsonl", pane)
    if digest(coverage / "completion.json") != read_json(
        checked_path(panel, "reconciliation.json", pane)
    )["upstream_coverage_receipt_sha256"]:
        raise ValueError("The panel refers to a different coverage version")
    by_group = defaultdict(list)
    roster = [json.loads(line) for line in roster_file.read_text(encoding="utf-8").splitlines()]
    for item in roster:
        by_group[item["event_group"]].append(item)
    result = []
    for relative in sorted(k for k in cov["files_sha256"] if k.startswith("days/") and k.endswith(".json")):
        item = read_json(checked_path(coverage, relative, cov))
        source = item["summary"]
        group = source["event_slug"]
        contracts = by_group.pop(group, [])
        if not contracts or len({r["condition_id"] for r in contracts}) != len(contracts):
            raise ValueError(f"Missing or duplicate contracts for event {group}")
        cutoffs = {utc_stamp(r["cutoff_utc"]) for r in contracts}
        if len(cutoffs) != 1:
            raise ValueError(f"Event group has several issue times: {group}")
        cutoff, = cutoffs
        candle = source["reference_candle"]
        ref_open = EPOCH + timedelta(microseconds=candle["open_timestamp_us"])
        ref_end = EPOCH + timedelta(microseconds=candle["close_timestamp_us"] + 1)
        if not (ref_end - ref_open == timedelta(minutes=1) and cutoff < ref_open):
            raise ValueError(f"Unexpected reference-candle interval for {group}")
        snapshot = item["gamma_source_text"].encode()
        if sha256(snapshot).hexdigest() != source["gamma_snapshot_sha256"]:
            raise ValueError(f"Gamma metadata hash mismatch for {group}")
        gamma = json.loads(snapshot)
        markets = {m["conditionId"]:m for m in gamma["markets"]}
        if (gamma["slug"] != group or len(markets) != len(gamma["markets"])
                or markets.keys() != {r["condition_id"] for r in contracts}):
            raise ValueError(f"Gamma market IDs and input roster differ for {group}")
        closure_times = []
        for market in markets.values():
            if utc_stamp(market["endDate"]) != ref_open:
                raise ValueError(f"Gamma planned endpoint and reference open disagree for {group}")
            value = market.get("closedTime")
            if value is not None:
                closure_times.append(utc_stamp(value))
        complete_closure = max(closure_times) if len(closure_times) == len(markets) else None
        result.append({
            "event_group": group,
            "dependence_group": f"binance_spot_btcusdt_1m_close@{ref_open.isoformat()}",
            "decision_time_utc": cutoff.isoformat(),
            "reference_open_utc": ref_open.isoformat(),
            "outcome_not_before_utc": ref_end.isoformat(),
            "event_date_et": source["event_date_et"],
            "contracts": len(contracts),
            "archived_gamma_closed_time_count": len(closure_times),
            "archived_gamma_earliest_closed_time_utc": min(closure_times).isoformat() if closure_times else None,
            "archived_gamma_full_group_closed_time_utc": complete_closure.isoformat() if complete_closure else None,
            "outcome_availability_utc": None,
            "outcome_availability_evidence": None,
            "data_role": "previously_inspected_development",
        })
    if by_group:
        raise ValueError("Some input groups have no audited reference candle")
    return sorted(result, key=lambda item: item["decision_time_utc"])


def verify_update_dependencies(clock, evidence, dependencies):
    """Validate timing structurally; the evidence references still require review."""
    groups = {row["event_group"]: row for row in clock}
    if len(groups) != len(clock):
        raise ValueError("Duplicate clock event group")
    available = {}
    for item in evidence:
        if set(item) != {"source_event_group", "available_at_utc", "evidence_basis", "evidence_sha256"}:
            raise ValueError("Unexpected fields in outcome-availability record")
        name = item["source_event_group"]
        if name not in groups or name in available:
            raise ValueError(f"Unknown or repeated available label group: {name}")
        if (not isinstance(item["evidence_basis"], str) or not item["evidence_basis"].strip()
                or not isinstance(item["evidence_sha256"], str) or not SHA256.fullmatch(item["evidence_sha256"])):
            raise ValueError(f"Outcome availability lacks an evidence reference: {name}")
        at = utc_stamp(item["available_at_utc"])
        if at < utc_stamp(groups[name]["outcome_not_before_utc"]):
            raise ValueError(f"Outcome timestamp predates the end of its reference candle: {name}")
        available[name] = at

    seen = set()
    for row in dependencies:
        if set(row) != {"forecast_event_group", "source_event_group"}:
            raise ValueError("Unexpected fields in update dependency")
        target, source = row["forecast_event_group"], row["source_event_group"]
        if target not in groups or source not in groups or (target, source) in seen:
            raise ValueError("Unknown or repeated update dependency")
        seen.add((target, source))
        if groups[target]["dependence_group"] == groups[source]["dependence_group"]:
            raise ValueError("A forecast cannot update from its own shared settlement outcome")
        if source not in available or available[source] >= utc_stamp(groups[target]["decision_time_utc"]):
            raise ValueError(f"Missing or late outcome evidence for {source} before decision {target}")
    return {"dependency_checks_passed": len(seen), "availability_attestations_structurally_checked": len(available),
            "external_evidence_verified": False}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--panel", type=Path, required=True)
    cli.add_argument("--prior-coverage", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    clock = build_development_clock(args.panel, args.prior_coverage)
    proxy_overlaps = []
    for i, group in enumerate(clock):
        value = group["archived_gamma_full_group_closed_time_utc"]
        if value is None:
            continue
        proxy = utc_stamp(value)
        skipped = [later["event_date_et"] for later in clock[i+1:]
                   if utc_stamp(later["decision_time_utc"]) <= proxy]
        if skipped:
            proxy_overlaps.append({"source_event_date_et": group["event_date_et"], "later_cutoff_dates_et": skipped})
    args.output.mkdir(parents=True)
    with (args.output / "development_clock.jsonl").open("x", encoding="utf-8") as f:
        for row in clock:
            f.write(json.dumps(row) + "\n")
    report = {
        "recorded_utc": datetime.now(UTC).isoformat(),
        "role": "development-only reference clock with no outcome values",
        "parent_panel_receipt_sha256": digest(args.panel / "completion.json"),
        "prior_coverage_receipt_sha256": digest(args.prior_coverage / "completion.json"),
        "event_groups": len(clock), "contracts": sum(x["contracts"] for x in clock),
        "contracts_with_archived_gamma_closed_time": sum(x["archived_gamma_closed_time_count"] for x in clock),
        "groups_with_verified_outcome_availability": sum(x["outcome_availability_utc"] is not None for x in clock),
        "later_cutoffs_before_full_group_gamma_closure_proxy": proxy_overlaps,
        "limits": ["Candle end is a physical lower bound, not proof of when an input was received.",
                   "Current Gamma archived closure metadata is only a retrospective diagnostic.",
                   "A declared evidence reference can pass structural checks without proving historical availability.",
                   "No outcome values, model fits, strategy actions or scores were produced."]}
    (args.output / "timing_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
