"""Check the offline agent contract using audited input and artificial responses."""

import argparse
import importlib.util
import json
import sys
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path


INSTRUCTIONS = "Artificial interface self-check. Return the declared format."
ACTIONS = ("fixture_hold", "fixture_change")
HIDDEN_INPUT_FIELDS = {
    "condition_id", "event_group", "event_date_et", "decision_time_utc",
    "window_start_utc", "listing_metadata_utc", "reference_candle_open_utc",
    "latest_trade_onchain_second", "onchain_second", "settlement_yes",
}


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def rejects(call, description):
    try:
        call()
    except ValueError:
        return
    raise AssertionError(f"Expected rejection: {description}")


def load_contract(path):
    spec = importlib.util.spec_from_file_location("offline_polymarket_agent_contract", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def fixture_method(kind):
    return {
        "method_id": "artificial_agent_contract",
        "method_version": "fixture_v1",
        "evidence_class": "artificial_fixture",
        "model_repo": "fixture/artificial-model",
        "model_revision": "1" * 40,
        "weights_sha256": "2" * 64,
        "runtime_sha256": "3" * 64,
        "chat_template_sha256": "4" * 64,
        "prompt_sha256": sha256(INSTRUCTIONS.encode("utf-8")).hexdigest(),
        "decoding_config_sha256": "5" * 64,
        "reviewed_method_artifact_sha256": "6" * 64,
        "output_kind": kind,
        "allowed_actions": list(ACTIONS) if kind == "action" else [],
    }


def answer(payload, method, completion):
    rows = []
    for index, case in enumerate(payload["input"]["cases"]):
        rows.append({
            "case_id": case["case_id"],
            "status": "valid",
            "reason_code": None,
            "probability": (0.0, 1.0, 0.5)[index % 3] if method["output_kind"] == "probability" else None,
            "action": ACTIONS[index % len(ACTIONS)] if method["output_kind"] == "action" else None,
        })
    return {
        "request_id": payload["request_id"],
        "completed_at_utc": completion,
        "runtime_sha256": method["runtime_sha256"],
        "weights_sha256": method["weights_sha256"],
        "status": "answered",
        "reason_code": None,
        "rows": rows,
    }


def replace_row(response, index, **changes):
    revised = deepcopy(response)
    revised["rows"][index].update(changes)
    return revised


def keys_in(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from keys_in(child)
    elif isinstance(value, list):
        for child in value:
            yield from keys_in(child)


def check_request(contract, envelope, method, payload, binding, created):
    packet = envelope["packet"]
    repeat, repeat_binding = contract.build_request(envelope, method, INSTRUCTIONS, created)
    require(payload == repeat and binding == repeat_binding, "Identical request inputs must produce identical bindings")
    versioned, _ = contract.build_request(envelope, dict(method, method_version="fixture_v2"), INSTRUCTIONS, created)
    require(versioned["request_id"] != payload["request_id"], "Method version must change the request identity")
    require(set(payload) == {"request_id", "input"}, "Only the request identity and permitted input belong in the payload")

    cases = payload["input"]["cases"]
    require(len({case["case_id"] for case in cases}) == len(cases) == len(packet["decisions"]),
            "Every contract must have its own opaque case ID")
    observations = [len(case["observations"]) for case in cases]
    require(sum(observations) == len(packet["observations"])
            and observations.count(0) == sum(row["occupied_seconds"] == 0 for row in packet["decisions"]),
            "Projection must retain all sanctioned observations and cases with no observed fills")
    require(all(case["window_start_seconds_from_cutoff"] <= row["seconds_from_cutoff"] < 0
                for case in cases for row in case["observations"]),
            "Every projected observation must retain a strictly earlier, relative timestamp")

    encoded = json.dumps(payload, allow_nan=False)
    private_values = {packet["event_group"], packet["input_ledger_id"]}
    for row in packet["decisions"]:
        private_values.update(value for key, value in row.items()
                              if key in HIDDEN_INPUT_FIELDS and isinstance(value, str))
    require(HIDDEN_INPUT_FIELDS.isdisjoint(keys_in(payload)) and all(value not in encoded for value in private_values),
            "Only the local binding may retain the original IDs and absolute timestamps")

    for changes in ({"model_revision": "main"}, {"method_version": ""}, {"prompt_sha256": "8" * 64}):
        rejects(lambda: contract.build_request(envelope, dict(method, **changes), INSTRUCTIONS, created),
                f"invalid method binding: {tuple(changes)}")
    corrupted = deepcopy(envelope)
    corrupted["packet"]["decisions"].pop()
    rejects(lambda: contract.build_request(corrupted, method, INSTRUCTIONS, created), "packet edited after its digest")
    rejects(lambda: contract.build_request(envelope, method, INSTRUCTIONS, packet["decision_time_utc"]),
            "offline fixture request creation asserted at the historical decision cutoff")
    return ["deterministic_versioned_request", "complete_redacted_packet", "strict_method_and_packet_binding"]


def check_forecast_rows(contract, envelope, method, payload, binding, completion):
    response = answer(payload, method, completion)
    expected = {row["condition_id"] for row in envelope["packet"]["decisions"]}
    cutoff = datetime.fromisoformat(envelope["packet"]["decision_time_utc"])

    def validate(candidate):
        return contract.validate_response(payload, binding, candidate)

    reversed_rows = dict(response, rows=list(reversed(response["rows"])))
    result = validate(reversed_rows)
    rows = result["rows"]
    expected_output = {binding["case_to_condition"][row["case_id"]]: row["probability"] for row in response["rows"]}
    require(len(rows) == len(expected) and {row["condition_id"] for row in rows} == expected,
            "Every original contract must appear once after mapping back the opaque IDs")
    require({row["condition_id"]: row["probability"] for row in rows} == expected_output,
            "A response reordered by the sender must retain the correct probability for each contract")
    require(all(row["method_version"] == method["method_version"] and row["status"] == "valid" for row in rows),
            "Normalized rows must retain the bound method version and valid outputs")
    require(all(datetime.fromisoformat(row["issued_at_utc"]) == datetime.fromisoformat(completion)
                and datetime.fromisoformat(row["decision_time_utc"]) == cutoff for row in rows),
            "Declared synthetic completion and historical decision cutoff must remain distinct")
    report = result["report"]
    require(report["evidence_class"] == "artificial_fixture"
            and report["actual_historical_issuance_verified"] is False
            and report["declared_runtime_identity_verified_externally"] is False,
            "A self-declared identity and timestamp must not be promoted to externally verified evidence")

    tampered_payload = deepcopy(payload)
    tampered_payload["input"]["instructions"] += " changed"
    rejects(lambda: contract.validate_response(tampered_payload, binding, response), "edited request body")
    tampered_binding = deepcopy(binding)
    tampered_binding["method"]["method_version"] = "fixture_spoofed"
    rejects(lambda: contract.validate_response(payload, tampered_binding, response), "edited local method identity")

    for changes in ({"request_id": "0" * 64}, {"method_version": "fixture_spoofed"},
                    {"runtime_sha256": "0" * 64}, {"weights_sha256": "0" * 64},
                    {"completed_at_utc": cutoff.isoformat()}, {"completed_at_utc": "2026-05-01T12:00:00"}):
        rejects(lambda: validate(dict(response, **changes)), f"spoofed response binding: {tuple(changes)}")
    rejects(lambda: validate(dict(response, rows=response["rows"][:-1])), "missing response case")
    rejects(lambda: validate(replace_row(response, 0, case_id=response["rows"][1]["case_id"])), "duplicate response case")
    rejects(lambda: validate(replace_row(response, 0, case_id="foreign_fixture_case")), "foreign response case")

    for value in (-0.01, 1.01, True, "0.5", float("inf"), float("nan")):
        rejects(lambda: validate(replace_row(response, 0, probability=value)), f"invalid probability {value!r}")
    rejects(lambda: validate(replace_row(response, 0, action=ACTIONS[0])), "probability response that also takes an action")
    rejects(lambda: validate(replace_row(response, 0, status="abstained", reason_code="fixture_not_available")),
            "abstention with a numeric prediction")
    abstained = replace_row(response, 0, status="abstained", reason_code="fixture_not_available", probability=None)
    abstention_rows = validate(abstained)["rows"]
    require(len(abstention_rows) == len(expected) and sum(row["status"] == "abstained" for row in abstention_rows) == 1,
            "One abstention must keep its explicit place in the complete roster")

    failed = dict(response, runtime_sha256=None, weights_sha256=None, status="failed",
                  reason_code="fixture_runtime_unavailable", rows=[])
    failed_rows = validate(failed)["rows"]
    require(len(failed_rows) == len(expected)
            and all(row["status"] == "failed" and row["probability"] is None and row["action"] is None for row in failed_rows),
            "An invocation failure must produce an explicit no-output failure for each original contract")
    for changes in ({"reason_code": ""}, {"rows": response["rows"]}, {"runtime_sha256": method["runtime_sha256"]}):
        rejects(lambda: validate(dict(failed, **changes)), f"invalid whole-request failure: {tuple(changes)}")

    return ["bound_response_identity_and_time", "response_denominator_and_case_identity",
            "probability_domain_and_abstentions", "whole_request_failure_retains_roster"]


def check_actions(contract, envelope, created, completion):
    method = fixture_method("action")
    payload, binding = contract.build_request(envelope, method, INSTRUCTIONS, created)
    response = answer(payload, method, completion)
    result = contract.validate_response(payload, binding, response)
    require({row["action"] for row in result["rows"]} == set(ACTIONS), "Each declared fixture action should normalize")
    for changes in ({"action": "undeclared_action"}, {"probability": 0.5}):
        rejects(lambda: contract.validate_response(payload, binding, replace_row(response, 0, **changes)),
                f"invalid action response: {tuple(changes)}")
    return ["action_vocabulary_and_output_kind"]


def check_json(contract):
    require(contract.strict_json('{"status":"answered","rows":[]}') == {"status": "answered", "rows": []},
            "Strict JSON must accept a well-formed object")
    for invalid in ('{"case_id":"a","case_id":"b"}', '{"rows":[{"action":0,"action":1}]}',
                    '{"value":NaN}', '{"value":Infinity}', '{"value":-Infinity}'):
        rejects(lambda: contract.strict_json(invalid), f"invalid JSON {invalid}")
    return ["json_duplicate_keys_and_nonfinite_constants"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge", type=Path, required=True, help="Existing audited development bridge directory")
    parser.add_argument("--output", type=Path, required=True, help="New JSON receipt")
    args = parser.parse_args()

    sys.dont_write_bytecode = True
    runner = Path(__file__).resolve()
    contract_file = runner.with_name("30_prepare_polymarket_agent_contract.py")
    contract = load_contract(contract_file)
    envelope = contract.load_packet(args.bridge)
    packet = envelope["packet"]
    cutoff = datetime.fromisoformat(packet["decision_time_utc"])
    created = (cutoff + timedelta(days=7)).isoformat()
    completion = (cutoff + timedelta(days=7, seconds=15)).isoformat()
    method = fixture_method("probability")
    payload, binding = contract.build_request(envelope, method, INSTRUCTIONS, created)

    checks = check_request(contract, envelope, method, payload, binding, created)
    checks += check_forecast_rows(contract, envelope, method, payload, binding, completion)
    checks += check_actions(contract, envelope, created, completion)
    checks += check_json(contract)
    receipt = {
        "role": "artificial software self-check on a previously audited development input",
        "status": "passed",
        "input_packet_sha256": envelope["packet_sha256"],
        "audited_cases": len(packet["decisions"]),
        "audited_observations": len(packet["observations"]),
        "audited_cases_with_zero_observations": sum(row["occupied_seconds"] == 0 for row in packet["decisions"]),
        "check_groups_passed": len(checks),
        "check_groups": checks,
        "source_sha256": {path.name: sha256(path.read_bytes()).hexdigest() for path in (runner, contract_file)},
        "evaluator_labels_read": False,
        "actual_llm_calls": 0,
        "model_weights_accesses": 0,
        "actual_strategy_runs": 0,
        "scoring_performed": False,
        "formal_endpoint_selected": False,
    }
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(receipt, output, indent=2, allow_nan=False)
        output.write("\n")
    print(f"Passed {len(checks)} artificial check groups across {len(packet['decisions'])} audited input cases.")


if __name__ == "__main__":
    main()
