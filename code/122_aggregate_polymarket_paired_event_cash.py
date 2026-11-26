import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
CASH_REHEARSAL = ROOT / "polymarket_paired_cash_ledger_rehearsal_20261126"
CASH_RUNNER = HERE / "113_rehearse_polymarket_paired_cash_ledger.py"
OUTPUT = ROOT / "polymarket_paired_event_cash_aggregation_20261126"
ARMS = ("agent", "kalman")
EVENT_EQUAL = "event_equal_mean_net_return_difference"
NONOVERLAP_CASH = "nonoverlapping_independent_accounts_sum_net_cash"
ESTIMANDS = (EVENT_EQUAL, NONOVERLAP_CASH)
COMPLETE = {"traded", "intentional_flat", "valid_zero_fill"}
UNAVAILABLE = {"unavailable_common_book", "incomplete_action", "awaiting_settlement_or_cash_credit", "failed",
               "abstained", "not_run", "timed_out", "late_output", "unavailable"}
CASH_FIELDS = ("principal_pusd_atoms", "fee_pusd_atoms", "conversion_credit_pusd_atoms")
ROW_FIELDS = {"event_group", "execution_protocol_id", "status", "initial_pusd_atoms", "ending_pusd_atoms", *CASH_FIELDS}
HASH = re.compile(r"[0-9a-f]{64}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def identifier(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def unsigned(value):
    return type(value) is int and value >= 0


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False) + "\n").encode()


def fraction_record(value):
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def check_utc(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() == timedelta(0), "Account funding windows need explicit UTC offsets")
    return stamp.astimezone(UTC)


def exact_arm_rows(rows, groups, protocol):
    indexed = {}
    require(isinstance(rows, list), "Each arm must supply an explicit row list")
    for row in rows:
        require(isinstance(row, dict) and row.keys() == ROW_FIELDS, "Unexpected fields in event cash row")
        group, status, initial, end = (row[key] for key in ("event_group", "status", "initial_pusd_atoms", "ending_pusd_atoms"))
        require(group in groups and group not in indexed and row["execution_protocol_id"] == protocol,
                "Missing, repeated or mismatched event/account protocol")
        require(unsigned(initial) and initial > 0 and status in COMPLETE | UNAVAILABLE,
                "Invalid pUSD starting capital or account status")
        amounts = tuple(row[key] for key in CASH_FIELDS)
        if status in COMPLETE:
            require(unsigned(end) and all(unsigned(value) for value in amounts),
                    "Completed cash account must retain exact nonnegative pUSD atom totals")
            principal, fees, credits = amounts
            require(principal + fees <= initial and end == initial - principal - fees + credits,
                    "Ending equity does not reconcile to the pUSD debits and credited cash")
            require((principal > 0) if status == "traded" else (principal == fees == credits == 0),
                    "A flat or zero-fill account cannot carry a debit or credit, and recognized trades need principal")
        else:
            require(end is None and (all(value is None for value in amounts) or all(unsigned(value) for value in amounts)),
                    "Unavailable accounts cannot report ending equity or ambiguous cash components")
            if amounts[0] is not None:
                require(amounts[0] + amounts[1] <= initial, "Pending account entry debits exceed the available cash")
        indexed[group] = row
    require(indexed.keys() == groups, "Every declared event must have an explicit account row in each arm")
    return indexed


