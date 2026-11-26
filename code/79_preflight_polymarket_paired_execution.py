import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path


PROJECT = Path("/Users/lyc1z/Documents/ChatGPT/SW")
ROOT = PROJECT / "evidence/restart_20261009"
PACKET = ROOT / "polymarket_nov24_shared_input_20261126"
OUTPUT = ROOT / "polymarket_nov24_paired_execution_preflight_20261126"
POLICY = PROJECT / "configs/polymarket_net_return_execution_candidate_v0_1.json"
SIDES = ("yes", "no")
ARMS = ("agent", "kalman")
DAY = "2026-11-24"


def hash_bytes(payload):
    return sha256(payload).hexdigest()


def tracked_json(path, bindings):
    payload = path.read_bytes()
    bindings[str(path)] = hash_bytes(payload)
    return json.loads(payload)


def verified_output(folder, name, bindings):
    receipt = tracked_json(folder / "completion.json", bindings)
    path = folder / name
    data = tracked_json(path, bindings)
    if receipt["files_sha256"][name] != bindings[str(path)]:
        raise ValueError(f"Retained artifact disagrees with its completion receipt: {path}")
    return receipt, data


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("Require explicit UTC evidence clocks")
    return stamp.astimezone(UTC)


def unique_by(rows, field):
    table = {row[field]: row for row in rows}
    if len(table) != len(rows):
        raise ValueError(f"Repeated value in {field}")
    return table


def bind_market_inputs(packet, coverage, exact_roster):
    expected = unique_by(exact_roster["contracts"], "condition_id")
    included = unique_by(packet["conditions"], "condition_id")
    by_condition = unique_by(coverage, "condition_id")
    if (not expected or included.keys() != expected.keys() or by_condition.keys() != expected.keys()
            or packet["event_group"] != exact_roster["event_slug"]):
        raise ValueError("Expected the exact audited event and every condition in both inputs")
    for condition, row in included.items():
        reference = expected[condition]
        if any(row[key] != reference[key] for key in ("strike_usdt", "yes_asset_id", "no_asset_id")):
            raise ValueError("Packet condition does not preserve authenticated strike or tokens")
    cutoff, start = utc(packet["decision_time_utc"]), utc(packet["start_inclusive_utc"])
    if cutoff != utc(exact_roster["diagnostic_cutoff_utc"]) or not start < cutoff:
        raise ValueError("Packet and roster must share an increasing information clock")
    counts = Counter()
    for row in packet["observations"]:
        condition = row["condition_id"]
        side = row["token_side"]
        venue, receipt = utc(row["venue_at_utc"]), utc(row["received_at_utc"])
        if (condition not in included or side not in SIDES
                or row["asset_id"] != included[condition][f"{side}_asset_id"]
                or not start <= venue <= receipt < cutoff):
            raise ValueError("An observation is outside the shared condition/token or input time boundary")
        counts[condition] += 1
    if any(row["eligible_rows"] != counts[c] or not row["hour_coverage_complete"] for c, row in by_condition.items()):
        raise ValueError("Packet observations disagree with the exact condition coverage")
    return by_condition


def execution_rows(packet, coverage, book_status, fee_sample):
    if book_status["capture_continuity_verified"]:
        raise ValueError("An updated arrival-state receipt requires a review of this development preflight")
    output = []
    for condition in packet["conditions"]:
        condition_id = condition["condition_id"]
        observed = coverage[condition_id]
        if any(side not in SIDES for side in observed["post_cutoff_valid_book_messages_by_token"]):
            raise ValueError("Reported snapshot coverage contains an unknown outcome token")
        tokens = {}
        for side in SIDES:
            depth_count = observed["post_cutoff_valid_book_messages_by_token"].get(side, 0)
            if not isinstance(depth_count, int) or depth_count < 0:
                raise ValueError("Invalid observed snapshot count")
            sample = fee_sample.get((condition_id, condition[f"{side}_asset_id"]), 0)
            tokens[side] = {
                "asset_id": condition[f"{side}_asset_id"],
                "valid_direct_book_observations_after_cutoff": depth_count,
                "observed_taker_fee_transfer_examples": sample,
                "arrival_book_verified": False,
                "historical_fee_schedule_verified": False,
            }
        reasons = ["shared_output_ready_and_order_arrival_not_specified", "dated_fee_schedule_not_verified",
                   "sizing_price_limits_and_exit_not_reviewed", "settlement_source_timing_not_verified"]
        if not observed["eligible_rows"]:
            reasons.append("no_observed_precutoff_trade_messages")
        if all(value["valid_direct_book_observations_after_cutoff"] for value in tokens.values()):
            reasons.append("recorded_books_without_proven_arrival_state")
        else:
            reasons.append("missing_observed_direct_book_for_one_or_both_tokens")
        output.append({
            "condition_id": condition_id, "strike_usdt": condition["strike_usdt"],
            "precutoff_trade_messages": observed["eligible_rows"],
            "same_receive_ms_book_pairs": observed["same_receive_ms_with_both_tokens"],
            "tokens": tokens, "execution_admitted": False, "shared_blockers": reasons,
            "arms": {arm: {"state": "execution_unavailable", "order_intent": None,
                           "fills": None, "net_return_after_costs": None} for arm in ARMS},
        })
    return output


