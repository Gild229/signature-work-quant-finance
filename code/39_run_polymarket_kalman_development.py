from __future__ import annotations

import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from pathlib import Path
import runpy

import numpy as np


HERE = Path(__file__).resolve().parent
PROJECT = Path("/Users/lyc1z/Documents/ChatGPT/SW")
DEFAULT_SHARED = PROJECT / "evidence/restart_20261009/polymarket_shared_benchmark_inputs_20261125"
DEFAULT_KERNEL = PROJECT / "src/user_kalman_kernel.py"
KERNEL_SHA256 = "0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf"
LEDGER_ID = "c37253a767cfb60a5984be46539a2db263a35909313e30c310bbb24b4f947c25"
METHOD_ID = "kalman_observed_yes_quote_proxy"
METHOD_VERSION = "development_v1"
INITIAL_BETA = [0.0, 1.0, 0.0]
INITIAL_VARIANCE = 0.04
PROCESS_VARIANCE = 0.0001
OBSERVATION_VARIANCE = 0.01
ROBUST_Z_THRESHOLD = 2.75
MIN_ROBUST_WEIGHT = 0.20
PRICE_FIELD = "event_price_reported_notional_weighted"
validator = runpy.run_path(str(HERE / "37_validate_polymarket_development_arms.py"))
common = validator["common"]
canonical = validator["canonical"]
strict_json = validator["strict_json"]
read_bound = validator["bridge_api"]["read_bound"]
utc_time = validator["pairing"]["utc_time"]


def now():
    return datetime.now(UTC).isoformat()


def unpack_observations(case):
    window_start = case["window_start_seconds_from_cutoff"]
    if type(window_start) not in (int, float) or not isfinite(window_start) or window_start >= 0:
        raise ValueError("Expected a finite pre-cutoff window")
    rows = []
    previous_offset = None
    for observation in case["observations"]:
        offset = observation["seconds_from_cutoff"]
        total = observation["total_reported_notional"]
        signed = observation["signed_reported_notional"]
        price = observation[PRICE_FIELD]
        count = observation["trade_count"]
        if (not all(type(value) in (int, float) and isfinite(value) for value in (offset, total, signed, price))
                or not window_start <= offset < 0 or (previous_offset is not None and offset <= previous_offset)
                or total <= 0 or abs(signed) > total + 1e-9 or not 0 <= price <= 1
                or type(count) is not int or count < 1):
            raise ValueError(f"Invalid observation in {case['case_id']}")
        imbalance = max(-1.0, min(1.0, signed / total))
        rows.append((offset, price, np.array([1.0, price, imbalance]), count))
        previous_offset = offset
    return rows


def run_contract(case, kernel):
    rows = unpack_observations(case)
    if not rows:
        return {"status": "abstained", "reason_code": "no_own_pre_cutoff_observations", "probability": None,
                "observed_seconds": 0, "reported_fills": 0, "updates": 0, "clipped": False}

    beta = np.array(INITIAL_BETA)
    covariance = np.eye(len(beta)) * INITIAL_VARIANCE
    for previous, current in zip(rows, rows[1:]):
        prior, prior_covariance = kernel.kalman_predict_state(beta, covariance, PROCESS_VARIANCE)
        beta, covariance = kernel.kalman_measurement_update(
            prior, prior_covariance, previous[2][None, :], np.array([current[1]]), OBSERVATION_VARIANCE,
            robust_update=True, robust_z_threshold=ROBUST_Z_THRESHOLD, min_robust_weight=MIN_ROBUST_WEIGHT,
        )
    latest_time, latest_price, next_features, _ = rows[-1]
    raw_estimate = float(next_features @ beta)
    if not isfinite(raw_estimate) or not np.isfinite(beta).all() or not np.isfinite(covariance).all():
        raise ArithmeticError(f"Non-finite filter result for {case['case_id']}")
    estimate = max(0.0, min(1.0, raw_estimate))
    return {"status": "valid", "reason_code": None, "probability": estimate,
            "observed_seconds": len(rows), "reported_fills": sum(row[3] for row in rows), "updates": len(rows) - 1,
            "last_observation_seconds_from_cutoff": latest_time, "last_observed_yes_price": latest_price,
            "input_price_persistence_proxy": latest_price, "raw_estimate": raw_estimate, "clipped": raw_estimate != estimate,
            "coefficient_state": beta.tolist(), "coefficient_covariance": covariance.tolist()}


