from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
INTAKE_PATH = HERE / "91_intake_polymarket_nov21_24_direct_ladders.py"
INTAKE = runpy.run_path(str(INTAKE_PATH))
ROOT = INTAKE["ROOT"]
OUTPUT = ROOT / "polymarket_nov21_24_common_execution_evidence_20261126"
EVENTS = ROOT / "polymarket_nov21_24_shared_development_events_20261126"
TRANSPORT = ROOT / "polymarket_nov21_24_shared_market_transport_20261126"
CONTINUITY = ROOT / "polymarket_nov21_24_v31_continuity_20261126"
PROVENANCE = ROOT / "polymarket_nov21_24_late_book_witnesses_20261126"
VALID = "direct_ladder_converted"
ARMS = {"agent", "kalman"}


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("Require an explicit UTC clock")
    return stamp.astimezone(UTC)


def key(row):
    return row["manifest_generation"], row["row_ordinal"]


def independent_readiness(event, commitments):
    if not commitments:
        return None, "both_arm_readiness_unverified"
    if set(commitments) != ARMS:
        raise ValueError("Require a committed readiness record for both methods")
    cutoff = utc(event["decision_time_utc"])
    latest = []
    for entry in commitments.values():
        if (entry["event_group"] != event["event_group"] or entry["packet_sha256"] != event["packet_sha256"]
                or entry["transport_sha256"] != event["transport_sha256"]
                or entry["time_basis"] != "counterfactual_event_utc"):
            raise ValueError("A method commitment used a different input or clock basis")
        submitted, ready = (utc(entry[name]) for name in ("request_committed_utc", "response_validated_utc"))
        if not cutoff <= submitted <= ready:
            raise ValueError("A method output predates the shared information or request commitment")
        latest.append(ready)
    return max(latest), "both_arm_counterfactual_readiness_supplied"


def available_snapshot_pair(records, condition_assets):
    if any(row["asset_id"] not in condition_assets for row in records):
        raise ValueError("Observed snapshot index includes an unbound token")
    grouped = defaultdict(list)
    for row in records:
        grouped[row["asset_id"]].append(row)
    if any(len(group) != 1 for group in grouped.values()):
        return None, "ambiguous_token_record_at_observation_time"
    if set(grouped) != set(condition_assets):
        return None, "no_exact_observation_of_both_native_tokens"
    pair = {side: grouped[token][0] for token, side in condition_assets.items()}
    if any(record["intake_status"] != VALID for record in pair.values()):
        return None, "one_or_both_exact_native_ladders_invalid"
    return pair, "two_exact_valid_native_ladders"


def snapshot_clock_check(event, at, deadline, commitments=None):
    cutoff = utc(event["decision_time_utc"])
    if not cutoff <= at < deadline:
        return "outside_explicit_snapshot_window"
    ready, status = independent_readiness(event, commitments)
    if ready is None:
        return status
    if not ready < at:
        return "snapshot_not_strictly_after_both_methods_ready"
    return "clock_passed_for_snapshot_diagnostic_only"


def arbitrary_arrival_check(event, arrives, deadline, continuity, commitments=None):
    if not utc(event["decision_time_utc"]) <= arrives < deadline:
        return "outside_explicit_arrival_window"
    ready, status = independent_readiness(event, commitments)
    if ready is not None and arrives < ready:
        return "arrival_precedes_method_readiness"
    if not continuity["continuous_arrival_book_verified"]:
        return "authenticated_continuous_arrival_state_unavailable"
    return status if ready is None else "authenticated_replay_adapter_required"


def provenance_status(pair, observations):
    yes, no = (observations.get(key(pair[side])) for side in ("yes", "no"))
    if not yes or not no or any(row["witness_status"] != "exact_provenance_join" for row in (yes, no)):
        return "retained_witness_unverified"
    if any(not row["source_witness"] or type(row["is_primary_copy"]) is not bool for row in (yes, no)):
        raise ValueError("An authenticated witness row has an invalid recorder field")
    if yes["source_witness"] != no["source_witness"]:
        return "different_retained_witnesses"
    if yes["is_primary_copy"] != no["is_primary_copy"]:
        raise ValueError("The same retained recorder has inconsistent primary flags in one archive hour")
    if yes["is_primary_copy"]:
        return "same_primary_retained_witness"
    return "same_nonprimary_retained_witness"


