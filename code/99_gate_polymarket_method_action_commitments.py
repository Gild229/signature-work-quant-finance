import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
CLOCK_PATH = HERE / "94_check_polymarket_common_execution_evidence.py"
CLOCK = runpy.run_path(str(CLOCK_PATH))
ROOT = CLOCK["ROOT"]
EVENTS = CLOCK["EVENTS"]
TRANSPORT = CLOCK["TRANSPORT"]
OUTPUT = ROOT / "polymarket_nov21_24_method_action_commitment_gate_20261126"
DATES = tuple(f"2026-11-{day}" for day in range(21, 25))
ARMS = ("agent", "kalman")
HISTORICAL_BASIS = "counterfactual_event_utc"
LOCAL_BASIS = "measured_local_utc"
ONLY_INPUT = "receipt_bound_shared_precutoff_market_transport_only"
ACTION_CONTRACT = "polymarket_condition_action_intent_v1"
METHOD = {"schema", "arm", "method_id", "method_version", "method_artifact_sha256", "method_config_sha256",
          "input_scope", "action_contract"}
REQUEST = {"schema", "event_date_et", "event_group", "arm", "packet_sha256", "transport_sha256",
           "method_manifest_sha256", "input_cutoff_utc", "predictor_input_scope", "external_context_enabled"}
RESPONSE = {"schema", "event_date_et", "event_group", "arm", "request_sha256", "method_manifest_sha256", "condition_actions"}
READY = {"schema", "event_date_et", "event_group", "arm", "request_sha256", "response_sha256",
         "method_manifest_sha256", "event_clock", "local_clock"}
CLOCK_FIELDS = {"time_basis", "request_committed_utc", "response_validated_utc"}
ACTION = {"condition_id", "status", "asset_id", "requested_shares", "limit_price", "reason_code"}
INTENTS = {"intentional_flat", "buy_intent"}
UNAVAILABLE = {"abstained", "error", "not_run", "timed_out"}
HASH = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
QUANTITY = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


