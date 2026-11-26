"""Prepare one development event request and validate a declared agent response offline."""

import argparse
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
import runpy


HERE = Path(__file__).parent
bridge_tools = runpy.run_path(str(HERE / "24_prepare_polymarket_v2_evaluation.py"))
pairing = bridge_tools["pairing"]
utc_time = pairing["utc_time"]
canonical_json = bridge_tools["canonical_json"]
HEX_64 = re.compile(r"[a-f0-9]{64}\Z")
HEX_40 = re.compile(r"[a-f0-9]{40}\Z")
HASH_FIELDS = {"weights_sha256", "runtime_sha256", "chat_template_sha256", "prompt_sha256",
               "decoding_config_sha256", "reviewed_method_artifact_sha256"}
METHOD_FIELDS = {"method_id", "method_version", "evidence_class", "model_repo", "model_revision",
                 "output_kind", "allowed_actions", *HASH_FIELDS}
RESPONSE_FIELDS = {"request_id", "completed_at_utc", "runtime_sha256", "weights_sha256",
                   "status", "reason_code", "rows"}
BINDING_FIELDS = {"request_id", "input_sha256", "source_packet_sha256", "input_ledger_id", "event_group",
                  "historical_decision_time_utc", "created_at_utc", "case_to_condition", "method", "schema"}
CASE_OUTPUT_FIELDS = {"case_id", "status", "reason_code", "probability", "action"}
OBSERVATION_VALUES = ("trade_count", "total_reported_notional", "signed_reported_notional",
                      "event_price_reported_notional_weighted")


