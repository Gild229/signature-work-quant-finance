import argparse
from collections import Counter
from datetime import UTC, date, datetime
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import random
import re
import runpy
from statistics import median
from zoneinfo import ZoneInfo


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
REHEARSAL = ROOT / "polymarket_benchmark_end_to_end_rehearsal_20261126"
OUTPUT = ROOT / "polymarket_event_unit_uncertainty_rehearsal_20261126"
PAIRED_PATH = HERE / "122_aggregate_polymarket_paired_event_cash.py"
PAIRED = runpy.run_path(str(PAIRED_PATH))
NY = ZoneInfo("America/New_York")
DECLARATION = {"event_group", "event_date_et", "time_block_id"}
SETTING = {"method", "estimand", "nominal_confidence", "replicates", "random_seed", "minimum_complete_blocks",
           "cross_block_assumption", "design_reference_sha256"}
METHOD = "whole_declared_time_blocks_percentile_bootstrap"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def digest(data):
    return sha256(data).hexdigest()


def exact_ratio(record):
    require(isinstance(record, dict) and record.keys() == {"numerator", "denominator"}
            and all(isinstance(item, str) and re.fullmatch(r"-?[0-9]+", item) for item in record.values()),
            "Event returns need exact integer numerator and denominator strings")
    numerator, denominator = int(record["numerator"]), int(record["denominator"])
    require(denominator > 0, "Event return denominator must be positive")
    return Fraction(numerator, denominator)


def attach_units(report, declarations):
    require(isinstance(declarations, list) and declarations and report["difference_sign"] == "agent_minus_kalman"
            and report["currency"] == "pUSD" and report["currency_base_unit_decimals"] == 6
            and report["requested_estimand"] in (None, PAIRED["EVENT_EQUAL"]),
            "Supply event-return units from the same pUSD cash-account comparison")
    declared, seen = {}, set()
    blocks = {}
    previous_date, current_block = None, None
    for item in declarations:
        require(isinstance(item, dict) and item.keys() == DECLARATION
                and all(isinstance(item[key], str) and item[key].strip() == item[key] and item[key] for key in DECLARATION),
                "Every declaration must be only an event group, Eastern event date, and time block")
        group, date_text, block = (item[field] for field in ("event_group", "event_date_et", "time_block_id"))
        day = date.fromisoformat(date_text)
        require(day.isoformat() == date_text and (previous_date is None or day > previous_date)
                and group not in declared, "Require one unique event unit per Eastern date, in calendar order")
        require(block == current_block or block not in seen, "A declared time block cannot reappear after another block")
        current_block, previous_date = block, day
        seen.add(block)
        declared[group] = item
        blocks.setdefault(block, []).append(group)
    actual, differences = set(), {}
    for row in report["retained_events"]:
        group = row["event_group"]
        require(group in declared and group not in actual and set(row["arms"]) == set(PAIRED["ARMS"]),
                "Event comparison rows must match the declaration and retain both arms exactly once")
        actual.add(group)
        initial = row["common_starting_pusd_atoms_per_arm"]
        require(type(initial) is int and initial > 0, "Expected common positive pUSD starting cash")
        ending = tuple(row["arms"][arm]["ending_pusd_atoms"] for arm in PAIRED["ARMS"])
        for arm, amount in zip(PAIRED["ARMS"], ending, strict=True):
            status = row["arms"][arm]["status"]
            if status in PAIRED["COMPLETE"]:
                require(type(amount) is int and amount >= 0, "Complete arm lacks valid reconciled cash")
            else:
                require(status in PAIRED["UNAVAILABLE"] and amount is None, "Unavailable arm unexpectedly has ending cash")
        difference = row["paired_net_return_difference"]
        if any(amount is None for amount in ending):
            require(difference is None, "Unreconciled event unexpectedly provides a return")
        else:
            derived = exact_ratio(difference)
            require(derived == Fraction(ending[0] - ending[1], initial),
                    "Sealed paired return differs from exact net cash arithmetic")
            differences[group] = derived
    require(actual == declared.keys() and report["expected_events"] == len(declared)
            and report["reconciled_paired_events"] == len(differences)
            and report["unavailable_paired_events"] == len(declared) - len(differences),
            "An event row is missing or the comparator counts do not reconcile")
    return declared, blocks, differences