class Rejected(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def require(allowed, reason):
    if not allowed:
        raise Rejected(reason)


def exact_fields(value, fields, reason):
    require(isinstance(value, dict) and value.keys() == fields, reason)


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode()


def unique_dict(pairs):
    content = dict(pairs)
    require(len(content) == len(pairs), "duplicate_json_key")
    return content


def json_file(path, bindings):
    raw = path.read_bytes()
    bindings[str(path.resolve())] = digest(raw)
    return json.loads(raw, object_pairs_hook=unique_dict)


def bound(folder, filename, bindings):
    receipt = json_file(folder / "completion.json", bindings)
    path = folder / filename
    value = json_file(path, bindings)
    require(receipt["files_sha256"][filename] == bindings[str(path.resolve())], "upstream_receipt_mismatch")
    return receipt, value


def exact_time(value):
    try:
        return CLOCK["utc"](value)
    except (ValueError, TypeError, OverflowError) as error:
        raise Rejected("invalid_explicit_utc_clock") from error


def valid_hash(value):
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def unique_index(rows, field):
    record = {row[field]: row for row in rows}
    require(len(record) == len(rows), "duplicate_scope_key")
    return record


def build_events(bindings):
    record, index = bound(EVENTS, "event_index.json", bindings)
    capacity, transport = bound(TRANSPORT, "transport_and_capacity_by_event.json", bindings)
    require(index["development_only"] and record["development_only"] and not record["outcome_fields_read"]
            and not capacity["settlement_outcomes_read"] and not capacity["inference_requests"]
            and not capacity["formal_test_selected"], "invalid_upstream_development_scope")
    for filename in ("event_index.json", "completion.json"):
        path = str((EVENTS / filename).resolve())
        require(capacity["input_files_sha256"].get(path) == bindings[path], "transport_uses_another_event_index")
    roster_receipt, roster = bound(ROOT / "polymarket_post_fee_threshold_identity_20261126", "event_rosters.json", bindings)
    require(not roster_receipt["settlement_label_fields_projected"], "invalid_roster_source")
    roster_by_date = unique_index(roster, "event_date_et")
    by_day = unique_index(index["events"], "event_date_et")
    transport_by_date = unique_index(transport, "event_date_et")
    require(set(by_day) == set(transport_by_date) == set(DATES), "wrong_development_dates")
    events, all_conditions, all_assets = {}, set(), set()
    for day in DATES:
        event, compact, static = by_day[day], transport_by_date[day], roster_by_date[day]
        require(event["precutoff_status"] == "complete_projection"
                and compact["status"] == "roundtrip_and_token_capacity_verified", "shared_packet_unavailable")
        packet_path, compact_path = (Path(path).resolve() for path in (event["packet_path"], compact["transport_path"]))
        packet = json_file(packet_path, bindings)
        predictor = json_file(compact_path, bindings)
        compact_expected = (capacity["files_sha256"].get(compact_path.name) if compact_path.parent == TRANSPORT
                            else capacity["input_files_sha256"].get(str(compact_path)))
        require(event["packet_sha256"] == compact["source_packet_sha256"] == bindings[str(packet_path)]
                == capacity["input_files_sha256"].get(str(packet_path))
                and compact["transport_sha256"] == bindings[str(compact_path)] == compact_expected,
                "packet_or_transport_hash_mismatch")
        fields = {"schema_version", "event_group", "event_date_et", "window_start_utc", "cutoff_exclusive_utc",
                  "condition_index_base", "token_index_order", "conditions", "trade_columns", "trade_rows"}
        exact_fields(predictor, fields, "unexpected_predictor_transport_fields")
        event_group, cutoff = event["event_group"], event["decision_time_utc"]
        condition_fields = ("condition_id", "strike_usdt", "yes_asset_id", "no_asset_id")
        conditions = packet["conditions"]
        expected = [{key: value[key] for key in condition_fields} for value in static["contracts"]]
        expected.sort(key=lambda row: Decimal(row["strike_usdt"]))
        require(static["rule_status"] == "exact_later_rule" and static["event_slug"] == event_group
                and static["diagnostic_cutoff_utc"] == cutoff == packet["decision_time_utc"] == predictor["cutoff_exclusive_utc"]
                and packet["event_group"] == predictor["event_group"] == event_group
                and packet["event_date_et"] == predictor["event_date_et"] == day
                and conditions == expected == predictor["conditions"] and len(conditions) == 11
                and len(predictor["trade_rows"]) == len(packet["observations"]) == compact["trade_observations"],
                "predictor_scope_or_static_identity_mismatch")
        tokens = {row["condition_id"]: (row["yes_asset_id"], row["no_asset_id"]) for row in conditions}
        assets = {asset for pair in tokens.values() for asset in pair}
        require(len(tokens) == 11 and len(assets) == 22 and not all_conditions & tokens.keys() and not all_assets & assets,
                "repeated_condition_or_native_asset")
        all_conditions.update(tokens)
        all_assets.update(assets)
        events[day] = {"event_date_et": day, "event_group": event_group, "decision_time_utc": cutoff,
                       "packet_sha256": event["packet_sha256"], "transport_sha256": compact["transport_sha256"],
                       "conditions": tokens}
    return events


def read_schedule(path, events, bindings):
    if path is None:
        return {}
    body = json_file(path, bindings)
    exact_fields(body, {"schema", "scope", "events"}, "unexpected_common_schedule_fields")
    require(body["schema"] == "polymarket_action_deadline_schedule_v1" and body["scope"] == "development_only",
            "unsupported_common_schedule")
    rows = unique_index(body["events"], "event_date_et")
    require(set(rows) <= events.keys(), "unbound_schedule_date")
    for day, row in rows.items():
        event = events[day]
        exact_fields(row, {"event_date_et", "event_group", "packet_sha256", "transport_sha256", "time_basis",
                           "deadline_exclusive_utc"}, "unexpected_common_deadline_fields")
        require(all(row[key] == event[key] for key in ("event_group", "packet_sha256", "transport_sha256"))
                and row["time_basis"] == HISTORICAL_BASIS, "schedule_identity_or_clock_unbound")
        require(exact_time(row["deadline_exclusive_utc"]) > exact_time(event["decision_time_utc"]),
                "schedule_deadline_not_after_information_cutoff")
    return rows


def verify_clock(clock, basis):
    exact_fields(clock, CLOCK_FIELDS, "unexpected_readiness_clock_fields")
    require(clock["time_basis"] == basis, "unknown_or_mixed_readiness_clock")
    submitted, validated = (exact_time(clock[key]) for key in ("request_committed_utc", "response_validated_utc"))
    require(submitted <= validated, "readiness_precedes_request")
    return submitted, validated


def verify_action(row, tokens):
    exact_fields(row, ACTION, "unexpected_action_fields")
    require(isinstance(row["condition_id"], str) and row["condition_id"] in tokens, "unexpected_condition")
    status = row["status"]
    require(isinstance(status, str) and status in INTENTS | UNAVAILABLE, "unsupported_condition_action")
    size, price = row["requested_shares"], row["limit_price"]
    if status == "buy_intent":
        require(row["asset_id"] in tokens[row["condition_id"]], "wrong_native_asset_for_buy_intent")
        require((size is None) == (price is None), "partial_buy_parameters")
        if size is not None:
            require(all(isinstance(value, str) and QUANTITY.fullmatch(value) for value in (size, price))
                    and Decimal(size) > 0 and 0 < Decimal(price) < 1, "invalid_explicit_buy_parameters")
    else:
        require(all(value is None for value in (row["asset_id"], size, price)), "nonbuy_action_carries_order_parameters")
    reason = row["reason_code"]
    require((reason is None if status in INTENTS else isinstance(reason, str) and NAME.fullmatch(reason)),
            "invalid_action_reason_code")
    return {**row, "eligible_action_intent": status in INTENTS,
            "explicit_size_and_limit_present": status == "buy_intent" and size is not None}


def verify_submission(event, arm, files, deadline):
    method, request, response, ready = (files[name][0] for name in ("method", "request", "response", "readiness"))
    method_hash, request_hash, response_hash = (files[name][1] for name in ("method", "request", "response"))
    exact_fields(method, METHOD, "unexpected_method_fields")
    exact_fields(request, REQUEST, "unexpected_request_fields")
    exact_fields(response, RESPONSE, "unexpected_response_fields")
    exact_fields(ready, READY, "unexpected_readiness_fields")
    require((method["schema"], request["schema"], response["schema"], ready["schema"]) ==
            ("polymarket_method_manifest_v1", "polymarket_action_request_v1", "polymarket_action_response_v1",
             "polymarket_action_readiness_v1"), "unexpected_commitment_schema")
    require(all(record["arm"] == arm for record in (method, request, response, ready))
            and all(record["event_date_et"] == event["event_date_et"] and record["event_group"] == event["event_group"]
                    for record in (request, response, ready)), "arm_or_event_mismatch")
    require(all(isinstance(method[key], str) and NAME.fullmatch(method[key]) for key in ("method_id", "method_version"))
            and all(valid_hash(method[key]) for key in ("method_artifact_sha256", "method_config_sha256"))
            and method["input_scope"] == ONLY_INPUT and method["action_contract"] == ACTION_CONTRACT,
            "unversioned_or_unbound_method")
    require(request["predictor_input_scope"] == ONLY_INPUT and request["external_context_enabled"] is False
            and request["input_cutoff_utc"] == event["decision_time_utc"]
            and all(request[key] == event[key] for key in ("packet_sha256", "transport_sha256")),
            "wrong_or_expanded_predictor_input")
    require(all(record["method_manifest_sha256"] == method_hash for record in (request, response, ready))
            and response["request_sha256"] == ready["request_sha256"] == request_hash
            and ready["response_sha256"] == response_hash, "commitment_hash_mismatch")
    require(isinstance(response["condition_actions"], list), "invalid_condition_action_list")
    parsed = [verify_action(row, event["conditions"]) for row in response["condition_actions"]]
    by_condition = unique_index(parsed, "condition_id")
    require(by_condition.keys() == event["conditions"].keys(), "missing_condition_response")
    local = ready["local_clock"]
    if local is not None:
        verify_clock(local, LOCAL_BASIS)
    historical = ready["event_clock"]
    normalized = None
    if historical is None:
        require(local is not None, "missing_readiness_clock")
        status = "local_only_no_historical_readiness"
    else:
        submitted, validated = verify_clock(historical, HISTORICAL_BASIS)
        require(submitted >= exact_time(event["decision_time_utc"]), "request_before_data_cutoff")
        if deadline is None:
            status = "counterfactual_commitment_missing_common_deadline"
        elif validated >= deadline:
            status = "counterfactual_output_late"
        else:
            status = "counterfactual_commitment_consistent"
            normalized = {"event_group": event["event_group"], "packet_sha256": event["packet_sha256"],
                          "transport_sha256": event["transport_sha256"], **historical}
    actions = []
    for condition in event["conditions"]:
        row = dict(by_condition[condition])
        if status != "counterfactual_commitment_consistent":
            row["eligible_action_intent"] = False
        if status == "counterfactual_output_late" and row["status"] in INTENTS:
            row.update(committed_status_before_gate=row["status"], status="late_output", reason_code="after_common_deadline")
        actions.append(row)
    return {"arm": arm, "status": status, "method_id": method["method_id"], "method_version": method["method_version"],
            "method_manifest_sha256": method_hash, "method_artifact_sha256": method["method_artifact_sha256"],
            "method_config_sha256": method["method_config_sha256"], "request_sha256": request_hash, "response_sha256": response_hash,
            "readiness_receipt_sha256": files["readiness"][1], "local_measured_readiness": local,
            "counterfactual_event_readiness": historical, "event_readiness_for_common_clock": normalized,
            "actions": actions}


def absent_rows(event, arm, status, reason):
    rows = [{"condition_id": condition, "status": "not_run" if status == "not_run" else "error",
             "asset_id": None, "requested_shares": None, "limit_price": None, "reason_code": reason,
             "eligible_action_intent": False, "explicit_size_and_limit_present": False} for condition in event["conditions"]]
    return {"arm": arm, "status": status, "reason_code": reason, "event_readiness_for_common_clock": None, "actions": rows}


def gate_arm(event, arm, folder, deadline, bindings):
    filenames = ("method", "request", "response", "readiness")
    if folder is None:
        return absent_rows(event, arm, "not_run", "no_submission_provided")
    directory = folder / event["event_date_et"] / arm
    sources = {filename: directory / f"{filename}.json" for filename in filenames}
    present = sum(path.is_file() for path in sources.values())
    if present == 0:
        return absent_rows(event, arm, "not_run", "no_submission_provided")
    if present != len(sources):
        return absent_rows(event, arm, "evidence_rejected", "incomplete_commitment_artifacts")
    try:
        loaded = {name: (json_file(path, bindings), bindings[str(path.resolve())]) for name, path in sources.items()}
        return verify_submission(event, arm, loaded, deadline)
    except Rejected as error:
        return absent_rows(event, arm, "evidence_rejected", error.reason)
    except (OSError, KeyError, TypeError, ArithmeticError, ValueError):
        return absent_rows(event, arm, "evidence_rejected", "malformed_commitment_artifacts")


def paired_rows(event, folder, schedule, bindings):
    deadline = exact_time(schedule["deadline_exclusive_utc"]) if schedule is not None else None
    arms = {arm: gate_arm(event, arm, folder, deadline, bindings) for arm in ARMS}
    ready = {key: value["event_readiness_for_common_clock"] for key, value in arms.items()}
    complete_readiness = all(item is not None for item in ready.values())
    common_ready = CLOCK["independent_readiness"](event, ready)[0] if complete_readiness else None
    by_arm = {key: {action["condition_id"]: action for action in value["actions"]} for key, value in arms.items()}
    status = [{"condition_id": condition, "paired_action_intents_available": complete_readiness and all(
                   by_arm[arm][condition]["eligible_action_intent"] for arm in ARMS)} for condition in event["conditions"]]
    return {**{key: value for key, value in event.items() if key != "conditions"},
            "event_roster": [{"condition_id": key, "yes_asset_id": value[0], "no_asset_id": value[1]}
                             for key, value in event["conditions"].items()],
            "common_deadline_exclusive_utc": deadline.isoformat() if deadline else None,
            "common_counterfactual_ready_utc": common_ready.isoformat() if common_ready else None,
            "both_method_commitments_clock_consistent": complete_readiness, "arms": arms, "paired_conditions": status,
            "all_conditions_have_paired_intent": all(row["paired_action_intents_available"] for row in status),
            "executable_orders": 0, "historical_readiness_authenticated": False, "eligible_for_market_return": False}


def write_fixture(folder, event, arm, scenario=None):
    directory = folder / event["event_date_et"] / arm
    directory.mkdir(parents=True, exist_ok=True)
    common = {key: event[key] for key in ("event_date_et", "event_group")} | {"arm": arm}
    method = {"schema": "polymarket_method_manifest_v1", "arm": arm, "method_id": f"fixture-{arm}",
              "method_version": "1", "method_artifact_sha256": "a" * 64, "method_config_sha256": "b" * 64,
              "input_scope": ONLY_INPUT, "action_contract": ACTION_CONTRACT}
    request = {"schema": "polymarket_action_request_v1", **common, "method_manifest_sha256": digest(canonical(method)),
               "packet_sha256": event["packet_sha256"], "transport_sha256": event["transport_sha256"],
               "input_cutoff_utc": event["decision_time_utc"], "predictor_input_scope": ONLY_INPUT,
               "external_context_enabled": False}
    if scenario == "wrong_packet":
        request["packet_sha256"] = "c" * 64
    elif scenario == "higher_context":
        request["book_context"] = []
    condition = next(iter(event["conditions"]))
    asset = event["conditions"][condition][0]
    rows = [{"condition_id": key, "status": "intentional_flat", "asset_id": None, "requested_shares": None,
             "limit_price": None, "reason_code": None} for key in event["conditions"]]
    if arm == "agent":
        rows[0].update(status="buy_intent", asset_id=asset)
    if scenario == "wrong_asset":
        rows[0]["asset_id"] = "999"
    elif scenario == "wrong_condition":
        rows[0]["condition_id"] = "unknown"
    elif scenario == "partial_sizing":
        rows[0]["requested_shares"] = "2"
    elif scenario in UNAVAILABLE:
        rows[0].update(status=scenario, asset_id=None, reason_code="fixture_status")
    start = exact_time(event["decision_time_utc"])
    historical = {"time_basis": HISTORICAL_BASIS, "request_committed_utc": start.isoformat(),
                  "response_validated_utc": (start + timedelta(seconds=1 if arm == "agent" else 2)).isoformat()}
    local = {"time_basis": LOCAL_BASIS, "request_committed_utc": "2030-01-01T00:00:00+00:00",
             "response_validated_utc": "2030-01-01T00:00:01+00:00"}
    if scenario == "local_only":
        historical = None
    elif scenario == "clock_unknown":
        historical["time_basis"] = "archive_assumed_utc"
    elif scenario == "cutoff_crossing":
        historical["request_committed_utc"] = (start - timedelta(microseconds=1)).isoformat()
    elif scenario == "deadline_tie":
        historical["response_validated_utc"] = (start + timedelta(seconds=10)).isoformat()
    response = {"schema": "polymarket_action_response_v1", **common, "request_sha256": digest(canonical(request)),
                "method_manifest_sha256": request["method_manifest_sha256"], "condition_actions": rows}
    readiness = {"schema": "polymarket_action_readiness_v1", **common, "request_sha256": response["request_sha256"],
                 "method_manifest_sha256": request["method_manifest_sha256"], "response_sha256": digest(canonical(response)),
                 "event_clock": historical, "local_clock": local}
    if scenario == "response_substitution":
        response["condition_actions"][0]["requested_shares"] = "2"
        response["condition_actions"][0]["limit_price"] = "0.25"
    for name, record in (("method", method), ("request", request), ("response", response), ("readiness", readiness)):
        (directory / f"{name}.json").write_bytes(canonical(record))


def artificial_checks(event):
    cutoff = exact_time(event["decision_time_utc"])
    fake = {**event, "event_group": "synthetic-shared-evidence-fixture", "packet_sha256": "1" * 64,
            "transport_sha256": "2" * 64, "conditions": {"fixture_condition_a": ("101", "102"),
                                                      "fixture_condition_b": ("201", "202")}}
    schedule = {"deadline_exclusive_utc": (cutoff + timedelta(seconds=10)).isoformat()}
    with TemporaryDirectory() as sandbox:
        folder = Path(sandbox)
        write_fixture(folder, fake, "agent")
        write_fixture(folder, fake, "kalman")
        good = paired_rows(fake, folder, schedule, {})
        checks = {"shared_hash_and_two_method_readiness": good["all_conditions_have_paired_intent"]
                  and good["common_counterfactual_ready_utc"] == (cutoff + timedelta(seconds=2)).isoformat(),
                  "unsized_buy_has_no_parameter_default": good["arms"]["agent"]["actions"][0]["requested_shares"] is None
                  and good["arms"]["agent"]["actions"][0]["limit_price"] is None,
                  "positive_commitment_still_places_no_orders": good["executable_orders"] == 0,
                  "missing_common_deadline_blocks_readiness": not paired_rows(fake, folder, None, {})[
                      "both_method_commitments_clock_consistent"]}
        for mutation, status, reason in (
            ("wrong_packet", "evidence_rejected", "wrong_or_expanded_predictor_input"),
            ("higher_context", "evidence_rejected", "unexpected_request_fields"),
            ("wrong_asset", "evidence_rejected", "wrong_native_asset_for_buy_intent"),
            ("wrong_condition", "evidence_rejected", "unexpected_condition"),
            ("partial_sizing", "evidence_rejected", "partial_buy_parameters"),
            ("local_only", "local_only_no_historical_readiness", None),
            ("clock_unknown", "evidence_rejected", "unknown_or_mixed_readiness_clock"),
            ("cutoff_crossing", "evidence_rejected", "request_before_data_cutoff"),
            ("deadline_tie", "counterfactual_output_late", None),
            ("response_substitution", "evidence_rejected", "commitment_hash_mismatch"),
        ):
            write_fixture(folder, fake, "agent", mutation)
            actual = paired_rows(fake, folder, schedule, {})
            checked = actual["arms"]["agent"]
            checks[mutation] = (checked["status"] == status and checked.get("reason_code") == reason
                                and not actual["both_method_commitments_clock_consistent"])
        for status in UNAVAILABLE:
            write_fixture(folder, fake, "agent", status)
            actual = paired_rows(fake, folder, schedule, {})
            checks[f"distinguishes_{status}"] = (
                actual["arms"]["agent"]["actions"][0]["status"] == status
                and not actual["paired_conditions"][0]["paired_action_intents_available"]
                and actual["paired_conditions"][1]["paired_action_intents_available"]
            )
        checks["missing_submission_preserves_roster"] = len(paired_rows(fake, None, None, {})["arms"]["agent"]["actions"]) == 2
    require(all(checks.values()), f"failed_artificial_checks:{[name for name, ok in checks.items() if not ok]}")
    return checks


def export(output, submissions, schedule):
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}")
    bindings = {str(CLOCK_PATH): digest(CLOCK_PATH.read_bytes())}
    events = build_events(bindings)
    artificial = artificial_checks(events[DATES[0]])
    schedules = read_schedule(schedule, events, bindings)
    results = [paired_rows(event, submissions, schedules.get(date), bindings) for date, event in events.items()]
    condition_slots = sum(len(event["event_roster"]) for event in results)
    status = Counter(arm["status"] for event in results for arm in event["arms"].values())
    actionable = sum(row["paired_action_intents_available"] for event in results for row in event["paired_conditions"])
    files = {"paired_commitment_status_by_event.json": canonical(results), "artificial_commitment_checks.json": canonical(artificial)}
    report = {"state": "offline_action_commitment_gate_verified", "development_only": True,
              "recorded_at_utc": datetime.now(UTC).isoformat(), "events": len(results), "condition_slots": condition_slots,
              "condition_arm_slots": len(ARMS) * condition_slots, "paired_condition_intents": actionable,
              "arm_commitment_status_counts": dict(status), "artificial_checks_passed": sum(artificial.values()),
              "upstream_and_submission_sha256": bindings, "runner_sha256": digest(Path(__file__).read_bytes()),
              "files_sha256": {name: digest(body) for name, body in files.items()}, "network_calls": 0, "models_run": 0,
              "orders_placed": 0, "orders_simulated": 0, "settlement_outcomes_read": False, "returns_computed": False,
              "historical_readiness_authenticated": False,
              "limitations": ["The request binds only exact 85 predictor data and a declaration disabling external inputs. The gate does not attest runtime isolation, authenticate model training inputs, or inspect model execution.",
                              "The exact readiness receipt is hash-bound to the response. Local timestamps are separate from the counterfactual settings; the latter never authenticate real historical execution.",
                              "Unspecified buy sizing or limits remain null. A validated intent does not create an order or satisfy liquidity, execution, costs, settlement or return-accounting prerequisites.",
                              "Conditional statuses and missing methods are preserved. No absent or unavailable response counts as a zero-return observation."]}
    output.mkdir(parents=True, exist_ok=False)
    for name, body in files.items():
        (output / name).write_bytes(body)
    (output / "completion.json").write_bytes(canonical(report))
    print(f"{len(results)} development events, {condition_slots} conditions, {actionable} paired intents, {sum(artificial.values())} artificial checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--submissions", type=Path)
    parser.add_argument("--schedule", type=Path)
    arguments = parser.parse_args()
    export(arguments.output, arguments.submissions, arguments.schedule)