def validate_funding_plan(plan, declared_events, records, protocol):
    fields = {"schema", "execution_protocol_id", "funding_interpretation", "event_allocations"}
    require(isinstance(plan, dict) and plan.keys() == fields and plan["schema"] == "paired_independent_funding_attestation_v1"
            and plan["execution_protocol_id"] == protocol
            and plan["funding_interpretation"] == "separate_cash_allocations_not_a_shared_portfolio",
            "A separate, explicitly documented funding plan is required for cash summation")
    expected = {"event_group", "account_open_at_utc", "account_close_exclusive_utc", "evidence_sha256", "arm_allocations"}
    entries, identities, bounds = set(), set(), []
    for row in plan["event_allocations"]:
        require(row.keys() == expected and row["event_group"] in declared_events and row["event_group"] not in entries
                and isinstance(row["evidence_sha256"], str) and HASH.fullmatch(row["evidence_sha256"]),
                "Invalid or duplicate event funding attestation")
        group = row["event_group"]
        require(set(row["arm_allocations"]) == set(ARMS), "Funding plan must name each arm's independent allocation")
        for arm in ARMS:
            grant = row["arm_allocations"][arm]
            require(grant.keys() == {"funding_allocation_id", "initial_pusd_atoms"}
                    and identifier(grant["funding_allocation_id"]) and grant["funding_allocation_id"] not in identities
                    and unsigned(grant["initial_pusd_atoms"]) and grant["initial_pusd_atoms"] == records[arm][group]["initial_pusd_atoms"],
                    "Funding allocation is missing, repeated, or does not match the verified starting cash")
            identities.add(grant["funding_allocation_id"])
        start, stop = (check_utc(row[key]) for key in ("account_open_at_utc", "account_close_exclusive_utc"))
        require(start < stop, "Account funding window must be nonempty")
        bounds.append((start, stop))
        entries.add(group)
    ordered = sorted(bounds)
    require(entries == declared_events and all(previous[1] <= following[0] for previous, following in zip(ordered, ordered[1:])),
            "The funding plan is incomplete or contains overlapping cash-use windows")
    return {"validated_structure": True, "event_allocations": len(entries), "distinct_arm_funding_allocations": len(identities),
            "document_sha256": digest(canonical(plan)), "external_independent_funding_authentication_performed": False}


def summarize_cash(event_groups, arms, *, execution_protocol_id, estimand=None, funding_plan=None):
    require(isinstance(event_groups, (list, tuple)) and event_groups and all(identifier(value) for value in event_groups)
            and len(set(event_groups)) == len(event_groups) and identifier(execution_protocol_id),
            "Explicit unique event groups and a common protocol identifier are required")
    require(isinstance(arms, dict) and arms.keys() == set(ARMS), "Exactly the two paired arms are required")
    require(estimand is None or estimand in ESTIMANDS, "Specify a supported estimand explicitly")
    require(funding_plan is None or estimand == NONOVERLAP_CASH, "A funding plan is only interpreted for the cash estimand")
    declared = set(event_groups)
    records = {arm: exact_arm_rows(arms[arm], declared, execution_protocol_id) for arm in ARMS}
    funding = (validate_funding_plan(funding_plan, declared, records, execution_protocol_id)
               if estimand == NONOVERLAP_CASH else None)
    events, exact_differences = [], []
    for group in event_groups:
        a, k = (records[arm][group] for arm in ARMS)
        capital = a["initial_pusd_atoms"]
        require(k["initial_pusd_atoms"] == capital, "Paired arms have different starting pUSD capital")
        arm_details = {}
        for arm, account in zip(ARMS, (a, k), strict=True):
            end = account["ending_pusd_atoms"]
            net = end - capital if end is not None else None
            arm_details[arm] = {"status": account["status"], "ending_pusd_atoms": end, "net_cash_change_pusd_atoms": net,
                                **{key: account[key] for key in CASH_FIELDS},
                                "net_return": None if net is None else fraction_record(Fraction(net, capital))}
        a_net, k_net = (arm_details[arm]["net_cash_change_pusd_atoms"] for arm in ARMS)
        cash_difference = None if a_net is None or k_net is None else a_net - k_net
        ratio = None if cash_difference is None else Fraction(cash_difference, capital)
        if ratio is not None:
            exact_differences.append(ratio)
        events.append({"event_group": group, "common_starting_pusd_atoms_per_arm": capital, "arms": arm_details,
                       "paired_net_cash_difference_pusd_atoms": cash_difference,
                       "paired_net_return_difference": None if ratio is None else fraction_record(ratio)})
    missing = [row["event_group"] for row in events if row["paired_net_return_difference"] is None]
    status, aggregate = "descriptive_only_no_estimand_supplied", None
    if estimand is not None:
        status = "cohort_aggregate_unavailable" if missing else "all_declared_events_reconciled"
        if not missing and estimand == EVENT_EQUAL:
            aggregate = {"event_equal_mean_agent_minus_kalman": fraction_record(
                sum(exact_differences, Fraction(0)) / len(events)
            )}
        elif not missing and estimand == NONOVERLAP_CASH:
            totals = {arm: sum(event["arms"][arm]["net_cash_change_pusd_atoms"] for event in events) for arm in ARMS}
            aggregate = {"sum_net_cash_change_pusd_atoms_by_arm": totals,
                         "agent_minus_kalman_net_cash_pusd_atoms": totals["agent"] - totals["kalman"]}
    return {"status": status, "requested_estimand": estimand, "aggregate": aggregate, "execution_protocol_id": execution_protocol_id,
            "expected_events": len(events), "reconciled_paired_events": len(exact_differences), "unavailable_paired_events": len(missing),
            "unavailable_event_groups": missing, "retained_events": events, "funding_attestation_check": funding,
            "arm_status_counts": {arm: dict(Counter(row["arms"][arm]["status"] for row in events)) for arm in ARMS},
            "difference_sign": "agent_minus_kalman", "currency": "pUSD", "currency_base_unit_decimals": 6,
            "formal_primary_estimand_selected": False, "shared_capital_portfolio_return": None}