def settings(value):
    require(isinstance(value, dict) and value.keys() == SETTING and value["method"] == METHOD
            and value["estimand"] == PAIRED["EVENT_EQUAL"]
            and value["cross_block_assumption"] == "caller_assumes_exchangeable_time_blocks"
            and isinstance(value["design_reference_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", value["design_reference_sha256"]),
            "Specify the resampling design and cross-block assumption explicitly")
    text = value["nominal_confidence"]
    require(isinstance(text, str) and re.fullmatch(r"0\.[0-9]+", text) and 0 < Fraction(text) < 1,
            "Supply an exact nominal decimal confidence strictly between zero and one")
    replicates, minimum, seed = (value[key] for key in ("replicates", "minimum_complete_blocks", "random_seed"))
    require(type(replicates) is int and type(minimum) is int and minimum >= 2 and type(seed) is int,
            "Specify an integer seed, replicate count and at least two required blocks")
    tail = (1 - Fraction(text)) / 2
    require(replicates * tail >= 1, "Empirical replicate resolution does not support the requested central tail probability")
    return tail


def percentile(samples, probability):
    target = probability * len(samples)
    rank = -(-target.numerator // target.denominator)
    return samples[max(1, rank) - 1]


def resample_whole_blocks(blocks, differences, plan, tail):
    counts = tuple(len(groups) for groups in blocks.values())
    numerators = tuple(sum((differences[group] for group in groups), Fraction(0)) for groups in blocks.values())
    rng, replicates = random.Random(plan["random_seed"]), []
    for _ in range(plan["replicates"]):
        sampled = Counter(rng.randrange(len(counts)) for _ in counts)
        sum_returns = sum((numerators[index] * multiplicity for index, multiplicity in sampled.items()), Fraction(0))
        sum_events = sum(counts[index] * multiplicity for index, multiplicity in sampled.items())
        replicates.append(sum_returns / sum_events)
    replicates.sort()
    if replicates[0] == replicates[-1]:
        return None, 1
    lower, upper = (percentile(replicates, probability) for probability in (tail, 1 - tail))
    if lower == upper:
        return None, len(set(replicates))
    return {"lower": PAIRED["fraction_record"](lower), "upper": PAIRED["fraction_record"](upper),
            "nominal_confidence": plan["nominal_confidence"],
            "quantile_rule": "empirical_inverse_cdf_nearest_rank",
            "conditional_on_caller_declared_exchangeability": True}, len(set(replicates))


def describe_uncertainty(report, declarations, *, resampling=None):
    declared, blocks, differences = attach_units(report, declarations)
    block_rows = []
    for name, groups in blocks.items():
        amounts = [differences[group] for group in groups if group in differences]
        complete = len(amounts) == len(groups)
        block_rows.append({"time_block_id": name, "event_groups": groups,
                           "first_date_et": declared[groups[0]]["event_date_et"], "last_date_et": declared[groups[-1]]["event_date_et"],
                           "declared_events": len(groups), "reconciled_paired_events": len(amounts), "complete_block": complete,
                           "event_equal_mean_difference": PAIRED["fraction_record"](sum(amounts, Fraction(0)) / len(amounts))
                           if complete else None})
    observed = list(differences.values())
    unavailable = [group for group in declared if group not in differences]
    diagnostic = {"positive": sum(value > 0 for value in observed), "negative": sum(value < 0 for value in observed),
                  "exact_ties": sum(value == 0 for value in observed)}
    complete_blocks = sum(row["complete_block"] for row in block_rows)
    status, interval, support = "descriptive_only_no_resampling_design", None, None
    if resampling is not None:
        tail = settings(resampling)
        if unavailable:
            status = "declared_event_returns_unavailable"
        elif complete_blocks < resampling["minimum_complete_blocks"]:
            status = "too_few_complete_declared_blocks"
        else:
            interval, support = resample_whole_blocks(blocks, differences, resampling, tail)
            status = "conditional_resampling_interval" if interval else "degenerate_resampling_interval_withheld"
    return {"status": status, "declared_events": len(declared), "reconciled_paired_events": len(observed),
            "unavailable_event_groups": unavailable, "chronological_blocks": block_rows,
            "declared_time_blocks": len(blocks), "complete_time_blocks": complete_blocks,
            "declared_multievent_blocks": sum(len(group) > 1 for group in blocks.values()),
            "events_inside_declared_multievent_blocks": sum(len(group) for group in blocks.values() if len(group) > 1),
            "observed_event_difference_sign_counts": diagnostic,
            "full_cohort_exact_paired_median": None if unavailable else PAIRED["fraction_record"](median(observed)),
            "full_cohort_event_equal_mean_difference": None if unavailable else PAIRED["fraction_record"](
                sum(observed, Fraction(0)) / len(observed)
            ),
            "resampling_design": resampling, "distinct_resampling_statistics": support, "interval": interval,
            "sign_counts_are_descriptive": True, "cross_block_independence_verified": False,
            "formal_study_design_selected": False}


def artificial_design(group_names, block_names):
    return [{"event_group": group, "event_date_et": f"2000-01-{index:02}", "time_block_id": block}
            for index, (group, block) in enumerate(zip(group_names, block_names, strict=True), start=1)]


def artificial_summary(differences):
    arms = {arm: [] for arm in PAIRED["ARMS"]}
    for index, net in enumerate(differences):
        group = f"artificial-unit-{index}"
        for arm in arms:
            change = 0 if arm == "kalman" else net
            principal = 100 if arm == "agent" and change is not None else 0
            status = "intentional_flat" if arm == "kalman" else ("traded" if change is not None else "incomplete_action")
            arms[arm].append({"event_group": group, "execution_protocol_id": "fixture-unit-only-v1", "status": status,
                              "initial_pusd_atoms": 100, "ending_pusd_atoms": None if change is None else 100 + change,
                              "principal_pusd_atoms": None if change is None else principal,
                              "fee_pusd_atoms": None if change is None else 0,
                              "conversion_credit_pusd_atoms": None if change is None else principal + change})
    return PAIRED["summarize_cash"]([row["event_group"] for row in arms["agent"]], arms,
                                    execution_protocol_id="fixture-unit-only-v1")


def fixture_settings():
    return {"method": METHOD, "estimand": PAIRED["EVENT_EQUAL"], "nominal_confidence": "0.80",
            "replicates": 512, "random_seed": 14907, "minimum_complete_blocks": 2,
            "cross_block_assumption": "caller_assumes_exchangeable_time_blocks", "design_reference_sha256": "a" * 64}


def fixtures():
    report = artificial_summary((10, 20, 30, -40))
    groups = [row["event_group"] for row in report["retained_events"]]
    plan = artificial_design(groups, ("A", "A", "A", "B"))
    resampling = fixture_settings()
    description = describe_uncertainty(report, plan)
    resampled = describe_uncertainty(report, plan, resampling=resampling)
    missing = describe_uncertainty(artificial_summary((10, 20, None, -40)), plan, resampling=resampling)
    thin = describe_uncertainty(report, plan, resampling={**resampling, "minimum_complete_blocks": 3})
    degenerate = describe_uncertainty(artificial_summary((10, 10, 10, 10)), plan, resampling=resampling)
    tests = {"descriptive_default_has_no_interval_but_keeps_exact_sign_and_median": description["interval"] is None
             and description["observed_event_difference_sign_counts"] == {"positive": 3, "negative": 1, "exact_ties": 0}
             and description["full_cohort_exact_paired_median"] == PAIRED["fraction_record"](Fraction(3, 20)),
             "uneven_blocks_keep_event_level_point_weights": resampled["full_cohort_event_equal_mean_difference"]
             == PAIRED["fraction_record"](Fraction(1, 20)) and resampled["declared_multievent_blocks"] == 1,
             "whole_block_resampling_has_expected_exact_bounds": resampled["interval"]["lower"] == PAIRED["fraction_record"](Fraction(-2, 5))
             and resampled["interval"]["upper"] == PAIRED["fraction_record"](Fraction(1, 5)),
             "fixed_seed_reproduces_exact_interval": resampled == describe_uncertainty(report, plan, resampling=resampling),
             "missing_event_return_suppresses_interval_and_full_median": missing["interval"] is None
             and missing["full_cohort_exact_paired_median"] is None and missing["unavailable_event_groups"] == [groups[2]],
             "too_few_complete_blocks_withholds_interval": thin["status"] == "too_few_complete_declared_blocks" and thin["interval"] is None,
             "degenerate_support_withholds_interval": degenerate["interval"] is None and degenerate["distinct_resampling_statistics"] == 1}
    invalid = {
        "nested_strikes_on_duplicate_day_rejected": lambda: describe_uncertainty(report, [
            plan[0], {**plan[1], "event_date_et": plan[0]["event_date_et"]}, *plan[2:]]),
        "noncontiguous_block_membership_rejected": lambda: describe_uncertainty(
            report, artificial_design(groups, ("A", "B", "A", "C"))),
        "omitted_event_row_rejected": lambda: describe_uncertainty({**report, "retained_events": report["retained_events"][:3]}, plan),
        "unattested_block_exchangeability_rejected": lambda: describe_uncertainty(
            report, plan, resampling={**resampling, "cross_block_assumption": None}),
        "nominal_quantile_beyond_replicate_resolution_rejected": lambda: describe_uncertainty(
            report, plan, resampling={**resampling, "replicates": 4}),
    }
    for name, call in invalid.items():
        try:
            call()
        except ValueError:
            tests[name] = True
        else:
            tests[name] = False
    require(all(tests.values()), f"Artificial inference check failed: {[name for name, ok in tests.items() if not ok]}")
    return tests, resampled


def rehearsal(bindings):
    parent = HERE / "124_rehearse_polymarket_benchmark_end_to_end.py"
    summary_file = REHEARSAL / "completion.json"
    fixture_file = REHEARSAL / "artificial_net_return_end_to_end.json"
    for path in (summary_file, fixture_file, parent, PAIRED_PATH):
        bindings[str(path)] = digest(path.read_bytes())
    receipt, fixture = (json.loads(path.read_bytes()) for path in (summary_file, fixture_file))
    require(receipt["files_sha256"][fixture_file.name] == bindings[str(fixture_file)]
            and all(receipt["source_files_sha256"][str(path)] == bindings[str(path)] for path in (parent, PAIRED_PATH))
            and receipt["actual_market_results"] == receipt["held_out_market_inputs_read"] == 0
            and fixture["artificial_only"], "124 arithmetic fixtures differ from the sealed artificial end-to-end evidence")
    events = [{"event_group": row["event_group"],
               "event_date_et": datetime.fromisoformat(row["arrival_utc"]).astimezone(NY).date().isoformat(),
               "time_block_id": f"synthetic-block-{index//2}"} for index, row in enumerate(fixture["events"])]
    full = describe_uncertainty(fixture["all_declared_events"], events, resampling=fixture_settings())
    first_two = describe_uncertainty(fixture["complete_two_event_control"], events[:2], resampling=fixture_settings())
    require(full["status"] == "declared_event_returns_unavailable" and len(full["unavailable_event_groups"]) == 5
            and full["interval"] is None and first_two["status"] == "too_few_complete_declared_blocks"
            and first_two["full_cohort_exact_paired_median"] == PAIRED["fraction_record"](Fraction(0)),
            "End-to-end fixtures do not preserve availability and event dependence withholding")
    return {"all_seven_artificial_end_to_end_events": full, "two_reconciled_artificial_events_in_one_block": first_two}


def run(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    bindings = {}
    checks, positive = fixtures()
    sealed = rehearsal(bindings)
    output.mkdir(parents=True, exist_ok=False)
    values = {"artificial_inference_checks.json": checks, "artificial_exact_resampling_example.json": positive,
              "sealed_124_event_block_controls.json": sealed}
    for name, data in values.items():
        (output / name).write_bytes(canonical(data))
    receipt = {"state": "event_unit_uncertainty_interface_verified_on_artificial_controls",
               "recorded_at_utc": datetime.now(UTC).isoformat(), "artificial_checks_passed": sum(checks.values()),
               "sealed_124_controls_verified": len(sealed), "event_unit": "one paired result per Eastern event date",
               "formal_endpoint_or_resampling_design_selected": False, "actual_market_outcomes_read": 0,
               "models_run": 0, "orders_placed": 0, "market_intervals_computed": 0, "network_calls": 0,
               "runner_sha256": digest(Path(__file__).read_bytes()), "source_files_sha256": bindings,
               "files_sha256": {name: digest((output / name).read_bytes()) for name in values},
               "limitations": ["Whole-block intervals are conditional on the caller's stated cross-block exchangeability. This code neither verifies independence nor chooses a grouping.",
                               "Minimum complete blocks and nominal settings are caller inputs. Missing event returns and degenerate empirical interval support suppress interval output.",
                               "Sign counts and the exact event median are descriptive. No strike-level inference, assumed IID days, or automatic conditional complete-case interval is computed."]}
    (output / "completion.json").write_bytes(canonical(receipt))
    print(f"{len(checks)} artificial checks and {len(sealed)} sealed 124 withholding controls")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    run(parser.parse_args().output)
