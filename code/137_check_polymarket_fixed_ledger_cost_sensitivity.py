import argparse
from collections import Counter
from datetime import UTC, datetime
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
OUTPUT = ROOT / "polymarket_fixed_ledger_cost_sensitivity_20261126"
REHEARSAL = ROOT / "polymarket_benchmark_end_to_end_rehearsal_20261126"
PAIRED_PATH = HERE / "122_aggregate_polymarket_paired_event_cash.py"
INTEGRATION_PATH = HERE / "124_rehearse_polymarket_benchmark_end_to_end.py"
PAIRED = runpy.run_path(str(PAIRED_PATH))
ARMS = PAIRED["ARMS"]
FRACTION = PAIRED["fraction_record"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def exact_or_none(value):
    return None if value is None else FRACTION(value)


def sign(value):
    if value is None:
        return None
    return "agent_advantage" if value > 0 else ("kalman_advantage" if value < 0 else "tie")


def root_on_cost_vector(base, relative_cost, checks):
    if base is None or relative_cost is None:
        return {"status": "unavailable", "multiplier": None}
    if relative_cost == 0:
        return {"status": "all_scales_tie_algebraically" if base == 0 else "no_crossing_at_any_scale", "multiplier": None,
                "terminal_cash_feasibility_still_required": any(charge > 0 for charge, _ in checks)}
    scale = Fraction(base) / Fraction(relative_cost)
    if scale < 0:
        return {"status": "requires_negative_incremental_cost_scale", "multiplier": None}
    implied = [scale * charge for charge, _ in checks]
    whole_atoms = all(cost.denominator == 1 for cost in implied)
    balance_funded = all(cost <= cash for cost, (_, cash) in zip(implied, checks, strict=True))
    return {"status": "algebraic_tie", "multiplier": FRACTION(scale), "all_scaled_costs_are_whole_pusd_atoms": whole_atoms,
            "all_scaled_costs_fit_fixed_terminal_cash": balance_funded,
            "attainable_under_exact_terminal_charge_convention": whole_atoms and balance_funded,
            "execution_or_fill_feasibility_established": False}


def validated_cost_matrix(groups, scenario):
    require(isinstance(scenario, dict) and scenario.keys() == {"case_id", "incremental_pusd_atoms_by_event"}
            and PAIRED["identifier"](scenario["case_id"]), "Supply an explicit cost case ID and complete arm/date matrix")
    amounts = scenario["incremental_pusd_atoms_by_event"]
    require(isinstance(amounts, dict) and amounts.keys() == set(groups),
            "Cost scenario must name every declared event exactly once")
    for matrix in amounts.values():
        require(isinstance(matrix, dict) and matrix.keys() == set(ARMS) and all(
            atoms is None or PAIRED["unsigned"](atoms) for atoms in matrix.values()
        ), "Each arm charge must be explicit exact nonnegative pUSD atoms or explicit unknown")
    return amounts


def fixed_account(account, charge, initial):
    baseline = account["ending_pusd_atoms"]
    if baseline is None:
        status, adjusted = "baseline_cash_unavailable", None
    elif charge is None:
        status, adjusted = "incremental_cost_unavailable", None
    elif charge > baseline:
        status, adjusted = "incremental_charge_exceeds_fixed_terminal_cash", None
    else:
        status, adjusted = "fixed_ledger_terminal_charge_computed", baseline - charge
    return {"baseline_status": account["status"], "sensitivity_status": status, "baseline_ending_pusd_atoms": baseline,
            "incremental_terminal_charge_pusd_atoms": charge, "adjusted_ending_pusd_atoms": adjusted,
            "adjusted_net_cash_change_pusd_atoms": None if adjusted is None else adjusted - initial,
            "adjusted_net_return": None if adjusted is None else FRACTION(Fraction(adjusted - initial, initial))}


def sensitivity(event_groups, arms, cost_cases, *, execution_protocol_id, estimand=None):
    require(estimand is None or estimand == PAIRED["EVENT_EQUAL"], "Only explicit event-equal aggregation is supported here")
    baseline = PAIRED["summarize_cash"](event_groups, arms, execution_protocol_id=execution_protocol_id)
    require(isinstance(cost_cases, list) and cost_cases, "At least one explicit incremental-cost case is required")
    case_ids = set()
    reports = []
    for scenario in cost_cases:
        charges = validated_cost_matrix(event_groups, scenario)
        case_id = scenario["case_id"]
        require(case_id not in case_ids, "Duplicate cost case ID")
        case_ids.add(case_id)
        events, known_base, known_shock, feasible_checks, adjusted_ratios = [], [], [], [], []
        for row in baseline["retained_events"]:
            group = row["event_group"]
            start = row["common_starting_pusd_atoms_per_arm"]
            accounts = {arm: fixed_account(row["arms"][arm], charges[group][arm], start) for arm in ARMS}
            initial_d = row["paired_net_cash_difference_pusd_atoms"]
            costs = tuple(charges[group][arm] for arm in ARMS)
            extra_d = None if None in costs else costs[0] - costs[1]
            adjusted = tuple(accounts[arm]["adjusted_ending_pusd_atoms"] for arm in ARMS)
            adjusted_d = None if None in adjusted else adjusted[0] - adjusted[1]
            adjusted_ratio = None if adjusted_d is None else Fraction(adjusted_d, start)
            base_ratio = None if initial_d is None else Fraction(initial_d, start)
            extra_ratio = None if extra_d is None else Fraction(extra_d, start)
            if initial_d is not None and extra_d is not None:
                per_event_checks = [(charges[group][arm], row["arms"][arm]["ending_pusd_atoms"]) for arm in ARMS]
                feasible_checks.extend(per_event_checks)
                known_base.append(base_ratio)
                known_shock.append(extra_ratio)
                crossing = root_on_cost_vector(initial_d, extra_d, per_event_checks)
            else:
                crossing = root_on_cost_vector(None, None, ())
            if adjusted_ratio is not None:
                require(adjusted_d == initial_d - extra_d, "Fixed-ledger adjusted cash difference does not reconcile")
                adjusted_ratios.append(adjusted_ratio)
            events.append({"event_group": group, "common_starting_pusd_atoms_per_arm": start, "arms": accounts,
                           "baseline_agent_minus_kalman_pusd_atoms": initial_d,
                           "incremental_charge_agent_minus_kalman_pusd_atoms": extra_d,
                           "adjusted_agent_minus_kalman_pusd_atoms": adjusted_d,
                           "adjusted_paired_net_return_difference": exact_or_none(adjusted_ratio),
                           "net_incremental_agent_minus_kalman_charge_for_tie_pusd_atoms": initial_d,
                           "baseline_comparison_direction": sign(initial_d), "adjusted_comparison_direction": sign(adjusted_d),
                           "break_even_along_declared_cost_vector": crossing})
        n = len(events)
        aggregate, crossing = None, None
        if estimand == PAIRED["EVENT_EQUAL"]:
            if len(known_base) == n:
                baseline_mean = sum(known_base, Fraction(0)) / n
                shock_mean = sum(known_shock, Fraction(0)) / n
                crossing = root_on_cost_vector(baseline_mean, shock_mean, feasible_checks)
            if len(adjusted_ratios) == n:
                mean = sum(adjusted_ratios, Fraction(0)) / n
                aggregate = {"event_equal_adjusted_mean_difference": FRACTION(mean), "comparison_direction": sign(mean)}
        reports.append({"case_id": case_id, "expected_paired_events": n, "paired_events_with_adjusted_differences": len(adjusted_ratios),
                        "unavailable_event_groups": [row["event_group"] for row in events
                                                     if row["adjusted_paired_net_return_difference"] is None],
                        "cohort_estimate_requested": estimand, "adjusted_cohort_aggregate": aggregate,
                        "cohort_algebraic_break_even": crossing, "retained_events": events,
                        "arm_sensitivity_status_counts": {arm: dict(Counter(row["arms"][arm]["sensitivity_status"] for row in events))
                                                          for arm in ARMS}})
    return {"schema": "polymarket_fixed_ledger_incremental_cash_sensitivity_v1",
            "baseline_cash_reconciliation": "validated_by_122_exact_pusd_atoms", "execution_protocol_id": execution_protocol_id,
            "currency": "pUSD", "currency_base_unit_decimals": 6, "cost_timing": "terminal_charge_on_frozen_ledger",
            "comparison_difference_sign": "agent_minus_kalman", "observed_or_executable_return_bounds": False,
            "fills_recomputed": False, "venue_fees_or_models_selected": False, "cases": reports}


def load_rehearsal(bindings):
    claim_path, source_path = (REHEARSAL / key for key in ("completion.json", "artificial_net_return_end_to_end.json"))
    claim_bytes, source_bytes = claim_path.read_bytes(), source_path.read_bytes()
    cash_only = PAIRED["ROW_FIELDS"] | {"agent", "kalman", "artificial_only", "events", "event_accounts", "all_declared_events",
                                       "expected_events", "reconciled_paired_events", "unavailable_paired_events",
                                       "paired_net_cash_difference_pusd_atoms", "retained_events"}
    claim = json.loads(claim_bytes)
    source = json.loads(source_bytes, object_hook=lambda row: {key: row[key] for key in row.keys() & cash_only})
    for path in (claim_path, source_path, PAIRED_PATH, INTEGRATION_PATH):
        bindings[str(path)] = digest(path.read_bytes())
    require(claim["files_sha256"][source_path.name] == bindings[str(source_path)]
            and all(claim["source_files_sha256"][str(path)] == bindings[str(path)] for path in (PAIRED_PATH, INTEGRATION_PATH))
            and source["artificial_only"] and claim["actual_market_results"] == claim["held_out_market_inputs_read"] == 0,
            "Source is not the sealed artificial 124 end-to-end ledger")
    groups = [row["event_group"] for row in source["events"]]
    arms = {arm: [row["event_accounts"][arm] for row in source["events"]] for arm in ARMS}
    protocol = source["all_declared_events"]["execution_protocol_id"]
    base = PAIRED["summarize_cash"](groups, arms, execution_protocol_id=protocol, estimand=PAIRED["EVENT_EQUAL"])
    retained = source["all_declared_events"]
    require(all(base[k] == retained[k] for k in ("expected_events", "reconciled_paired_events", "unavailable_paired_events"))
            and all(all(given[key] == expected[key] for key in ("event_group", "paired_net_cash_difference_pusd_atoms"))
                    for given, expected in zip(base["retained_events"], retained["retained_events"], strict=True)),
            "Canonical artificial event cash differs from retained 124 summary")
    return groups, arms, protocol


def cost_case(case_id, groups, costs=None):
    amounts = {group: {arm: 0 for arm in ARMS} for group in groups}
    for (group, arm), value in (costs or {}).items():
        amounts[group][arm] = value
    return {"case_id": case_id, "incremental_pusd_atoms_by_event": amounts}


def exact_root_tests():
    half = root_on_cost_vector(1, 2, ((3, 10), (1, 10)))
    unfunded = root_on_cost_vector(6, 2, ((3, 0), (1, 100)))
    return {"fractional_atom_root_is_reported_but_not_rounded_or_admissible": half["multiplier"] == FRACTION(Fraction(1, 2))
            and not half["attainable_under_exact_terminal_charge_convention"],
            "unfunded_algebraic_tie_is_not_a_cash_path": unfunded["multiplier"] == FRACTION(Fraction(3))
            and not unfunded["all_scaled_costs_fit_fixed_terminal_cash"],
            "equal_increments_cannot_erase_nonzero_difference": root_on_cost_vector(1, 0, ())["status"] == "no_crossing_at_any_scale",
            "zero_base_and_relative_cost_tie_at_all_scales_algebraically":
                root_on_cost_vector(0, 0, ((1, 100), (1, 100)))["status"] == "all_scales_tie_algebraically",
            "negative_scale_is_not_a_nonnegative_cost_crossing":
                root_on_cost_vector(-5, 2, ())["status"] == "requires_negative_incremental_cost_scale"}


def fixtures(groups, arms, protocol):
    first, second = completed = groups[:2]
    completed_arms = {arm: arms[arm][:2] for arm in ARMS}
    paired_call = lambda cases, estimand=PAIRED["EVENT_EQUAL"]: sensitivity(
        completed, completed_arms, cases, execution_protocol_id=protocol, estimand=estimand)
    zero_case = cost_case("zero", completed)
    exact = cost_case("two_exact_ties", completed, {(first, "agent"): 592_600, (second, "kalman"): 592_600})
    flipped = cost_case("both_directions_reverse", completed, {(first, "agent"): 800_000, (second, "kalman"): 800_000})
    same = cost_case("same_increment_each_arm", completed, {(group, arm): 10_000 for group in completed for arm in ARMS})
    unknown = cost_case("unknown_cost", completed, {(second, "kalman"): None})
    too_large = cost_case("unfunded_terminal_charge", completed, {(first, "agent"): 2_592_601})
    results = paired_call([zero_case, exact, flipped, same, unknown, too_large])
    by_case = {row["case_id"]: row for row in results["cases"]}
    def directions(case_id):
        return [row["adjusted_comparison_direction"] for row in by_case[case_id]["retained_events"]]
    all_groups = sensitivity(groups, arms, [cost_case("full_fixture_keeps_pending", groups)],
                             execution_protocol_id=protocol, estimand=PAIRED["EVENT_EQUAL"])
    unavailable = all_groups["cases"][0]
    checks = exact_root_tests() | {
        "zero_cost_recovers_both_original_directions": directions("zero") == ["agent_advantage", "kalman_advantage"],
        "equal_per_arm_terminal_costs_cancel_in_paired_difference": directions("same_increment_each_arm") == directions("zero"),
        "exact_whole_atom_break_even_creates_a_pair_tie": directions("two_exact_ties") == ["tie", "tie"],
        "the_original_directions_can_both_reverse": directions("both_directions_reverse") == ["kalman_advantage", "agent_advantage"],
        "explicit_unknown_cost_withholds_paired_and_cohort_values": by_case["unknown_cost"]["unavailable_event_groups"] == [second]
        and by_case["unknown_cost"]["adjusted_cohort_aggregate"] is None,
        "terminal_charge_larger_than_fixed_cash_does_not_create_unfunded_cash": (
            by_case["unfunded_terminal_charge"]["retained_events"][0]["arms"]["agent"]["adjusted_ending_pusd_atoms"] is None
        ),
        "five_unavailable_input_events_remain_in_full_fixture": unavailable["unavailable_event_groups"] == groups[2:]
        and unavailable["expected_paired_events"] == 7 and unavailable["adjusted_cohort_aggregate"] is None,
        "no_caller_estimand_leaves_cross_event_computations_null": paired_call([zero_case], None)["cases"][0][
            "adjusted_cohort_aggregate"] is None,
    }
    for description, case in (
        ("unlisted_event_cost_rejected", {"case_id": "extra", "incremental_pusd_atoms_by_event": {
            **zero_case["incremental_pusd_atoms_by_event"], "extra": {"agent": 0, "kalman": 0}}}),
        ("undocumented_arm_cost_rejected", {"case_id": "missing", "incremental_pusd_atoms_by_event": {
            first: {"agent": 0}, second: {"agent": 0, "kalman": 0}}}),
        ("float_and_bool_charges_rejected", {"case_id": "nonatoms", "incremental_pusd_atoms_by_event": {
            first: {"agent": 0.01, "kalman": False}, second: {"agent": 0, "kalman": 0}}}),
        ("negative_cost_not_assumed_to_be_authorized_credit", cost_case("negative", completed, {(first, "agent"): -1})),
    ):
        try:
            paired_call([case])
        except ValueError:
            checks[description] = True
        else:
            checks[description] = False
    require(all(checks.values()), f"Artificial fixed-ledger checks failed: {[key for key, value in checks.items() if not value]}")
    return results, all_groups, checks


def export(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    bindings = {}
    groups, arms, protocol = load_rehearsal(bindings)
    examples, incomplete, checks = fixtures(groups, arms, protocol)
    items = {"artificial_fixed_ledger_cost_examples.json": examples, "artificial_full_cohort_missing_cost_control.json": incomplete,
             "artificial_cost_sensitivity_checks.json": checks}
    output.mkdir(parents=True, exist_ok=False)
    files = {name: canonical(body) for name, body in items.items()}
    for name, body in files.items():
        (output / name).write_bytes(body)
    claim = {"state": "synthetic_terminal_cost_sensitivity_and_break_even_verified",
             "recorded_at_utc": datetime.now(UTC).isoformat(), "preverified_artificial_ledger_events": len(groups),
             "artificial_cost_sensitivity_checks_passed": sum(checks.values()),
             "source_files_sha256": bindings, "files_sha256": {name: digest(body) for name, body in files.items()},
             "runner_sha256": digest(Path(__file__).read_bytes()), "real_fee_rates_chosen": False,
             "model_runs": 0, "orders_placed": 0, "outcomes_read": 0, "market_results_computed": 0, "network_calls": 0,
             "execution_fills_recomputed": False, "established_any_executable_return_bounds": False,
             "limitations": ["An added terminal charge changes cash arithmetic with the observed synthetic fills unchanged.",
                             "If incurred before or during entry, altered fees can change affordable sizes, limits, rejected orders, and later cash. Those questions require re-execution.",
                             "Fee conventions, principal flows, size/lot restrictions, timing, cash redemption and conversion terms cannot be changed through this helper.",
                             "A zero or algebraic threshold is a cash comparison for a stated cost vector only. It says nothing about financing, liquidity or a physically achievable return."]}
    (output / "completion.json").write_bytes(canonical(claim))
    print(f"{len(checks)} checks on {len(groups)} sealed artificial event rows")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    export(parser.parse_args().output)
