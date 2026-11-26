import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
import runpy


HERE = Path(__file__).parent
common = runpy.run_path(str(HERE / "34_export_polymarket_benchmark_inputs.py"))
bridge_api = common["bridge_api"]
pairing = bridge_api["pairing"]
strict_json = common["strict_json"]
canonical = common["canonical"]
BUNDLE_FIELDS = {"schema", "input_ledger_id", "arm", "evidence_class", "events"}
EVENT_FIELDS = {"event_group", "input_sha256", "rows"}


def load_roster(shared, bridge):
    manifest_bytes, receipt, _ = bridge_api["read_bound"](shared, "local_pairing_manifest.json")
    manifest = strict_json(manifest_bytes)
    for name in ("prediction/decision_roster.jsonl", "prediction/prediction_input_binding.json"):
        bridge_api["read_bound"](bridge, name)
    sealed, roster = bridge_api["read_prepared"](bridge / "prediction")
    ledger_id = manifest["input_ledger_id"]
    if ledger_id != sealed["ledger_id"] or ledger_id != receipt["input_ledger_id"]:
        raise ValueError("The packet and bridge ledgers must agree")
    grouped = defaultdict(list)
    for row in roster:
        group, condition, cutoff = pairing["roster_key"](row, "decision_time_utc")
        grouped[group].append((group, condition, cutoff))
    events = {}
    for event in manifest["events"]:
        group = event["event_group"]
        if group in events or group not in grouped:
            raise ValueError("Unknown or repeated event in the packet manifest")
        name = event["file"]
        if name != f"event_{len(events)+1:03d}.json":
            raise ValueError("Unknown event packet filename")
        packet_bytes, _, packet_sha = bridge_api["read_bound"](shared, "inputs/" + name)
        cases = common["unpack_cases"](strict_json(packet_bytes))
        keys = grouped[group]
        if (packet_sha != event["file_sha256"] or event["cases"] != len(keys)
                or [case["case_id"] for case in cases] != list(event["case_to_condition"])
                or [key[1] for key in keys] != list(event["case_to_condition"].values())
                or {key[2] for key in keys} != {event["decision_time_utc"]}):
            raise ValueError("The event does not match its verified packet and bridge keys")
        events[group] = (packet_sha, set(keys))
    if events.keys() != grouped.keys():
        raise ValueError("The packet manifest must include every event of the sealed roster")
    return ledger_id, events


def validate_bundle(bundle, arm, ledger_id, expected, kind, actions):
    if (not isinstance(bundle, dict) or set(bundle) != BUNDLE_FIELDS
            or bundle["schema"] != "polymarket_offline_development_arm_v1"
            or bundle["input_ledger_id"] != ledger_id or bundle["arm"] != arm
            or bundle["evidence_class"] not in {"artificial_fixture", "declared_development_output"}
            or not isinstance(bundle["events"], list)):
        raise ValueError(f"{arm}: unexpected arm bundle or input binding")
    rows, seen = [], set()
    for event in bundle["events"]:
        if not isinstance(event, dict) or set(event) != EVENT_FIELDS or not isinstance(event["rows"], list):
            raise ValueError(f"{arm}: unexpected event bundle")
        group = event["event_group"]
        if group not in expected or group in seen:
            raise ValueError(f"{arm}: unknown or repeated event")
        packet_sha, keys = expected[group]
        if event["input_sha256"] != packet_sha:
            raise ValueError(f"{arm}: event packet identity differs")
        if {pairing["roster_key"](row, "decision_time_utc") for row in event["rows"]} != keys:
            raise ValueError(f"{arm}: keep a row for every event case, including abstentions and failures")
        if any(pairing["utc_time"](row["issued_at_utc"]) < pairing["utc_time"](row["decision_time_utc"])
               for row in event["rows"]):
            raise ValueError(f"{arm}: offline issuance cannot precede the historical cutoff")
        rows.extend(event["rows"])
        seen.add(group)
    if seen != expected.keys():
        raise ValueError(f"{arm}: every shared event needs a bundle")
    keys = set().union(*(event_keys for _, event_keys in expected.values()))
    return pairing["validate_arm"](rows, keys, ledger_id, arm, kind, actions)


def reconcile(shared, bridge, agent_bytes, quant_bytes, kind, actions=()):
    if (kind not in {"action", "probability"} or bool(actions) != (kind == "action")
            or len(actions) != len(set(actions))
            or not all(isinstance(value, str) and pairing["CODES"].fullmatch(value) for value in actions)):
        raise ValueError("Supply one output type and the action vocabulary if applicable")
    ledger_id, events = load_roster(shared, bridge)
    agent, quant = strict_json(agent_bytes), strict_json(quant_bytes)
    a, agent_method = validate_bundle(agent, "agent", ledger_id, events, kind, set(actions))
    q, quant_method = validate_bundle(quant, "quant", ledger_id, events, kind, set(actions))
    if agent_method == quant_method or agent["evidence_class"] != quant["evidence_class"]:
        raise ValueError("Compare distinct methods with the same declared evidence class")
    eligible = {key for key in a if a[key] == q[key] == "valid"}
    return {
        "input_ledger_id": ledger_id, "output_type_checked": kind,
        "evidence_class": agent["evidence_class"], "event_groups": len(events), "total_decision_rows_per_arm": len(a),
        "both_valid_cases": len(eligible), "groups_with_both_valid_cases": len({key[0] for key in eligible}),
        "status_counts": {"agent": dict(Counter(a.values())), "quant": dict(Counter(q.values()))},
        "declared_methods": {"agent": agent_method, "quant": quant_method},
        "arm_bundle_sha256": {"agent": sha256(agent_bytes).hexdigest(), "quant": sha256(quant_bytes).hexdigest()},
        "primary_endpoint": None, "historical_issuance_verified": False, "packet_use_verified_externally": False,
        "outcomes_read": False, "scoring_performed": False,
    }


def main():
    parser = argparse.ArgumentParser()
    for option in ("shared-inputs", "bridge", "agent", "quant", "output"):
        parser.add_argument(f"--{option}", required=True, type=Path)
    parser.add_argument("--kind", choices=("probability", "action"), required=True)
    parser.add_argument("--action", action="append", default=[])
    args = parser.parse_args()
    report = reconcile(args.shared_inputs, args.bridge, args.agent.read_bytes(), args.quant.read_bytes(),
                       args.kind, args.action)
    with args.output.open("xb") as handle:
        handle.write(canonical(report) + b"\n")


if __name__ == "__main__":
    main()