def adapt_113_account(group, arm, account, protocol):
    require(arm in ARMS, "Unexpected synthetic 113 account arm")
    status = account["status"]
    executions = account.get("executions")
    if status == "valid_flat":
        actions = account["actions"].values()
        status = "intentional_flat" if all(action["status"] == "intentional_flat" for action in actions) else "valid_zero_fill"
        require(executions is not None and not any(row["filled_atoms"] for row in executions.values()),
                "A synthetic flat account unexpectedly retained real fill atoms")
    if executions is None:
        principal = fee = credits = None
    else:
        principal, fee = (sum(row[key] for row in executions.values()) for key in ("pUSD_principal_atoms", "pUSD_fee_atoms"))
        credits = account["pUSD_conversion_credits_atoms"]
        require(account["pUSD_after_entries_atoms"] == account["pUSD_starting_atoms"] - principal - fee,
                "113 entry snapshot does not reconcile to principal and fee atoms")
    return {"event_group": group, "execution_protocol_id": protocol, "status": status,
            "initial_pusd_atoms": account["pUSD_starting_atoms"], "ending_pusd_atoms": account["ending_pUSD_equity_atoms"],
            "principal_pusd_atoms": principal, "fee_pusd_atoms": fee, "conversion_credit_pusd_atoms": credits}


def audit_113(bindings):
    receipt_path = CASH_REHEARSAL / "completion.json"
    detail_path = CASH_REHEARSAL / "artificial_paired_cash_ledger.json"
    head, raw, code = (path.read_bytes() for path in (receipt_path, detail_path, CASH_RUNNER))
    receipt, fixture = json.loads(head), json.loads(raw)
    require(receipt["files_sha256"][detail_path.name] == digest(raw) and receipt["runner_sha256"] == digest(code)
            and receipt["actual_market_fills_simulated"] == receipt["actual_payout_vectors_read"] == 0
            and fixture["artificial_market"] and fixture["fee_convention_is_fixture_only"],
            "The exact retained artificial 113 ledger or its source code changed")
    bindings.update({str(path): digest(body) for path, body in ((receipt_path, head), (detail_path, raw), (CASH_RUNNER, code))})
    group, protocol = "synthetic-113-single-event", "artificial-113-cash-only"
    converted = {}
    for scenario in ("matched_account_examples", "late_credit_example", "flat_versus_traded_example"):
        pair = fixture[scenario]
        require(pair["accounts"].keys() == set(ARMS), "113 fixture is missing an account arm")
        arms = {arm: [adapt_113_account(group, arm, pair["accounts"][arm], protocol)] for arm in ARMS}
        described = summarize_cash([group], arms, execution_protocol_id=protocol)
        explicit = summarize_cash([group], arms, execution_protocol_id=protocol, estimand=EVENT_EQUAL)
        require(described["retained_events"][0]["paired_net_return_difference"] == pair["agent_minus_kalman_exact_net_return"],
                "Exact event difference does not match the sealed 113 ledger")
        converted[scenario] = {"descriptive": described, "independent_single_event_fixture_estimate": explicit}
    return converted


def sample_account(group, initial, net, *, status="traded"):
    principal = 0 if status != "traded" else 10
    credits = None if net is None else principal + net
    return {"event_group": group, "execution_protocol_id": "artificial-check-v1", "status": status,
            "initial_pusd_atoms": initial, "ending_pusd_atoms": None if net is None else initial + net,
            "principal_pusd_atoms": None if net is None else principal, "fee_pusd_atoms": None if net is None else 0,
            "conversion_credit_pusd_atoms": credits}