def observed_fee_examples(rows, roster):
    tokens = {(row["condition_id"], row[f"{side}_asset_id"]) for row in roster["contracts"] for side in SIDES}
    evidence = Counter()
    verified_ids = set()
    for row in rows:
        if row["event_date_et"] != DAY or not row["fee_charged_and_collateral_transfers_verified"]:
            continue
        key = row["condition_id"], row["asset_id"]
        if key not in tokens or row["transaction_hash"] in verified_ids:
            raise ValueError("Fee example is duplicated or does not bind to the audited condition and token")
        evidence[key] += 1
        verified_ids.add(row["transaction_hash"])
    return evidence


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    if not parser.parse_args().run:
        return
    bindings = {}
    packet_receipt, packet = verified_output(PACKET, "common_market_input.json", bindings)
    coverage_receipt, coverage = verified_output(ROOT / "polymarket_nov24_joint_input_book_coverage_20261126",
                                                  "condition_input_and_book_coverage.json", bindings)
    fee_receipt, fees = verified_output(ROOT / "polymarket_post_fee_taker_sample_20261126",
                                          "observed_taker_fees.json", bindings)
    roster_receipt, events = verified_output(ROOT / "polymarket_post_fee_threshold_identity_20261126",
                                               "event_rosters.json", bindings)
    event, = (row for row in events if row["event_date_et"] == DAY)
    book_status = tracked_json(ROOT / "polymarket_nov24_book_trade_interval_20261126/completion.json", bindings)
    policy = tracked_json(POLICY, bindings)
    packet_hash = bindings[str(PACKET / "common_market_input.json")]
    if (packet_receipt["packet_sha256"] != packet_hash or coverage_receipt["status"] != "completed"
            or packet["event_date_et"] != DAY or policy["formal_protocol_frozen"]
            or policy["primary_endpoint_direction"] != "net_strategy_return_after_costs"
            or roster_receipt["historical_taking_fee_verified"] or event["noon_binance_candle_key_verified"]
            or fee_receipt["full_market_tariff_authenticated"] or roster_receipt["formal_evaluation_cohort_selected"]):
        raise ValueError("Expected the bound development packet and unfinished execution protocol")
    coverage_by_condition = bind_market_inputs(packet, coverage, event)
    records = execution_rows(packet, coverage_by_condition, book_status, observed_fee_examples(fees, event))
    clock_and_input = {"event_group": packet["event_group"], "cutoff_utc": packet["decision_time_utc"],
                       "input_file": str(PACKET / "common_market_input.json"), "input_sha256": packet_hash,
                       "conditions": [row["condition_id"] for row in records],
                       "output_ready_utc": None, "order_arrival_utc": None}
    bundle = {"schema_version": "polymarket_paired_execution_development_preflight_v1",
              "event_date_et": DAY, "common_input": clock_and_input, "conditions": records,
              "arm_statuses": {arm: "model_not_invoked" for arm in ARMS}}
    OUTPUT.mkdir()
    output = OUTPUT / "paired_execution_admission.json"
    output.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n")
    report = {"status": "preflight_completed_with_execution_unavailable", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "event_date_et": DAY, "shared_market_input_sha256": packet_hash, "conditions_retained": len(records),
              "shared_observations": len(packet["observations"]), "conditions_admitted": 0,
              "simulated_orders": 0, "strategy_returns_calculated": False, "forecasts_generated": False,
              "settlement_outcomes_read": False, "formal_test_selected": False,
              "input_files_sha256": bindings, "files_sha256": {output.name: hash_bytes(output.read_bytes())},
              "runner_sha256": hash_bytes(Path(__file__).read_bytes())}
    (OUTPUT / "completion.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
