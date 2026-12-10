# Audit forecast issuance, outcome access, and scoring against retained records.
import argparse
from base64 import b64decode
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
from pathlib import Path
import sys


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_bytes())


def by_line(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def item_digest(item):
    data = json.dumps(item, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    return sha256(data.encode()).hexdigest()


def index_unique(rows, keys):
    index = {tuple(row[key] for key in keys): row for row in rows}
    require(len(index) == len(rows), f"Duplicate records for {keys}")
    return index


def verify_model(root, name, positions, packets, llm, example_indices, examples, seals):
    folder = root / "llm" / name
    calls = index_unique(by_line(folder / "calls.jsonl"), ["target_week_start_utc"])
    dispatches = index_unique(by_line(folder / "dispatch.jsonl"), ["target_week_start_utc"])
    model = read_json(folder / "method.json")
    profile = {**llm.runtime.PROFILE_DEFAULTS, **read_json(folder / "profile.json")}
    runtime = read_json(folder / "runtime.json")
    development_runtime = read_json(root / "development/original" / name / "runtime.json")
    require(runtime == development_runtime, f"Runtime identity differs for {name}")
    require(model["training_example_original_indices"] == example_indices and model["training_examples"] == examples,
            f"Training demonstration identity differs for {name}")
    require(model["input_sha256"] == digest(root / "data/features.json"), f"Feature digest differs for {name}")
    require(calls.keys() == dispatches.keys(), f"Call/dispatch coverage differs for {name}")
    require(len(calls) == 90, f"Not all model-week positions have complete raw calls for {name}")
    usage, finish_reasons = [], Counter()
    for (week,), call in calls.items():
        dispatch = dispatches[week,]
        trace = positions[week, name]
        require(trace["attempted"] and trace["status"] == call["status"], f"Unbound status for {name} {week}")
        require(call["attempt"] == 1 and dispatch["attempt"] == 1, f"First-attempt policy failed for {name} {week}")
        expected_request = llm.payload(profile, packets[week,]["features"], examples)
        request_sha = sha256(expected_request).hexdigest()
        require(expected_request == call["request_json"].encode() == dispatch["request_json"].encode() and
                trace["request_sha256"] == dispatch["request_sha256"] == call["request_sha256"] == request_sha,
                f"Original prompt/flags or request hash failed for {name} {week}")
        if call.get("response_sha256"):
            response = (call["response_body"].encode() if "response_body" in call
                        else b64decode(call["response_body_base64"], validate=True))
            require(sha256(response).hexdigest() == trace["response_sha256"] == call["response_sha256"],
                    f"Response digest differs for {name} {week}")
            if call["http_status"] == 200:
                raw = json.loads(response)
                choice, = raw["choices"]
                finish_reasons[choice["finish_reason"]] += 1
                usage.append(raw["usage"]["completion_tokens"])
                if trace["status"] == "ok":
                    require(choice["finish_reason"] == "stop" and
                            json.loads(choice["message"]["content"]) == {"return_bps": trace["prediction_bps"]},
                            f"Accepted record differs from its raw first response for {name} {week}")
        require(trace["call_id"] == call["call_id"] == dispatch["call_id"] and
                trace["request_started_at_utc"] == call["request_started_at_utc"] and
                trace["response_observed_at_utc"] == call["response_observed_at_utc"] and
                trace["response_observed_at_utc"] <= seals[week,]["sealed_at_actual_utc"] and
                trace["request_started_at_utc"] <= trace["response_observed_at_utc"],
                f"Call identity or execution chronology failed for {name} {week}")
        require(call["weights_sha256"] == model["weights_sha256"] and
                call["engine_server_sha256"] == runtime["engine_server_sha256"] and
                call["active_chat_template_sha256"] == runtime["chat_template_sha256"],
                f"Call provenance differs from the inspected firmware for {name} {week}")
    return {
        "verified_raw_requests": len(calls), "finish_reason_counts": dict(finish_reasons),
        "max_completion_tokens": max(usage, default=None), "calls_sha256": digest(folder / "calls.jsonl"),
        "runtime_matches_development": True,
    }


def verify(root):
    ledger = read_json(root / "ledger.json")
    score = read_json(root / "score.json")
    receipt = read_json(root / "run_receipt.json")
    frozen = root / "frozen"
    protocol_file = frozen / "configs/btc_weekly_holdout_protocol_v1.json"
    protocol = read_json(protocol_file)
    protocol_sha = digest(protocol_file)
    require(ledger["protocol_sha256"] == score["protocol_sha256"] == protocol_sha and
            score["ledger_sha256"] == digest(root / "ledger.json"), "Frozen score does not bind the protocol and ledger")
    for name, expected in protocol["frozen_artifacts"].items():
        require(digest(frozen / name) == expected, f"Frozen file mismatch: {name}")
    for name, expected in receipt["file_sha256"].items():
        require(digest(root / name) == expected, f"Post-run artifact digest mismatch: {name}")
    weeks = [row["target_week_start_utc"] for row in ledger["rows"]]
    methods = protocol["method_roster"]["statistical_models"] + protocol["method_roster"]["llm_models"]
    positions = index_unique(by_line(root / "execution.jsonl"), ["target_week_start_utc", "method_id"])
    seals = index_unique(by_line(root / "forecast_seals.jsonl"), ["target_week_start_utc"])
    outcomes = index_unique(by_line(root / "outcome_audit.jsonl"), ["target_week_start_utc"])
    audits = index_unique(by_line(root / "update_audit.jsonl"), ["target_week_start_utc"])
    packets = index_unique(read_json(root / "data/features.json"), ["target_week_start_utc"])
    require(len(weeks) == len(seals) == len(outcomes) == len(audits) == len(packets) == 90,
            "Not all expected weeks are present")
    require(set(positions) == {(week, method) for week in weeks for method in methods},
            "Expected exactly 990 planned method-week positions")
    handoff = read_json(root / "checkpoint_handoff.json")
    require(all(handoff["checkpoint_checks"].values()) and len(handoff["handoff_updates"]) == 105,
            "Checkpoint handoff did not reproduce the locked posterior")
    admitted = handoff["mature_target_weeks"].copy()
    admitted_reserved = set()
    excluded_bridge = "2024-12-30"
    for k, row in enumerate(ledger["rows"]):
        week = row["target_week_start_utc"]
        packet, seal, outcome, audit = packets[week,], seals[week,], outcomes[week,], audits[week,]
        require(seal["feature_record_sha256"] == item_digest(packet) and seal["forecast_states"] == row["forecasts"],
                f"Sealed forecast artifact differs for {week}")
        require(seal["sealed_at_actual_utc"] <= outcome["actual_read_completed_at_utc"] and
                outcome["forecast_seal_sha256"] == item_digest(seal), f"Outcome access ordering failed for {week}")
        target = outcome["realized_return"]
        require(row["realized_return"] == target, f"Outcome differs from scoring ledger for {week}")
        if target is not None:
            require(outcome["closing"] / outcome["opening"] - 1 == target, f"Open/close arithmetic differs for {week}")
        for method in methods:
            position = positions[week, method]
            expected = row["forecasts"][method]
            require({key: position[key] for key in expected} == expected and
                    position["forecast_seal_sha256"] == item_digest(seal),
                    f"Position/calculation link differs for {week} {method}")
        started = audit["starting_posterior"]
        nominal_cutoff = datetime.fromisoformat(row["issued_at_utc"])
        expected_to_admit = [prior for prior in weeks[:k] if prior not in admitted_reserved and
                             outcomes[prior,]["realized_return"] is not None and packets[prior,]["features"] is not None and
                             datetime.fromisoformat(outcomes[prior,]["label_available_after_utc"]) < nominal_cutoff]
        observed_updates = [update["label_target_week_start_utc"] for update in audit["newly_assimilated"]]
        require(expected_to_admit == observed_updates, f"Chronological update eligibility differs for {week}")
        for update in audit["newly_assimilated"]:
            prior = update["label_target_week_start_utc"]
            require(update["previous"] == started and prior != excluded_bridge and
                    update["decimal_outcome"] == outcomes[prior,]["realized_return"] and
                    update["label_feature_vector"] == packets[prior,]["features"],
                    f"Adaptive update does not match its traced inputs for {prior}")
            require(datetime.fromisoformat(update["posterior"]["posterior_feature_origin_utc"]) -
                    datetime.fromisoformat(started["posterior_feature_origin_utc"]) ==
                    timedelta(weeks=update["update_elapsed_utc_weeks"]), f"Update elapsed-time mismatch for {prior}")
            started = update["posterior"]
        require(started == audit["posterior_for_projection"] and audit["projection_replaced_posterior"] is False,
                f"Projection mutated the posterior for {week}")
        require(nominal_cutoff - datetime.fromisoformat(started["posterior_feature_origin_utc"]) ==
                timedelta(weeks=audit["projection_elapsed_utc_weeks"]), f"Projection clock differs for {week}")
        admitted.extend(observed_updates)
        admitted_reserved.update(observed_updates)
        require(admitted == audit["mature_target_weeks_for_all_three_adaptive_methods"] and
                len(admitted) == started["expanding_observation_count"],
                f"Adaptive cohort diverged for {week}")
    require(audits[weeks[0],]["projection_elapsed_utc_weeks"] == 2 and
            not audits[weeks[1],]["newly_assimilated"] and weeks[0] in
            [r["label_target_week_start_utc"] for r in audits[weeks[2],]["newly_assimilated"]],
            "Initial two-week lag or first reserved update is incorrect")
    require(excluded_bridge not in admitted and excluded_bridge not in weeks, "Reserved bridge entered the replay")
    primary = score["primary_comparison"]
    gaps = []
    for row in ledger["rows"]:
        y = row["realized_return"]
        left = row["forecasts"]["online_kalman"]["prediction_decimal"]
        right = row["forecasts"]["fixed_ols"]["prediction_decimal"]
        if y is not None and left is not None and right is not None:
            gaps.append((row["target_week_start_utc"], (10000 * (left - y)) ** 2 - (10000 * (right - y)) ** 2))
    require([k for k, _ in gaps] == primary["sample_dates"] and
            math.isclose(math.fsum(x for _, x in gaps) / len(gaps), primary["mean_paired_mse_difference_bp_squared"],
                         rel_tol=1e-12), "Independent paired loss calculation differs")
    sys.path.insert(0, str(frozen / "code"))
    import btc_weekly_llm as llm
    base = read_json(root / "data/calibration/base.json")
    indices, examples = llm.model_input(base, 8)
    raw = {name: verify_model(root, name, positions, packets, llm, indices, examples, seals)
           for name in protocol["method_roster"]["llm_models"]}
    return {
        "protocol_sha256": protocol_sha, "ledger_sha256": digest(root / "ledger.json"),
        "verified_weekly_forecast_seals_and_outcomes": len(weeks),
        "verified_actual_method_week_positions": sum(entry["attempted"] for entry in positions.values()),
        "verified_handoff_updates": len(handoff["handoff_updates"]),
        "verified_strictly_mature_reserved_updates": len(admitted_reserved),
        "bridge_excluded": True, "verified_raw_llm": raw,
        "independent_primary_paired_loss_recomputed": True,
    }


def main():
    parser = argparse.ArgumentParser(description="Cross-check forecast sources, chronology, and first-call provenance")
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = verify(args.run_dir)
    formatted = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(formatted)
    print(formatted, end="")


if __name__ == "__main__":
    main()