def fixtures():
    groups = ["A", "B"]
    arms = {"agent": [sample_account("A", 100, 10), sample_account("B", 200, 60)],
            "kalman": [sample_account("A", 100, 0, status="intentional_flat"), sample_account("B", 200, 0, status="valid_zero_fill")]}
    protocol = "artificial-check-v1"
    allocations = [{"event_group": group, "account_open_at_utc": f"2000-01-0{index}T00:00:00+00:00",
                    "account_close_exclusive_utc": f"2000-01-0{index+1}T00:00:00+00:00", "evidence_sha256": "a" * 64,
                    "arm_allocations": {arm: {"funding_allocation_id": f"fixture-{group}-{arm}", "initial_pusd_atoms": capital}
                                        for arm in ARMS}}
                   for index, (group, capital) in enumerate(zip(groups, (100, 200), strict=True), start=1)]
    funding = {"schema": "paired_independent_funding_attestation_v1", "execution_protocol_id": protocol,
               "funding_interpretation": "separate_cash_allocations_not_a_shared_portfolio", "event_allocations": allocations}
    analyze = lambda source=arms, **settings: summarize_cash(groups, source, execution_protocol_id=protocol, **settings)
    no_aggregate = analyze()
    equal = analyze(estimand=EVENT_EQUAL)
    cash = analyze(estimand=NONOVERLAP_CASH, funding_plan=funding)
    missing = {**arms, "agent": [arms["agent"][0], sample_account("B", 200, None, status="awaiting_settlement_or_cash_credit")]}
    unavailable = analyze(source=missing, estimand=EVENT_EQUAL)
    source_flat = {"status": "valid_flat", "pUSD_starting_atoms": 100, "ending_pUSD_equity_atoms": 100,
                   "pUSD_after_entries_atoms": 100, "pUSD_conversion_credits_atoms": 0, "executions": {},
                   "actions": {"A": {"status": "intentional_flat"}}}
    source_zero = {**source_flat, "executions": {"A": {"filled_atoms": 0, "pUSD_principal_atoms": 0, "pUSD_fee_atoms": 0}},
                   "actions": {"A": {"status": "buy_intent"}}}
    checks = {"default_without_estimand_is_descriptive": no_aggregate["aggregate"] is None,
              "event_equal_mean_uses_exact_ratios_at_different_per_event_capital": equal["aggregate"] == {
                  "event_equal_mean_agent_minus_kalman": {"numerator": "1", "denominator": "5"}},
              "nonoverlapping_funded_cash_sum_remains_atoms_not_portfolio_return": cash["aggregate"][
                  "agent_minus_kalman_net_cash_pusd_atoms"] == 70 and cash["shared_capital_portfolio_return"] is None,
              "unknown_leg_keeps_entire_cohort_aggregate_null": unavailable["aggregate"] is None
              and unavailable["unavailable_event_groups"] == ["B"] and unavailable["reconciled_paired_events"] == 1,
              "explicit_intentional_flat_and_valid_zero_fill_are_distinct": no_aggregate["arm_status_counts"]["kalman"] == {
                  "intentional_flat": 1, "valid_zero_fill": 1},
              "synthetic_113_adapter_preserves_intentional_flat_versus_valid_zero_fill":
                  adapt_113_account("A", "agent", source_flat, protocol)["status"] == "intentional_flat"
                  and adapt_113_account("A", "agent", source_zero, protocol)["status"] == "valid_zero_fill"}
    mutators = {
        "missing_arm_rejected": lambda: analyze(source={"agent": arms["agent"]}),
        "absent_event_rejected": lambda: analyze(source={**arms, "agent": arms["agent"][:1]}),
        "duplicate_event_rejected": lambda: analyze(source={**arms, "agent": [arms["agent"][0]] * 2}),
        "unequal_capital_rejected": lambda: analyze(source={**arms, "agent": [*arms["agent"][:1], sample_account("B", 201, 20)]}),
        "wrong_protocol_rejected": lambda: analyze(source={**arms, "agent": [
            {**arms["agent"][0], "execution_protocol_id": "other"}, arms["agent"][1]]}),
        "wrong_cash_reconciliation_rejected": lambda: analyze(source={**arms, "agent": [
            {**arms["agent"][0], "ending_pusd_atoms": 111}, arms["agent"][1]]}),
        "unavailable_pseudo_zero_rejected": lambda: analyze(source={**arms, "agent": [
            arms["agent"][0], {**missing["agent"][1], "ending_pusd_atoms": 200}]}),
        "missing_funding_attestation_rejected": lambda: analyze(estimand=NONOVERLAP_CASH),
        "overlapping_funding_intervals_rejected": lambda: analyze(estimand=NONOVERLAP_CASH, funding_plan={
            **funding, "event_allocations": [{**allocations[0], "account_close_exclusive_utc": "2000-01-02T00:00:01+00:00"}, allocations[1]]}),
        "reused_funding_allocation_rejected": lambda: analyze(estimand=NONOVERLAP_CASH, funding_plan={
            **funding, "event_allocations": [allocations[0], {**allocations[1], "arm_allocations": {
                **allocations[1]["arm_allocations"], "agent": {"funding_allocation_id": "fixture-A-agent", "initial_pusd_atoms": 200}}}]}),
    }
    for name, operation in mutators.items():
        try:
            operation()
        except ValueError:
            checks[name] = True
        else:
            checks[name] = False
    require(all(checks.values()), f"Artificial aggregation control failed: {[name for name, ok in checks.items() if not ok]}")
    return checks


