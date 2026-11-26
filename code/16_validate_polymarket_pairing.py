"""Check a common decision roster and two unscored method output files."""

import argparse
import json
import math
import re
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path


ROSTER_FIELDS = {"event_group", "condition_id", "window_start_utc", "cutoff_utc", "occupied_seconds", "valid_fills"}
OBS_FIELDS = {"event_group", "condition_id", "onchain_second", "trade_count", "total_usdce_notional",
              "signed_usdce_notional", "event_price_usdce_weighted"}
ARM_FIELDS = {"event_group", "condition_id", "decision_time_utc", "input_ledger_id", "arm", "method_id",
              "method_version", "issued_at_utc", "status", "reason_code", "probability", "action"}
CODES = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
STATES = {"valid", "abstained", "failed"}


def digest(file):
    return sha256(file.read_bytes()).hexdigest()


def read_rows(file):
    with file.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def utc_time(value):
    if not isinstance(value, str):
        raise ValueError("Timestamp must be an ISO string")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != UTC.utcoffset(None):
        raise ValueError(f"Timestamp must have explicit UTC offset: {value}")
    return stamp.astimezone(UTC)


def roster_key(row, time_field):
    group, contract = row["event_group"], row["condition_id"]
    if not all(isinstance(key, str) and key for key in (group, contract)):
        raise ValueError("Each row needs an event group and condition ID")
    return group, contract, utc_time(row[time_field]).isoformat()


def validate_inputs(contracts, observations):
    expected = set()
    by_contract = {}
    event_times = {}
    for row in contracts:
        if set(row) != ROSTER_FIELDS:
            raise ValueError("Contract roster contains missing or unexpected fields")
        key = roster_key(row, "cutoff_utc")
        if key in expected or row["condition_id"] in by_contract:
            raise ValueError(f"Duplicate roster key: {key}")
        if utc_time(row["window_start_utc"]) >= utc_time(row["cutoff_utc"]):
            raise ValueError(f"Invalid time window: {key}")
        if event_times.setdefault(key[0], key[2]) != key[2]:
            raise ValueError(f"Multiple cutoffs within event group: {key[0]}")
        if (type(row["occupied_seconds"]) is not int or type(row["valid_fills"]) is not int
                or not 0 <= row["occupied_seconds"] <= row["valid_fills"]):
            raise ValueError(f"Invalid roster counts: {key}")
        expected.add(key)
        by_contract[row["condition_id"]] = row
    if not expected:
        raise ValueError("No contracts in roster")
    if len(set(event_times.values())) != len(event_times):
        raise ValueError("Multiple event groups share the same cutoff in the single-reference roster")

    seen_seconds = set()
    occupied, fills = Counter(), Counter()
    for row in observations:
        if set(row) != OBS_FIELDS:
            raise ValueError("Observation contains missing or unexpected fields")
        condition = row["condition_id"]
        second = row["onchain_second"]
        if condition not in by_contract or type(second) is not int:
            raise ValueError("Unregistered contract or invalid trade time")
        contract = by_contract[condition]
        if row["event_group"] != contract["event_group"]:
            raise ValueError(f"Event group does not match roster: {condition}")
        if not utc_time(contract["window_start_utc"]).timestamp() <= second < utc_time(contract["cutoff_utc"]).timestamp():
            raise ValueError(f"Observation outside pre-cutoff window: {condition}")
        if (condition, second) in seen_seconds:
            raise ValueError(f"Duplicate condition and trade second: {condition}")
        if type(row["trade_count"]) is not int or row["trade_count"] < 1:
            raise ValueError(f"Invalid observation count: {condition}")
        price, total, signed = (row[k] for k in ("event_price_usdce_weighted", "total_usdce_notional",
                                              "signed_usdce_notional"))
        if not (type(price) in (int, float) and 0 <= price <= 1 and type(total) in (int, float)
                and total > 0 and math.isfinite(total) and type(signed) in (int, float)
                and abs(signed) <= total + 1e-9):
            raise ValueError(f"Invalid pre-cutoff price or notional for {condition}")
        seen_seconds.add((condition, second))
        occupied[condition] += 1
        fills[condition] += row["trade_count"]
    for condition, contract in by_contract.items():
        if occupied[condition] != contract["occupied_seconds"] or fills[condition] != contract["valid_fills"]:
            raise ValueError(f"Observation totals differ from roster: {condition}")
    return expected, {
        "event_groups": len(event_times), "contracts": len(expected),
        "contracts_with_observations": len(occupied), "observation_rows": len(observations),
        "fills": sum(fills.values()),
    }