def strict_json(document):
    """Reject non-JSON numbers and repeated object keys rather than guessing."""
    def object_members(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("Duplicate JSON object key")
        return values

    def invalid_constant(value):
        raise ValueError(f"Non-JSON numeric constant: {value}")

    def finite_number(value):
        number = float(value)
        if not isfinite(number):
            raise ValueError("JSON number exceeds the finite representable range")
        return number

    return json.loads(document, object_pairs_hook=object_members, parse_constant=invalid_constant,
                      parse_float=finite_number)


def digest(payload):
    return sha256(payload).hexdigest()


def valid_hash(value, pattern=HEX_64):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def load_packet(bridge):
    """Read the bound pre-cutoff packet and prediction roster; no label path is used."""
    root = Path(bridge)
    receipt = strict_json((root / "completion.json").read_bytes())
    content = (root / "development_packet.json").read_bytes()
    if digest(content) != receipt["files_sha256"]["development_packet.json"]:
        raise ValueError("Development packet differs from its recorded receipt")
    manifest, roster = bridge_tools["read_prepared"](root / "prediction")
    envelope = strict_json(content)
    packet = envelope["packet"]
    expected = [row for row in roster if row["event_group"] == packet["event_group"]]
    if not expected or packet["decisions"] != expected or packet["input_ledger_id"] != manifest["ledger_id"]:
        raise ValueError("Packet does not match the approved decision roster")
    return envelope


def check_method(method):
    if not isinstance(method, dict) or set(method) != METHOD_FIELDS:
        raise ValueError("Provide the exact method, source and prompt identity fields")
    if (not all(isinstance(method[key], str) and method[key].strip() for key in (
            "method_id", "method_version", "model_repo"))
            or method["evidence_class"] not in {"artificial_fixture", "declared_candidate"}
            or not valid_hash(method["model_revision"], HEX_40)
            or not all(valid_hash(method[key]) for key in HASH_FIELDS)):
        raise ValueError("Method needs an immutable model revision and versioned runtime, prompt and settings")
    kind, actions = method["output_kind"], method["allowed_actions"]
    if (kind not in {"probability", "action"} or not isinstance(actions, list)
            or not all(isinstance(action, str) and pairing["CODES"].fullmatch(action) for action in actions)
            or len(set(actions)) != len(actions) or (kind == "action") != bool(actions)):
        raise ValueError("An action method must provide an explicit, unique vocabulary")


def project_one_event(packet):
    """Keep native values and relative times; keep market identifiers in the local binding."""
    if set(packet) != {"input_ledger_id", "schema", "event_group", "decision_time_utc", "decisions", "observations"}:
        raise ValueError("Unexpected input packet fields")
    if packet["schema"] != bridge_tools["V2_SCHEMA"] or not valid_hash(packet["input_ledger_id"]):
        raise ValueError("Unknown input schema or ledger")
    cutoff = utc_time(packet["decision_time_utc"])
    absolute_cutoff = cutoff.timestamp()
    group = packet["event_group"]
    cases, crosswalk, by_condition = [], {}, {}
    expected_fields = {"event_group", "condition_id", "decision_time_utc", "event_date_et", "window_start_utc",
                       "listing_metadata_utc", "reference_candle_open_utc", "strike_usdt", "occupied_seconds",
                       "valid_fills", "latest_trade_onchain_second", "latest_trade_age_seconds_at_cutoff"}
    for index, row in enumerate(packet["decisions"], start=1):
        if set(row) != expected_fields:
            raise ValueError("Unexpected decision fields; a prediction packet must omit outcomes")
        event, condition, time = pairing["roster_key"](row, "decision_time_utc")
        if event != group or cutoff.isoformat() != time or condition in by_condition:
            raise ValueError("Duplicate key or a decision belongs to a different event or cutoff")
        start = utc_time(row["window_start_utc"]).timestamp()
        reference = utc_time(row["reference_candle_open_utc"]).timestamp()
        strike = Decimal(row["strike_usdt"])
        if not (start < absolute_cutoff < reference and strike.is_finite() and strike > 0):
            raise ValueError("Invalid before/after-cutoff schedule or strike")
        case_id = f"case_{index:03d}"
        case = {"case_id": case_id, "strike_usdt": format(strike, "f"),
                "window_start_seconds_from_cutoff": start-absolute_cutoff,
                "reference_open_seconds_from_cutoff": reference-absolute_cutoff, "observations": []}
        cases.append(case)
        crosswalk[case_id] = condition
        by_condition[condition] = (case, start, row)
    if not cases:
        raise ValueError("Cannot dispatch an empty decision roster")

    coordinate_seen = set()
    for row in packet["observations"]:
        if set(row) != bridge_tools["V2_OBSERVATION_FIELDS"]:
            raise ValueError("Unexpected observation fields")
        condition, second = row["condition_id"], row["onchain_second"]
        if row["event_group"] != group or condition not in by_condition or type(second) is not int:
            raise ValueError("Unknown observation key")
        case, start, _ = by_condition[condition]
        if not start <= second < absolute_cutoff or (condition, second) in coordinate_seen:
            raise ValueError("Observation must occur once inside the pre-cutoff window")
        values = {k: row[k] for k in OBSERVATION_VALUES}
        count, total, signed, price = (values[key] for key in OBSERVATION_VALUES)
        if (type(count) is not int or count < 1
                or not all(type(x) in (int, float) and isfinite(x) for x in (price, signed, total))
                or not (0 <= price <= 1 and total > 0 and abs(signed) <= total + 1e-9)):
            raise ValueError("Malformed observation values")
        case["observations"].append({"seconds_from_cutoff": second-absolute_cutoff, **values})
        coordinate_seen.add((condition, second))
    for case, _, roster_row in by_condition.values():
        series = case["observations"]
        series.sort(key=lambda row: row["seconds_from_cutoff"])
        if (len(series) != roster_row["occupied_seconds"]
                or sum(row["trade_count"] for row in series) != roster_row["valid_fills"]):
            raise ValueError("Agent projection lost or gained approved input observations")
    return cases, crosswalk


def build_request(packet_envelope, method, instructions, created_at_utc):
    check_method(method)
    if (not isinstance(instructions, str) or not instructions.strip()
            or digest(instructions.encode("utf-8")) != method["prompt_sha256"]):
        raise ValueError("Instructions do not match the declared prompt bytes")
    if set(packet_envelope) != {"packet", "packet_sha256"}:
        raise ValueError("Unexpected packet envelope fields")
    packet = packet_envelope["packet"]
    if digest(canonical_json(packet)) != packet_envelope["packet_sha256"]:
        raise ValueError("Packet contents differ from their hash")
    created = utc_time(created_at_utc)
    decision = utc_time(packet["decision_time_utc"])
    if created <= decision:
        raise ValueError("This offline development interface requires request creation after historical cutoff")
    cases, crosswalk = project_one_event(packet)
    data = {"instructions": instructions, "output_kind": method["output_kind"],
            "allowed_actions": list(method["allowed_actions"]), "cases": cases}
    binding = {
        "input_sha256": digest(canonical_json(data)), "source_packet_sha256": packet_envelope["packet_sha256"],
        "input_ledger_id": packet["input_ledger_id"], "event_group": packet["event_group"],
        "historical_decision_time_utc": decision.isoformat(), "created_at_utc": created.isoformat(),
        "case_to_condition": crosswalk, "method": strict_json(canonical_json(method)),
        "schema": "polymarket_development_agent_request_v1",
    }
    request_id = digest(canonical_json(binding))
    return {"request_id": request_id, "input": data}, {"request_id": request_id, **binding}


def validate_response(payload, binding, response):
    if (not isinstance(binding, dict) or set(binding) != BINDING_FIELDS
            or binding["schema"] != "polymarket_development_agent_request_v1"):
        raise ValueError("Unknown local request binding schema")
    binding_hash = digest(canonical_json({key: value for key, value in binding.items() if key != "request_id"}))
    if (set(payload) != {"request_id", "input"} or binding["request_id"] != binding_hash
            or payload["request_id"] != binding_hash or digest(canonical_json(payload["input"])) != binding["input_sha256"]):
        raise ValueError("Exported request or local crosswalk has changed")
    method = binding["method"]
    check_method(method)
    if not isinstance(response, dict) or set(response) != RESPONSE_FIELDS or response["request_id"] != binding_hash:
        raise ValueError("Response fields or request identity differ from the exported request")
    completed = utc_time(response["completed_at_utc"])
    if completed < utc_time(binding["created_at_utc"]):
        raise ValueError("Claimed completion precedes request creation")
    cases = binding["case_to_condition"]
    body = response["rows"]
    if not isinstance(body, list):
        raise ValueError("Response must contain an array of case outputs")
    if response["status"] == "failed":
        reason = response["reason_code"]
        if (body or not isinstance(reason, str) or not pairing["CODES"].fullmatch(reason)
                or response["weights_sha256"] is not None or response["runtime_sha256"] is not None):
            raise ValueError("A request failure must have a reason, no answers and no claimed runtime")
        body = [{"case_id": case, "status": "failed", "reason_code": reason,
                 "probability": None, "action": None} for case in cases]
    elif (response["status"] != "answered" or response["reason_code"] is not None
            or any(response[key] != method[key] for key in ("weights_sha256", "runtime_sha256"))):
        raise ValueError("Claimed response identity or status differs from the request manifest")

    group, cutoff, ledger_id = (binding[key] for key in ("event_group", "historical_decision_time_utc", "input_ledger_id"))
    seen = {}
    for row in body:
        if not isinstance(row, dict) or set(row) != CASE_OUTPUT_FIELDS:
            raise ValueError("Unexpected case output fields")
        case = row["case_id"]
        if not isinstance(case, str) or case not in cases or case in seen:
            raise ValueError("Unknown or repeated case ID")
        seen[case] = {
            "event_group": group, "condition_id": cases[case], "decision_time_utc": cutoff,
            "input_ledger_id": ledger_id, "arm": "agent", "method_id": method["method_id"],
            "method_version": method["method_version"], "issued_at_utc": completed.isoformat(),
            "status": row["status"], "reason_code": row["reason_code"],
            "probability": row["probability"], "action": row["action"],
        }
    if seen.keys() != cases.keys():
        raise ValueError("Response omits one or more decision cases; retain explicit failure or abstention")
    rows = [seen[case] for case in cases]
    expected = {(group, condition, cutoff) for condition in cases.values()}
    statuses, _ = pairing["validate_arm"](rows, expected, ledger_id, "agent", method["output_kind"],
                                          set(method["allowed_actions"]))
    return {"rows": rows, "report": {
        "request_id": binding_hash, "evidence_class": method["evidence_class"],
        "historical_decision_time_utc": cutoff, "declared_offline_completion_utc": completed.isoformat(),
        "status_counts": dict(Counter(statuses.values())), "declared_runtime_identity_verified_externally": False,
        "actual_historical_issuance_verified": False, "scoring_performed": False,
    }}


def write_json(path, value):
    with path.open("x", encoding="utf-8") as handle:
        handle.write(canonical_json(value).decode("utf-8") + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("prepare", help="Create separate agent payload and local crosswalk")
    for field in ("bridge", "method", "instructions", "output"):
        build.add_argument(f"--{field}", required=True, type=Path)
    ingest = commands.add_parser("validate", help="Validate local response and restore paired decision IDs")
    for field in ("request", "response", "output"):
        ingest.add_argument(f"--{field}", required=True, type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        method = strict_json(args.method.read_bytes())
        payload, binding = build_request(load_packet(args.bridge), method, args.instructions.read_bytes().decode("utf-8"),
                                         datetime.now(UTC).isoformat())
        args.output.mkdir(parents=True, exist_ok=False)
        write_json(args.output / "agent_payload.json", payload)
        write_json(args.output / "local_request_binding.json", binding)
    else:
        payload = strict_json((args.request / "agent_payload.json").read_bytes())
        binding = strict_json((args.request / "local_request_binding.json").read_bytes())
        source = args.response.read_bytes()
        result = validate_response(payload, binding, strict_json(source))
        result["report"]["response_file_sha256"] = digest(source)
        write_json(args.output, result)


if __name__ == "__main__":
    main()
