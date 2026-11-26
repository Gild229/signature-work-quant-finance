"""Candidate endpoint calculations, independent of protocol or sample selection."""

import importlib.util
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import fmean


preflight_file = Path(__file__).with_name("16_validate_polymarket_pairing.py")
spec = importlib.util.spec_from_file_location("pairing_preflight", preflight_file)
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def paired_brier(ordered_keys, agent_rows, quant_rows, outcomes, *, ledger_id, missing_policy):
    """Evaluate an explicit, externally approved roster with labeled, paired forecasts.

    Missing-output policies are caller choices. The complete-case view is diagnostic
    and retains non-response counts. It does not impute a score for an absent reply.
    """
    if missing_policy not in {"require_complete", "complete_case_diagnostic"}:
        raise ValueError("Choose an explicit missing-output policy")
    keys = set(ordered_keys)
    if not keys or len(keys) != len(ordered_keys):
        raise ValueError("A unique, nonempty decision roster is required")
    agent_status, agent_method = preflight.validate_arm(agent_rows, keys, ledger_id, "agent", "probability", set())
    quant_status, quant_method = preflight.validate_arm(quant_rows, keys, ledger_id, "quant", "probability", set())
    if agent_method == quant_method:
        raise ValueError("The two methods declare the same identity")
    agent = {preflight.roster_key(row, "decision_time_utc"): row["probability"] for row in agent_rows}
    quant = {preflight.roster_key(row, "decision_time_utc"): row["probability"] for row in quant_rows}
    labels = {}
    for label in outcomes:
        if set(label) != {"event_group", "condition_id", "decision_time_utc", "settlement_yes"}:
            raise ValueError("Outcome rows must contain only the evaluation key and binary label")
        key = preflight.roster_key(label, "decision_time_utc")
        y = label["settlement_yes"]
        if key not in keys or key in labels or type(y) is not int or y not in (0, 1):
            raise ValueError(f"Duplicate, unknown or invalid outcome: {key}")
        labels[key] = y
    if labels.keys() != keys:
        raise ValueError("The outcome ledger must cover every roster key")

    by_event = defaultdict(list)
    event_roster = Counter()
    for key in ordered_keys:
        event_roster[key[0]] += 1
        if agent_status[key] != "valid" or quant_status[key] != "valid":
            continue
        y = labels[key]
        by_event[key[0]].append(((agent[key]-y)**2, (quant[key]-y)**2))
    matched = sum(map(len, by_event.values()))
    if missing_policy == "require_complete" and matched != len(keys):
        raise ValueError("This policy requires both methods to return a forecast for every decision")
    event_results = []
    differences = []
    for event, roster_size in sorted(event_roster.items()):
        pairs = by_event[event]
        agent_loss = fmean(a for a, _ in pairs) if pairs else None
        quant_loss = fmean(q for _, q in pairs) if pairs else None
        difference = quant_loss-agent_loss if pairs else None
        event_results.append({"event_group": event, "roster_size": roster_size, "matched_forecasts": len(pairs),
                              "agent_brier": agent_loss, "quant_brier": quant_loss, "quant_minus_agent": difference})
        if pairs:
            differences.append(difference)
    return {"endpoint_candidate": "binary_settlement_brier", "difference_sign": "positive_favours_agent",
            "formal_endpoint_selected_by_this_code": False, "missing_policy": missing_policy,
            "expected_decisions": len(keys), "matched_forecasts": matched, "eligible_events": len(event_roster),
            "events_with_paired_forecasts": len(differences),
            "equal_event_mean_difference": fmean(differences) if differences else None,
            "equal_contract_mean_difference": fmean(q-a for pairs in by_event.values() for a,q in pairs) if matched else None,
            "arm_status_counts": {"agent": Counter(agent_status.values()), "quant": Counter(quant_status.values())},
            "events": event_results}


def paired_event_net_equity(event_groups, agent, quant, *, execution_protocol_id):
    """Compare finished event account ledgers from one explicitly named execution protocol.

    This arithmetic does not simulate any fills. Each counterfactual event account
    starts from a common budget; the result is not a combined portfolio return.
    """
    groups = set(event_groups)
    if not groups or len(groups) != len(event_groups) or not execution_protocol_id:
        raise ValueError("Specify unique eligible events and a common execution protocol")
    roster = {}
    for name, ledger in (("agent", agent), ("quant", quant)):
        parsed = {}
        for row in ledger:
            if set(row) != {"event_group", "status", "execution_protocol_id", "starting_equity", "ending_equity_net"}:
                raise ValueError(f"{name}: unexpected fields in event equity ledger")
            key = row["event_group"]
            if key not in groups or key in parsed or row["execution_protocol_id"] != execution_protocol_id:
                raise ValueError(f"{name}: unknown event, duplicate key or protocol mismatch")
            first, last, status = row["starting_equity"], row["ending_equity_net"], row["status"]
            if type(first) not in (int, float) or not math.isfinite(first) or first <= 0:
                raise ValueError(f"{name}: invalid event account starting equity")
            if status in {"traded", "valid_flat"}:
                if type(last) not in (int, float) or not math.isfinite(last):
                    raise ValueError(f"{name}: undefined ending equity")
                if status == "valid_flat" and last != first:
                    raise ValueError(f"{name}: flat account is not a zero-change account")
            elif status not in {"failed", "abstained"} or last is not None:
                raise ValueError(f"{name}: undefined output reason or unexpected ending equity")
            parsed[key] = (first,last,status)
        if parsed.keys() != groups:
            raise ValueError(f"{name}: absent event account rows")
        roster[name] = parsed
    events = []
    for key in sorted(groups):
        a_first,a_last,a_status = roster["agent"][key]
        q_first,q_last,q_status = roster["quant"][key]
        if a_first != q_first:
            raise ValueError(f"Initial capital differs in event {key}")
        a_return = (a_last-a_first)/a_first if a_last is not None else None
        q_return = (q_last-q_first)/q_first if q_last is not None else None
        events.append({"event_group":key, "agent_status":a_status, "quant_status":q_status,
                       "agent_net_return":a_return, "quant_net_return":q_return,
                       "agent_minus_quant":a_return-q_return if a_return is not None and q_return is not None else None})
    diffs = [x["agent_minus_quant"] for x in events if x["agent_minus_quant"] is not None]
    return {"endpoint_candidate":"event_account_net_equity", "difference_sign":"positive_favours_agent",
            "formal_endpoint_selected_by_this_code":False, "expected_events":len(events),"matched_events":len(diffs),
            "paired_events_only_mean_difference":fmean(diffs) if diffs else None, "events":events,
            "execution_inputs_verified_by_this_code":False}