def validate_arm(rows, expected_keys, ledger_id, arm, kind, actions):
    seen = {}
    methods = set()
    for row in rows:
        if set(row) != ARM_FIELDS:
            raise ValueError(f"{arm}: row contains missing or unexpected fields")
        key = roster_key(row, "decision_time_utc")
        if key not in expected_keys or key in seen:
            raise ValueError(f"{arm}: unknown or repeated decision key: {key}")
        if row["arm"] != arm or row["input_ledger_id"] != ledger_id:
            raise ValueError(f"{arm}: wrong arm or shared input binding")
        tag = (row["method_id"], row["method_version"])
        if not all(isinstance(item, str) and item.strip() for item in tag):
            raise ValueError(f"{arm}: method and version are required")
        methods.add(tag)
        utc_time(row["issued_at_utc"])
        status = row["status"]
        probability, action, reason = row["probability"], row["action"], row["reason_code"]
        if status not in STATES:
            raise ValueError(f"{arm}: unrecognized status: {status}")
        if status == "valid":
            if reason is not None:
                raise ValueError(f"{arm}: valid output has a failure reason")
            if kind == "probability":
                ok = (type(probability) in (int, float) and 0 <= probability <= 1 and action is None)
            else:
                ok = isinstance(action, str) and action in actions and probability is None
        else:
            ok = probability is None and action is None and isinstance(reason, str) and CODES.fullmatch(reason)
        if not ok:
            raise ValueError(f"{arm}: payload and status disagree: {key}")
        seen[key] = status
    missing = expected_keys - seen.keys()
    if missing:
        raise ValueError(f"{arm}: {len(missing)} decision keys missing; log explicit failure or abstention rows")
    if len(methods) != 1:
        raise ValueError(f"{arm}: method identity varies across rows")
    return seen, next(iter(methods))


def preflight(panel, agent=None, quant=None, kind=None, actions=()):
    receipt = json.loads((panel / "completion.json").read_text(encoding="utf-8"))
    contracts_file, observed_file = (panel / name for name in ("contracts.jsonl", "observations.jsonl"))
    source = {file.name: digest(file) for file in (contracts_file, observed_file)}
    if any(receipt["files_sha256"][name] != h for name, h in source.items()):
        raise ValueError("Common input files differ from the panel receipt")
    ledger_id = sha256(json.dumps(source, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    keys, counts = validate_inputs(read_rows(contracts_file), read_rows(observed_file))
    reported = receipt["observed"]
    receipt_keys = {"event_groups": "event_groups", "contracts": "contracts", "observation_rows": "contract_second_rows",
                    "contracts_with_observations": "contracts_with_trades", "fills": "valid_fills"}
    if any(counts[k] != reported[v] for k, v in receipt_keys.items()):
        raise ValueError("Common input totals differ from the panel receipt")
    report = {"role": "unscored structural preflight on inspected development inputs",
              "input_ledger_id": ledger_id, "input_sha256": source, "roster": counts,
              "endpoint_selected": False, "scoring_performed": False,
              "timing_basis": "recorded archive event time; actual delivery time unverified"}
    if agent is None and quant is None and kind is None:
        return report
    if agent is None or quant is None or kind not in {"probability", "action"}:
        raise ValueError("For a structural output check, provide both arm files and one candidate output type")
    if kind == "action" and not actions:
        raise ValueError("Supply the action vocabulary for this structural check")
    a, a_method = validate_arm(read_rows(agent), keys, ledger_id, "agent", kind, set(actions))
    q, q_method = validate_arm(read_rows(quant), keys, ledger_id, "quant", kind, set(actions))
    if a_method == q_method:
        raise ValueError("Both arms declare the same method identity")
    paired_valid = {k for k in keys if a[k] == q[k] == "valid"}
    report["output_check"] = {
        "candidate_type_checked": kind,
        "declared_methods": {"agent": a_method, "quant": q_method},
        "all_decision_keys": len(keys), "both_valid": len(paired_valid),
        "groups_with_at_least_one_both_valid": len({k[0] for k in paired_valid}),
        "status_counts": {"agent": Counter(a.values()), "quant": Counter(q.values())},
        "declared_issuance_times_verified_externally": False,
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, type=Path)
    parser.add_argument("--agent", type=Path)
    parser.add_argument("--quant", type=Path)
    parser.add_argument("--kind", choices=("probability", "action"))
    parser.add_argument("--allowed-action", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = preflight(args.panel, args.agent, args.quant, args.kind, args.allowed_action)
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write("\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