def verify_chronology(kernel):
    first = {"seconds_from_cutoff": -17, "trade_count": 1, "total_reported_notional": 20.0,
             "signed_reported_notional": 5.0, PRICE_FIELD: 0.4}
    last = {"seconds_from_cutoff": -3, "trade_count": 1, "total_reported_notional": 20.0,
            "signed_reported_notional": -5.0, PRICE_FIELD: 0.8}
    case = {"case_id": "synthetic", "window_start_seconds_from_cutoff": -60, "observations": []}
    empty = run_contract(case, kernel)
    if empty["status"] != "abstained" or empty["probability"] is not None or empty["updates"] != 0:
        raise AssertionError("Empty series must abstain without a model update")
    single = run_contract({**case, "observations": [first]}, kernel)
    if single["updates"] != 0 or single["probability"] != first[PRICE_FIELD]:
        raise AssertionError("A one-row history must use initial price persistence")

    prior = np.array(INITIAL_BETA)
    p = INITIAL_VARIANCE + PROCESS_VARIANCE
    x = np.array([1.0, 0.4, 0.25])
    innovation_variance = p * (x @ x) + OBSERVATION_VARIANCE
    expected_beta = prior + p * x / innovation_variance * (0.8 - x @ prior)
    full = run_contract({**case, "observations": [first, last]}, kernel)
    altered = run_contract({**case, "observations": [first, {**last, "signed_reported_notional": 5.0}]}, kernel)
    np.testing.assert_allclose(full["coefficient_state"], expected_beta, rtol=1e-7, atol=1e-8)
    np.testing.assert_array_equal(full["coefficient_state"], altered["coefficient_state"])
    np.testing.assert_allclose(full["raw_estimate"], np.array([1.0, 0.8, -0.25]) @ expected_beta,
                               rtol=1e-7, atol=1e-8)
    if full["updates"] != 1 or full["raw_estimate"] == altered["raw_estimate"]:
        raise AssertionError("The final trade flow may affect the forecast but not its own coefficient update")
    for invalid in ([last, first], [first, {**last, "seconds_from_cutoff": 0}]):
        try:
            run_contract({**case, "observations": invalid}, kernel)
        except ValueError:
            continue
        raise AssertionError("Invalid chronology passed input validation")
    return ["no_observation_abstention", "one_observation_persistence", "lagged_update_formula_and_design",
            "reject_reversed_or_at_cutoff_observations"]


def prepare_events(shared, kernel):
    manifest_bytes, receipt, manifest_sha = read_bound(shared, "local_pairing_manifest.json")
    manifest = strict_json(manifest_bytes)
    if receipt["input_ledger_id"] != LEDGER_ID or manifest["input_ledger_id"] != LEDGER_ID:
        raise ValueError("Use the exact shared development ledger")
    opened, expected, event_outputs, diagnostics = set(), {}, [], []
    for entry in manifest["events"]:
        group = entry["event_group"]
        name = entry["file"]
        if group in expected or name != f"event_{len(event_outputs)+1:03d}.json":
            raise ValueError("Unknown or repeated packet in the manifest")
        packet, _, packet_sha = read_bound(shared, "inputs/" + name)
        if packet_sha != entry["file_sha256"] or len(packet) != entry["bytes"]:
            raise ValueError("Shared packet does not match its local manifest")
        cases = common["unpack_cases"](strict_json(packet))
        crosswalk = entry["case_to_condition"]
        if len(cases) != entry["cases"] or [case["case_id"] for case in cases] != list(crosswalk):
            raise ValueError("Packet case order does not match its local crosswalk")
        cutoff = utc_time(entry["decision_time_utc"]).isoformat()
        keys = {(group, crosswalk[case["case_id"]], cutoff) for case in cases}
        if len(keys) != len(cases) or opened.intersection(keys):
            raise ValueError("Duplicate case condition in the exact roster")
        opened.update(keys)
        expected[group] = packet_sha, keys
        results = [run_contract(case, kernel) for case in cases]
        if (sum(result["observed_seconds"] for result in results) != entry["observations"]
                or sum(result["reported_fills"] for result in results) != entry["archived_fills"]
                or sum(result["status"] == "abstained" for result in results) != entry["zero_observation_cases"]):
            raise ValueError("Replayed observations do not match the archived packet counts")
        issued = now()
        event_rows = []
        for case, result in zip(cases, results, strict=True):
            condition = crosswalk[case["case_id"]]
            event_rows.append({"event_group": group, "condition_id": condition, "decision_time_utc": cutoff,
                               "input_ledger_id": LEDGER_ID, "arm": "quant", "method_id": METHOD_ID,
                               "method_version": METHOD_VERSION, "issued_at_utc": issued, "status": result["status"],
                               "reason_code": result["reason_code"], "probability": result["probability"], "action": None})
            diagnostics.append({"event_group": group, "condition_id": condition, "case_id": case["case_id"],
                                "issue_utc": issued, **result})
        event_outputs.append({"event_group": group, "input_sha256": packet_sha, "rows": event_rows})
    if len(event_outputs) != 14 or len(opened) != 154:
        raise ValueError("The exact 14-event, 154-case development ledger is required")
    bundle = {"schema": "polymarket_offline_development_arm_v1", "input_ledger_id": LEDGER_ID,
              "arm": "quant", "evidence_class": "declared_development_output", "events": event_outputs}
    validator["validate_bundle"](bundle, "quant", LEDGER_ID, expected, "probability", set())
    return bundle, diagnostics, manifest_sha


