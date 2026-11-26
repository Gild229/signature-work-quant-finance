"""Self-check the V2 evaluation bridge with artificial decisions and labels only."""

import argparse
import importlib.util
import json
import math
import sys
from hashlib import sha256
from pathlib import Path


LEDGER_ID = sha256(b"artificial V2 evaluation self-check roster").hexdigest()
EXECUTION_ID = "artificial_account_arithmetic_v1"
ACTIONS = ("buy_yes", "buy_no", "flat")
EVENTS = ("fixture-z-first", "fixture-a-second", "fixture-m-third")
DECISIONS = tuple(
    {
        "event_group": EVENTS[day - 1],
        "condition_id": f"0x{number:064x}",
        "decision_time_utc": f"2000-01-{day:02}T10:00:00+00:00",
    }
    for day, number in ((1, 1), (1, 2), (2, 3), (3, 4))
)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def rejects(call, title):
    try:
        call()
    except ValueError:
        return
    raise AssertionError(f"Expected rejection: {title}")


def import_neighbor(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def forecast_rows(arm, values, kind):
    return [
        {
            **decision,
            "input_ledger_id": LEDGER_ID,
            "arm": arm,
            "method_id": f"artificial_{arm}",
            "method_version": "fixture_v1",
            "issued_at_utc": decision["decision_time_utc"],
            "status": "valid",
            "reason_code": None,
            "probability": value if kind == "probability" else None,
            "action": value if kind == "action" else None,
        }
        for decision, value in zip(DECISIONS, values, strict=True)
    ]


def replace_at(rows, index, **changes):
    return [dict(row, **changes) if i == index else dict(row) for i, row in enumerate(rows)]


def check_forecasts(bridge, metrics):
    agent = forecast_rows("agent", (1.0, 0.0, 0.5, 0.5), "probability")
    quant = forecast_rows("quant", (0.5, 0.5, 1.0, 0.5), "probability")
    # Serialize both forecasts before constructing the separate artificial outcome ledger.
    agent = json.loads(json.dumps(agent, allow_nan=False))
    quant = json.loads(json.dumps(quant, allow_nan=False))
    keys = list(bridge.validate_fixture_arms(list(DECISIONS), agent, quant, LEDGER_ID, "probability"))
    expected_keys = [tuple(d[k] for k in ("event_group", "condition_id", "decision_time_utc"))
                     for d in DECISIONS]
    require(keys == expected_keys, "The artificial fixture must retain all keys in cutoff order")
    labels = [dict(decision, settlement_yes=value)
              for decision, value in zip(DECISIONS, (1, 0, 1, 0), strict=True)]

    def brier(a, q, outcomes=labels, policy="require_complete"):
        return metrics.paired_brier(keys, a, q, outcomes, ledger_id=LEDGER_ID, missing_policy=policy)

    complete = brier(agent, quant)
    by_event = {row["event_group"]: row for row in complete["events"]}
    require(complete["difference_sign"] == "positive_favours_agent", "Check the Brier sign convention")
    require(complete["matched_forecasts"] == 4 and complete["events_with_paired_forecasts"] == 3,
            "The complete Brier fixture must include all decisions and events")
    require([by_event[event]["quant_minus_agent"] for event in EVENTS] == [0.25, -0.25, 0.0],
            "Brier comparison must handle both directions and a tie")
    require(complete["equal_event_mean_difference"] == 0.0
            and complete["equal_contract_mean_difference"] == 0.0625,
            "Event and contract weighting must keep their respective denominators")

    failed = replace_at(agent, 2, probability=None, status="failed", reason_code="artificial_failure")
    abstained = replace_at(quant, 1, probability=None, status="abstained", reason_code="artificial_abstention")
    bridge.validate_fixture_arms(list(DECISIONS), failed, abstained, LEDGER_ID, "probability")
    rejects(lambda: brier(failed, abstained), "require_complete with an explicit failure and abstention")
    diagnostic = brier(failed, abstained, policy="complete_case_diagnostic")
    empty = next(row for row in diagnostic["events"] if row["event_group"] == EVENTS[1])
    require(diagnostic["expected_decisions"] == 4 and diagnostic["eligible_events"] == 3
            and diagnostic["matched_forecasts"] == 2 and diagnostic["events_with_paired_forecasts"] == 2
            and diagnostic["arm_status_counts"] == {"agent": {"valid": 3, "failed": 1},
                                                     "quant": {"valid": 3, "abstained": 1}},
            "The complete-case diagnostic must keep missing-output denominators")
    require(empty["roster_size"] == 1 and empty["matched_forecasts"] == 0
            and all(empty[key] is None for key in ("agent_brier", "quant_brier", "quant_minus_agent")),
            "An event with no pair must remain in coverage and have no score")

    def validate(a, q):
        return bridge.validate_fixture_arms(list(DECISIONS), a, q, LEDGER_ID, "probability")

    rejects(lambda: validate(agent[:-1], quant[:-1]), "same decision omitted by both arms")
    rejects(lambda: brier(agent, quant, labels[:-1]), "missing evaluator label")
    rejects(lambda: brier(agent, quant, labels[:-1] + [labels[0]]), "duplicate evaluator label")
    rejects(lambda: validate(replace_at(agent, 0, input_ledger_id="different_input"), quant),
            "forecast bound to another input ledger")
    for issuance in ("2000-01-01T09:59:59+00:00", "2000-01-01T10:00:01+00:00"):
        rejects(lambda: validate(replace_at(agent, 0, issued_at_utc=issuance), quant),
                "artificial forecast issued at a different instant from the named cutoff")
    rejects(lambda: validate(replace_at(agent, 0, status="failed", reason_code="artificial_failure"), quant),
            "a failed forecast with a non-null probability")
    return [
        "brier_signs_tie_and_event_vs_contract_weighting",
        "explicit_failure_abstention_and_no_pair_event",
        "full_roster_and_evaluator_label_coverage",
        "forecast_issuance_shared_input_and_payload_validation",
    ]


def account_rows(end_values):
    return [
        {
            "event_group": event,
            "execution_protocol_id": EXECUTION_ID,
            "status": status,
            "starting_equity": 100,
            "ending_equity_net": ending,
        }
        for event, (status, ending) in zip(EVENTS, end_values, strict=True)
    ]


def check_strategy(bridge, metrics):
    agent = forecast_rows("agent", ("buy_yes", "buy_no", "flat", "flat"), "action")
    quant = forecast_rows("quant", ("buy_no", "buy_yes", "flat", "flat"), "action")
    bridge.validate_fixture_arms(list(DECISIONS), agent, quant, LEDGER_ID, "action", actions=ACTIONS)
    rejects(lambda: bridge.validate_fixture_arms(list(DECISIONS), replace_at(agent, 0, action="unknown"),
                                                quant, LEDGER_ID, "action", actions=ACTIONS),
            "artificial action outside the common vocabulary")

    agent = account_rows((("traded", 110), ("traded", 90), ("valid_flat", 100)))
    quant = account_rows((("traded", 90), ("traded", 110), ("valid_flat", 100)))

    def equity(a, q):
        return metrics.paired_event_net_equity(EVENTS, a, q, execution_protocol_id=EXECUTION_ID)

    result = equity(agent, quant)
    by_event = {row["event_group"]: row for row in result["events"]}
    require(result["difference_sign"] == "positive_favours_agent" and result["matched_events"] == 3
            and math.isclose(by_event[EVENTS[0]]["agent_minus_quant"], 0.2)
            and math.isclose(by_event[EVENTS[1]]["agent_minus_quant"], -0.2)
            and by_event[EVENTS[2]]["agent_minus_quant"] == 0.0,
            "Account arithmetic must cover both directions, a flat tie and shared starting capital")
    failed = replace_at(quant, 2, status="failed", ending_equity_net=None)
    failure_result = equity(agent, failed)
    no_pair = next(row for row in failure_result["events"] if row["event_group"] == EVENTS[2])
    require(failure_result["expected_events"] == 3 and failure_result["matched_events"] == 2
            and no_pair["agent_status"] == "valid_flat" and no_pair["agent_net_return"] == 0.0
            and no_pair["quant_status"] == "failed" and no_pair["quant_net_return"] is None
            and no_pair["agent_minus_quant"] is None,
            "A valid flat account has zero change while a failed account has no change measurement")
    rejects(lambda: equity(agent, replace_at(quant, 0, starting_equity=101)), "different starting capital")
    rejects(lambda: equity(agent, replace_at(quant, 0, execution_protocol_id="different_protocol")),
            "different execution assumptions")
    rejects(lambda: equity(agent, replace_at(quant, 2, ending_equity_net=99)), "value changes in a flat account")
    rejects(lambda: equity(agent, replace_at(quant, 2, status="failed")), "failed account with ending equity")
    return [
        "common_strategy_action_vocabulary",
        "account_arithmetic_both_directions_and_flat_tie",
        "failed_account_distinct_from_valid_flat",
        "capital_execution_identifier_and_account_status_validation",
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New JSON receipt, never overwritten")
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    runner = Path(__file__).resolve()
    bridge_file = runner.with_name("24_prepare_polymarket_v2_evaluation.py")
    metrics_file = runner.with_name("18_polymarket_paired_endpoint_metrics.py")
    pairing_file = runner.with_name("16_validate_polymarket_pairing.py")
    bridge = import_neighbor("v2_evaluation_bridge", bridge_file)
    metrics = import_neighbor("paired_endpoint_metrics", metrics_file)
    checks = check_forecasts(bridge, metrics) + check_strategy(bridge, metrics)
    receipt = {
        "role": "artificial software self-check only",
        "status": "passed",
        "artificial_event_groups": len(EVENTS),
        "artificial_decisions": len(DECISIONS),
        "check_groups_passed": len(checks),
        "check_groups": checks,
        "source_sha256": {path.name: sha256(path.read_bytes()).hexdigest()
                          for path in (runner, bridge_file, metrics_file, pairing_file)},
        "real_market_labels_loaded": False,
        "real_predictions_or_strategy_runs": 0,
        "real_market_performance_measured": False,
        "formal_endpoint_selected": False,
    }
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(receipt, output, indent=2, allow_nan=False)
        output.write("\n")
    print(f"Passed {len(checks)} artificial check groups across {len(EVENTS)} events. Receipt: {args.output}")


if __name__ == "__main__":
    main()