def export(output, source_path, estimand):
    require(not output.exists(), f"Refusing to overwrite {output}")
    bindings = {}
    checks = fixtures()
    examples = audit_113(bindings)
    provided = None
    if source_path is not None:
        body = source_path.read_bytes()
        payload = json.loads(body)
        fields = {"data_class", "event_groups", "execution_protocol_id", "arms"}
        require(payload.keys() in (fields, fields | {"funding_plan"}) and payload["data_class"] == "artificial",
                "This CLI accepts only an explicit artificial event-ledger fixture")
        bindings[str(source_path.resolve())] = digest(body)
        provided = summarize_cash(payload["event_groups"], payload["arms"], execution_protocol_id=payload["execution_protocol_id"],
                                  estimand=estimand, funding_plan=payload.get("funding_plan"))
    else:
        require(estimand is None, "Supply a separate artificial ledger fixture to exercise a CLI estimand")
    output.mkdir(parents=True, exist_ok=False)
    files = {"artificial_113_cash_adapter_checks.json": canonical(examples), "artificial_aggregation_checks.json": canonical(checks)}
    if provided is not None:
        files["caller_artificial_cash_summary.json"] = canonical(provided)
    for name, body in files.items():
        (output / name).write_bytes(body)
    report = {"state": "exact_paired_cash_aggregation_verified_on_artificial_examples",
              "recorded_at_utc": datetime.now(UTC).isoformat(), "artificial_examples_only": True,
              "historical_caller_provided_ledger_read": False, "provided_artificial_ledger_read": provided is not None,
              "synthetic_113_scenarios_checked_separately": len(examples), "artificial_aggregation_checks_passed": sum(checks.values()),
              "formal_primary_estimand_selected": False, "actual_models_run": 0, "actual_orders": 0,
              "actual_settlement_outcomes_read": False, "actual_market_returns_computed": False, "network_requests": 0,
              "runner_sha256": digest(Path(__file__).read_bytes()), "source_files_sha256": bindings,
              "files_sha256": {name: digest(body) for name, body in files.items()},
              "limitations": ["The three 113 scenarios are variants of one artificial event and are never combined as independent observations.",
                              "Unknown or unavailable arm equity leaves the full specified aggregate unavailable. All event rows are retained.",
                              "The cash-sum calculation verifies separate allocation identifiers and non-overlapping UTC windows from the caller's attestation. It does not authenticate real funding or represent a shared capital portfolio.",
                              "No historical strategy ledger, result or method was selected or evaluated."]}
    (output / "completion.json").write_bytes(canonical(report))
    print(f"{len(examples)} sealed 113 fixture scenarios and {len(checks)} artificial aggregation checks verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--estimand", choices=ESTIMANDS)
    args = parser.parse_args()
    export(args.output, args.input, args.estimand)