def checked_json(directory, filename, bindings):
    payload, _ = INTAKE["bound"](directory, filename, bindings)
    return json.loads(payload)


def check_fixtures(event, known_pair, condition_assets, archive_clock):
    delta = timedelta(milliseconds=1)
    ready_at = archive_clock - delta
    commits = {arm: {"event_group": event["event_group"], "packet_sha256": event["packet_sha256"],
                    "transport_sha256": event["transport_sha256"], "time_basis": "counterfactual_event_utc",
                    "request_committed_utc": event["decision_time_utc"],
                    "response_validated_utc": ready_at.isoformat()} for arm in ARMS}
    valid = [known_pair["yes"], known_pair["no"]]
    deadline = archive_clock + delta
    checks = {
        "ready_before_snapshot": snapshot_clock_check(event, archive_clock, deadline, commits) ==
        "clock_passed_for_snapshot_diagnostic_only",
        "readiness_tie": snapshot_clock_check(event, ready_at, deadline, commits) ==
        "snapshot_not_strictly_after_both_methods_ready",
        "exclusive_end": snapshot_clock_check(event, deadline, deadline, commits) == "outside_explicit_snapshot_window",
        "absent_readiness": snapshot_clock_check(event, archive_clock, deadline) == "both_arm_readiness_unverified",
        "one_missing_token": available_snapshot_pair(valid[:1], condition_assets)[0] is None,
        "invalid_competing_row": available_snapshot_pair([*valid, {**valid[0], "intake_status": "invalid"}],
                                                         condition_assets)[1] == "ambiguous_token_record_at_observation_time",
        "no_fallback_at_fixed_arrival": arbitrary_arrival_check(event, archive_clock, deadline,
            {"continuous_arrival_book_verified": False}, commits) == "authenticated_continuous_arrival_state_unavailable",
    }
    wrong = {**commits, "agent": {**commits["agent"], "packet_sha256": "0" * 64}}
    try:
        snapshot_clock_check(event, archive_clock, deadline, wrong)
    except ValueError:
        checks["same_method_packet_identity_enforced"] = True
    if len(checks) != 8 or not all(checks.values()):
        raise ValueError("An artificial clock or shared book control failed")
    return checks


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    bindings = {}
    events = checked_json(EVENTS, "event_index.json", bindings)["events"]
    transports = checked_json(TRANSPORT, "transport_and_capacity_by_event.json", bindings)
    continuity = checked_json(CONTINUITY, "hour_continuity.json", bindings)
    rows, _ = INTAKE["bound"](PROVENANCE, "witness_index.jsonl", bindings)
    provenance = INTAKE["keyed"]([json.loads(line) for line in rows.splitlines()], key)
    INTAKE["bound"](INTAKE["OUTPUT"], INTAKE["INDEX_FILE"], bindings)
    ledger = INTAKE["load_intake"]()
    if provenance.keys() != ledger.index.keys():
        raise ValueError("The witness index and the native ladder source keys differ")
    by_day = INTAKE["keyed"](events, lambda row: row["event_date_et"])
    by_transport = INTAKE["keyed"](transports, lambda row: row["event_date_et"])
    by_continuity = INTAKE["keyed"](continuity, lambda row: row["event_date_et"])
    if not by_day.keys() == by_transport.keys() == by_continuity.keys():
        raise ValueError("The continuity and common market input scopes differ")
    records = defaultdict(list)
    for row in ledger.index.values():
        records[row["event_date_et"], utc(row["received_at_utc"]), row["condition_id"]].append(row)
    output, summary, fixture = [], [], None
    for day, event in by_day.items():
        transport = by_transport[day]
        if transport["source_packet_sha256"] != event["packet_sha256"]:
            raise ValueError("Transport is not bound to the event packet")
        event = {**event, "transport_sha256": transport["transport_sha256"]}
        tokens = defaultdict(dict)
        for (condition, asset), info in ledger.tokens.items():
            if info["event_date_et"] == day:
                tokens[condition][asset] = info["outcome"]
        if len(tokens) != event["condition_count"] or any(set(assets.values()) != {"yes", "no"} for assets in tokens.values()):
            raise ValueError("Common event and native book token rosters differ")
        maximum, categories = defaultdict(set), Counter()
        for (observed_day, at, condition), group in sorted(records.items()):
            if observed_day != day:
                continue
            assets = tokens[condition]
            multiplicity = Counter(row["asset_id"] for row in group)
            maximum[at].update(row["asset_id"] for row in group
                               if row["intake_status"] == VALID and multiplicity[row["asset_id"]] == 1)
            pair, status = available_snapshot_pair(group, assets)
            if pair is None:
                continue
            for row in pair.values():
                if (ledger.book(*key(row)).captured_at != at or provenance[key(row)]["source_record_sha256"] !=
                        row["source_record_sha256"]):
                    raise ValueError("Retained book ladder or witness cannot bind to this exact observation")
            category = provenance_status(pair, provenance)
            categories[category] += 1
            if fixture is None:
                fixture = check_fixtures(event, pair, assets, at)
            output.append({"event_date_et": day, "condition_id": condition, "archive_observation_time_utc": at.isoformat(),
                           "observed_native_pair_status": status, "retained_witness_status": category,
                           "source_rows": {side: {"manifest_generation": row["manifest_generation"],
                                                  "row_ordinal": row["row_ordinal"],
                                                  "source_record_sha256": row["source_record_sha256"]}
                                           for side, row in pair.items()},
                           "shared_packet_sha256": event["packet_sha256"], "shared_transport_sha256": event["transport_sha256"],
                           "method_readiness_authenticated": False, "order_arrival_authenticated": False})
        max_tokens = max(map(len, maximum.values()), default=0)
        total_tokens = sum(map(len, tokens.values()))
        summary.append({"event_date_et": day, "roster_tokens": total_tokens, "maximum_valid_tokens_at_one_observed_ms": max_tokens,
                        "event_wide_exact_observed_book_context": max_tokens == total_tokens,
                        "exact_condition_pair_observations": sum(categories.values()), "pair_witness_status_counts": dict(categories),
                        "authenticated_continuous_arrival_state_available": by_continuity[day]["continuous_arrival_book_verified"],
                        "method_readiness_authenticated": False, "returns_available": False})
    if fixture is None:
        raise ValueError("No legitimate observed pair exists to exercise the clock controls")
    OUTPUT.mkdir()
    dest = OUTPUT / "observed_pair_source_keys.jsonl"
    dest.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in output))
    tab = OUTPUT / "shared_execution_evidence_by_event.json"
    tab.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    digest = lambda path: sha256(path.read_bytes()).hexdigest()
    receipt = {"status": "archived_quote_evidence_check_completed", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "development_events": len(summary), "exact_condition_pair_observations": len(output),
               "fully_observed_event_contexts_at_a_single_ms": sum(row["event_wide_exact_observed_book_context"] for row in summary),
               "clocked_arrival_contexts_authenticated": sum(row["authenticated_continuous_arrival_state_available"] for row in summary),
               "artificial_controls": fixture, "runner_sha256": digest(Path(__file__)),
               "intake_runner_sha256": digest(INTAKE_PATH), "input_files_sha256": bindings,
               "files_sha256": {path.name: digest(path) for path in (dest, tab)},
               "model_calls": 0, "orders_simulated": 0, "strategy_returns_calculated": False, "outcomes_read": False,
               "limits": "Retained-time quote evidence for possible paired sensitivity. No admissible arbitrary-arrival fill or all-condition event cash comparison established. Clock controls use artificial readiness."}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