def write_bytes(path, body):
    with path.open("xb") as handle:
        handle.write(body)
    return sha256(body).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--shared-inputs", type=Path, default=DEFAULT_SHARED)
    parser.add_argument("--kernel", type=Path, default=DEFAULT_KERNEL)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Provide a new output directory")
    started = now()
    kernel = runpy.run_path(str(HERE / "28_replay_matched_kalman.py"))["load_kernel"](args.kernel, KERNEL_SHA256)
    checks = verify_chronology(kernel)
    bundle, cases, manifest_sha = prepare_events(args.shared_inputs, kernel)
    counts = {"event_groups": len(bundle["events"]), "cases": len(cases),
              "statuses": dict(Counter(case["status"] for case in cases)),
              "within_packet_measurement_updates": sum(case["updates"] for case in cases),
              "reported_fills": sum(case["reported_fills"] for case in cases),
              "observed_contract_seconds": sum(case["observed_seconds"] for case in cases),
              "clipped_estimates": sum(case["clipped"] for case in cases),
              "valid_cases_using_single_observation": sum(case["observed_seconds"] == 1 for case in cases)}
    args.output.mkdir(parents=True, exist_ok=False)
    bundle_sha = write_bytes(args.output / "arm_bundle.json", canonical(bundle) + b"\n")
    diagnoses_sha = write_bytes(args.output / "case_diagnostics.jsonl",
                                b"".join(canonical(case) + b"\n" for case in cases))
    receipt = {
        "method_id": METHOD_ID, "method_version": METHOD_VERSION, "code_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "archived_kernel_path": str(args.kernel.resolve()), "archived_kernel_sha256": KERNEL_SHA256,
        "numpy_version": np.__version__, "started_at_utc": started, "completed_at_utc": now(),
        "first_offline_forecast_issued_at_utc": cases[0]["issue_utc"],
        "last_offline_forecast_issued_at_utc": cases[-1]["issue_utc"],
        "input_ledger_id": LEDGER_ID, "paired_input_manifest_sha256": manifest_sha,
        "files_sha256": {"arm_bundle.json": bundle_sha, "case_diagnostics.jsonl": diagnoses_sha},
        "counts": counts, "artificial_checks_passed": checks, "bundle_validated": True,
        "scope": "Observed development output from archived Polymarket contract trade packets. Offline only.",
        "measurement": "Next occupied second's same-contract, reported-notional-weighted Yes trade price.",
        "design": ["intercept", "Yes price at the previous occupied second", "signed divided by total reported notional at the previous occupied second"],
        "state": {"unit": "independent contract and event packet", "initial_coefficients": INITIAL_BETA,
                  "initial_covariance": "0.04 times identity", "transition": "identity, no control input",
                  "process_variance_per_observed_transition": PROCESS_VARIANCE, "observation_variance": OBSERVATION_VARIANCE,
                  "robust_update": True, "robust_z_threshold": ROBUST_Z_THRESHOLD, "min_robust_weight": MIN_ROBUST_WEIGHT,
                  "sample_weights": "equal before the archived kernel's robust adjustment"},
        "defaults_basis": "Untuned engineering scales on the 0–1 price scale. Prior mean starts at price persistence and leaves the flow coefficient zero. Prior, update and observation standard deviations are 0.20, 0.01 and 0.10. Robust settings follow the kernel defaults.",
        "forecast": "Post-last-observation state times the last observed design. Clip the resulting scalar to [0,1] for the candidate output field. This represents a Yes trade-price proxy rather than a calibrated settlement probability or an executable quote.",
        "timing": "Use previous occupied second as design and newly observed price as measurement. Advance once per observed transition regardless of elapsed seconds. No stale-data threshold applied. All recorded inputs are strictly before historical cutoff; archival event time and true delivery time differ.",
        "coverage_policy": "Abstain on zero own observations, retain every roster row. For one own observation, use price persistence. No cross-contract feature or carry-over initialization.",
        "departures_from_proposal": "The original stock model forecasts next-day open-to-close returns. This engineering adaptation reuses the coefficient-state kernel to estimate the next observed threshold-contract Yes trade price from contract observations. It does not reproduce the full original factor model or fit any event settlement endpoint.",
        "binance_addon_read": False, "settlement_labels_read": False, "outcome_releases_read": False,
        "performance_scores_computed": False, "formal_protocol_frozen": False, "primary_endpoint": None,
    }
    write_bytes(args.output / "method_receipt.json", canonical(receipt) + b"\n")
    print(canonical({"output": str(args.output), "counts": counts,
                     "last_offline_forecast_issued_at_utc": cases[-1]["issue_utc"]}).decode())


if __name__ == "__main__":
    main()
