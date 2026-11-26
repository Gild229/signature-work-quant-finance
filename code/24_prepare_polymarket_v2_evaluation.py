"""Build V2 prediction inputs and validate the separate V2 development label join."""

import argparse
import json
import math
import runpy
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path


pairing = runpy.run_path(str(Path(__file__).with_name("16_validate_polymarket_pairing.py")))
utc_time = pairing["utc_time"]
roster_key = pairing["roster_key"]
V2_AMOUNTS = (
    "event_price_reported_notional_weighted", "total_reported_notional", "signed_reported_notional",
)
V2_OBSERVATION_FIELDS = {"event_group", "condition_id", "onchain_second", "trade_count", *V2_AMOUNTS}
V2_SCHEMA = "polymarket_v2_reported_notional_v1"
LABEL_FIELDS = {
    "event_date_et", "event_group", "condition_id", "strike_usdt", "binance_close_usdt",
    "binance_recomputed_yes", "gamma_settled_yes",
}


def digest(payload):
    return sha256(payload).hexdigest()


def canonical_json(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def read_rows(payload):
    return [json.loads(line) for line in payload.splitlines()]


def read_bound(directory, name):
    receipt = (directory / "completion.json").read_bytes()
    payload = (directory / name).read_bytes()
    payload_hash = digest(payload)
    metadata = json.loads(receipt)
    if metadata["files_sha256"][name] != payload_hash:
        raise ValueError(f"Source file differs from its receipt: {directory / name}")
    return payload, metadata, payload_hash


def write_json(path, body):
    with path.open("x", encoding="utf-8") as file:
        json.dump(body, file, indent=2, allow_nan=False)
        file.write("\n")


def build_prediction_inputs(contracts, observations, inventory):
    """Only accept prediction-side fields and preserve the complete roster."""
    metadata = {}
    for event in inventory:
        for contract in event["contracts"]:
            condition = contract["condition_id"]
            if condition in metadata:
                raise ValueError(f"Duplicate condition in listing metadata: {condition}")
            metadata[condition] = (event, contract)

    by_condition = {}
    event_cutoffs = {}
    for row in contracts:
        if set(row) != pairing["ROSTER_FIELDS"]:
            raise ValueError("Unexpected fields in prediction roster")
        key = roster_key(row, "cutoff_utc")
        group, condition, cutoff_string = key
        if condition in by_condition or condition not in metadata:
            raise ValueError(f"Missing or duplicate condition: {condition}")
        event, market = metadata[condition]
        start = utc_time(row["window_start_utc"])
        cutoff = utc_time(cutoff_string)
        reference = utc_time(event["expected_reference_open_utc"])
        listing = utc_time(market["listing_metadata_utc"])
        strike = Decimal(market["strike_usdt"])
        if not (group == event["event_slug"] and event["metadata_ready"]
                and utc_time(event["candidate_window_start_utc"]) == start
                and utc_time(event["candidate_cutoff_utc"]) == cutoff
                and start < cutoff < reference and listing < cutoff
                and strike.is_finite() and strike > 0):
            raise ValueError(f"Inconsistent contract metadata or timestamps: {condition}")
        if event_cutoffs.setdefault(group, cutoff) != cutoff:
            raise ValueError(f"Event group's decision times differ: {group}")
        if (type(row["occupied_seconds"]) is not int or type(row["valid_fills"]) is not int
                or not 0 <= row["occupied_seconds"] <= row["valid_fills"]):
            raise ValueError(f"Invalid activity counts: {condition}")
        by_condition[condition] = {
            "event_group": group, "condition_id": condition, "decision_time_utc": cutoff_string,
            "event_date_et": event["event_date_et"], "window_start_utc": start.isoformat(),
            "listing_metadata_utc": listing.isoformat(), "reference_candle_open_utc": reference.isoformat(),
            "strike_usdt": str(strike), "occupied_seconds": row["occupied_seconds"],
            "valid_fills": row["valid_fills"],
        }
    if not by_condition or by_condition.keys() != metadata.keys():
        raise ValueError("Roster is empty or omits registered conditions")
    if len(set(event_cutoffs.values())) != len(event_cutoffs):
        raise ValueError("Two events share the candidate cutoff")

    history = defaultdict(dict)
    for row in observations:
        if set(row) != V2_OBSERVATION_FIELDS:
            raise ValueError("Unexpected V2 observation fields")
        condition, second = row["condition_id"], row["onchain_second"]
        decision = by_condition.get(condition)
        if decision is None or row["event_group"] != decision["event_group"] or type(second) is not int:
            raise ValueError("Unknown event/condition pair or invalid observation timestamp")
        if not (utc_time(decision["window_start_utc"]).timestamp() <= second
                < utc_time(decision["decision_time_utc"]).timestamp()):
            raise ValueError(f"Observation outside the pre-cutoff window: {condition}")
        price, total, signed = (row[key] for key in V2_AMOUNTS)
        if (type(row["trade_count"]) is not int or row["trade_count"] <= 0
                or not all(type(x) in (int, float) and math.isfinite(x) for x in (price, total, signed))
                or not (0 <= price <= 1 and total > 0 and abs(signed) <= total + 1e-9)):
            raise ValueError(f"Invalid observation values: {condition}")
        if second in history[condition]:
            raise ValueError(f"Repeated contract second: {condition}")
        history[condition][second] = row

    for condition, decision in by_condition.items():
        series = history[condition]
        if (len(series) != decision["occupied_seconds"]
                or sum(row["trade_count"] for row in series.values()) != decision["valid_fills"]):
            raise ValueError(f"Pre-cutoff observations differ from roster totals: {condition}")
        last = max(series, default=None)
        decision["latest_trade_onchain_second"] = last
        decision["latest_trade_age_seconds_at_cutoff"] = (
            int(utc_time(decision["decision_time_utc"]).timestamp()) - last if last is not None else None
        )
    ordered = sorted(by_condition.values(), key=lambda row: (row["decision_time_utc"], row["condition_id"]))
    return ordered


def prepare(panel, inventory, output):
    """Run prediction-side preparation without accepting any evaluator path."""
    contract_bytes, panel_receipt, contract_hash = read_bound(panel, "contracts.jsonl")
    obs_bytes, _, obs_hash = read_bound(panel, "observations.jsonl")
    inventory_bytes, inventory_receipt, inventory_hash = read_bound(inventory, "v2-resolved/event_inventory.jsonl")
    dates = panel_receipt["predeclared_dates_et"]
    events = [row for row in read_rows(inventory_bytes) if row["event_date_et"] in dates]
    if [row["event_date_et"] for row in events] != dates or len(set(dates)) != len(dates):
        raise ValueError("Development metadata dates differ from the approved panel")
    roster = build_prediction_inputs(read_rows(contract_bytes), read_rows(obs_bytes), events)
    counts = {
        "decisions": len(roster), "event_groups": len({r["event_group"] for r in roster}),
        "contracts_with_observations": sum(r["occupied_seconds"] > 0 for r in roster),
        "observation_rows": sum(r["occupied_seconds"] for r in roster),
        "valid_fills": sum(r["valid_fills"] for r in roster),
    }
    fields = {"decisions": "contracts", "event_groups": "event_groups",
              "contracts_with_observations": "contracts_with_trades",
              "observation_rows": "contract_second_rows", "valid_fills": "valid_fills"}
    reported = panel_receipt["observed"]
    if any(counts[key] != reported[field] for key, field in fields.items()):
        raise ValueError("Reconciled counts disagree with the development panel receipt")
    roster_bytes = b"".join(canonical_json(row) + b"\n" for row in roster)
    archive = inventory_receipt["observed"]["v2"]
    binding = {
        "schema": V2_SCHEMA, "role": "development prediction-side input only",
        "dataset": archive["archive_dataset"], "archive_revision": archive["archive_revision"],
        "source_hashes": {"contracts.jsonl": contract_hash, "observations.jsonl": obs_hash,
                          "v2-resolved/event_inventory.jsonl": inventory_hash},
        "decision_roster_sha256": digest(roster_bytes), "counts": counts,
        "timestamp_basis": "historical chain and archived listing metadata; actual receipt unverified",
        "evaluator_data_read": False, "primary_endpoint": None, "formal_protocol_frozen": False,
    }
    ledger_id = digest(canonical_json(binding))
    output.mkdir(parents=True, exist_ok=False)
    (output / "decision_roster.jsonl").write_bytes(roster_bytes)
    write_json(output / "prediction_input_binding.json", {"ledger_id": ledger_id, "binding": binding})


def validate_fixture_arms(decisions, agent_rows, quant_rows, ledger_id, kind, actions=()):
    """Guard artificial, exact-cutoff fixture issuance and derive its full denominator."""
    if kind not in {"probability", "action"} or (kind == "action" and not actions):
        raise ValueError("Declare the artificial output type and any action vocabulary")
    keys = [roster_key(row, "decision_time_utc") for row in decisions]
    if not keys or len(set(keys)) != len(keys):
        raise ValueError("Fixture decision roster is empty or duplicated")
    methods = []
    for arm, rows in (("agent", agent_rows), ("quant", quant_rows)):
        for row in rows:
            if utc_time(row["issued_at_utc"]) != utc_time(row["decision_time_utc"]):
                raise ValueError("Artificial fixture must declare issuance at the cutoff")
        _, method = pairing["validate_arm"](rows, set(keys), ledger_id, arm, kind, set(actions))
        methods.append(method)
    if methods[0] == methods[1]:
        raise ValueError("Artificial methods must record distinct identities")
    return keys


def read_prepared(prepared):
    manifest = json.loads((prepared / "prediction_input_binding.json").read_bytes())
    binding = manifest["binding"]
    roster_bytes = (prepared / "decision_roster.jsonl").read_bytes()
    if (binding["schema"] != V2_SCHEMA or binding["evaluator_data_read"] is not False
            or digest(canonical_json(binding)) != manifest["ledger_id"]
            or digest(roster_bytes) != binding["decision_roster_sha256"]):
        raise ValueError("Prepared input binding has drifted")
    return manifest, read_rows(roster_bytes)


def write_event_packet(prepared, panel, event_group, output):
    """Expose one decision group's native pre-cutoff input with deterministic ordering."""
    manifest, roster = read_prepared(prepared)
    obs_bytes, _, obs_hash = read_bound(panel, "observations.jsonl")
    if obs_hash != manifest["binding"]["source_hashes"]["observations.jsonl"]:
        raise ValueError("Event packet source differs from the common input binding")
    decisions = [row for row in roster if row["event_group"] == event_group]
    if not decisions:
        raise ValueError("Requested event is outside the verified development roster")
    observations = [row for row in read_rows(obs_bytes) if row["event_group"] == event_group]
    observations.sort(key=lambda row: (row["onchain_second"], row["condition_id"]))
    packet = {
        "input_ledger_id": manifest["ledger_id"], "schema": V2_SCHEMA, "event_group": event_group,
        "decision_time_utc": decisions[0]["decision_time_utc"], "decisions": decisions,
        "observations": observations,
    }
    write_json(output, {"packet_sha256": digest(canonical_json(packet)), "packet": packet})


def check_labels(prepared, labels, clock, output):
    """On the evaluator side, reconcile keys and source clocks without scoring."""
    manifest, decisions = read_prepared(prepared)
    binding = manifest["binding"]

    label_bytes, label_receipt, label_hash = read_bound(labels, "settlement_labels.jsonl")
    clock_bytes, clock_receipt, clock_hash = read_bound(clock, "resolution_clock.json")
    if (label_receipt["verification"]["inputs"]["panel"]["sha256"] != binding["source_hashes"]["contracts.jsonl"]
            or label_receipt["verification"]["inputs"]["inventory"]["sha256"] != binding["source_hashes"]["v2-resolved/event_inventory.jsonl"]):
        raise ValueError("Development label source belongs to a different panel or inventory")
    chain = json.loads(clock_bytes)
    if (chain["status"] != "complete" or chain["chain_id"] != 137
            or chain["input_bindings"]["contracts_sha256"] != binding["source_hashes"]["contracts.jsonl"]
            or chain["input_bindings"]["inventory_sha256"] != binding["source_hashes"]["v2-resolved/event_inventory.jsonl"]
            or clock_receipt["observed"]["verified_consumer_receipt_groups"] != 0):
        raise ValueError("Development range or status in chain timing evidence differs")

    joined = {}
    for name, records in (("decisions", decisions), ("labels", read_rows(label_bytes)), ("clocks", chain["records"])):
        index = {(row["event_group"], row["condition_id"]): row for row in records}
        if len(index) != len(records):
            raise ValueError(f"Duplicate event/condition keys in {name}")
        joined[name] = index
    if (not decisions or len(decisions) != binding["counts"]["decisions"]
            or any(index.keys() != joined["decisions"].keys() for index in joined.values())):
        raise ValueError("Labels and timing records must both cover the full prediction roster")
    for decision in decisions:
        key = decision["event_group"], decision["condition_id"]
        label, timing = joined["labels"][key], joined["clocks"][key]
        target = label["gamma_settled_yes"]
        cutoff, reference = (utc_time(decision[k]) for k in ("decision_time_utc", "reference_candle_open_utc"))
        effective_end = reference + timedelta(minutes=1)
        if (set(label) != LABEL_FIELDS or type(target) is not int or target not in (0, 1)
                or type(label["binance_recomputed_yes"]) is not int or label["binance_recomputed_yes"] != target
                or label["event_date_et"] != decision["event_date_et"]
                or Decimal(label["strike_usdt"]) != Decimal(decision["strike_usdt"])
                or timing["event_date_et"] != decision["event_date_et"]
                or timing["status"] != "verified_resolution_inclusion"
                or utc_time(timing["reference_end_utc"]) != effective_end
                or not cutoff < effective_end <= utc_time(timing["canonical_block_timestamp_utc"])):
            raise ValueError(f"Inconsistent development label or clock: {key}")

    write_json(output, {
        "role": "evaluator-only development compatibility check", "ledger_id": manifest["ledger_id"],
        "event_groups": len({row["event_group"] for row in decisions}), "full_roster_matched": len(decisions),
        "label_and_clock_hashes": {"settlement_labels.jsonl": label_hash, "resolution_clock.json": clock_hash},
        "outcome_values_exported": False, "verified_receipt_time": False,
        "model_predictions_read": False, "scoring_performed": False, "formal_protocol_frozen": False,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_subparsers(dest="mode", required=True)
    prepare_cmd = selection.add_parser("prepare", help="Bind only prediction-side files")
    for option in ("panel", "inventory", "output"):
        prepare_cmd.add_argument(f"--{option}", required=True, type=Path)
    packet_cmd = selection.add_parser("packet", help="Write one verified development event input")
    for option in ("prepared", "panel", "output"):
        packet_cmd.add_argument(f"--{option}", required=True, type=Path)
    packet_cmd.add_argument("--event-group", required=True)
    labels_cmd = selection.add_parser("check-labels", help="Reconcile already inspected labels separately")
    for option in ("prepared", "labels", "clock", "output"):
        labels_cmd.add_argument(f"--{option}", required=True, type=Path)
    args = parser.parse_args()
    if args.mode == "prepare":
        prepare(args.panel, args.inventory, args.output)
    elif args.mode == "packet":
        write_event_packet(args.prepared, args.panel, args.event_group, args.output)
    else:
        check_labels(args.prepared, args.labels, args.clock, args.output)


if __name__ == "__main__":
    main()
