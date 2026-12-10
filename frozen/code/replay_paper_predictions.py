# Reproduce development tables from archived weekly forecasts.
import argparse
from collections import Counter
import csv
from datetime import date, timedelta
from hashlib import sha256
import io
import json
from math import isclose
from pathlib import Path
import re
from runpy import run_path
import sys


CODE = Path(__file__).resolve().parent
REPO = CODE.parent
sys.path.insert(0, str(CODE))

import btc_weekly_scoring as scoring


BASE_SHA256 = "2cd11ea0b28cf495044f87cf06fe0ba8ff7e1c825e6975c6161c70eddb7f5b78"
INTERFACE_SHA256 = "bcecb05486af1e369cb77095c13e5ccb49e54725d4608daed45c7feb446da971"
PREDICTIONS_SHA256 = "17c7474df942b3fcb849ce26402fa13ff3bd60fedf442b6230783e42165000a0"
FIELDS = ("model_id", "target_week_start_utc", "status", "return_bps")
MAIN_MODELS = (
    "smollm3_few_shot", "deepseek_r1_distill_qwen_1_5b", "qwen2_5_1_5b_instruct",
    "smollm2_1_7b_instruct", "phi_3_mini_4k_instruct",
)
REVERSE = "deepseek_r1_distill_qwen_1_5b_reverse_examples"
VARIANTS = (
    "deepseek_no_examples_original_prompt", "deepseek_no_examples_clean_prompt",
    "deepseek_required_integer",
)
RECEIPT_PINS = {
    "btc_weekly_development_20261208": "ab4c3b14a9838dc4f6f0efa0c848fb5dcff064419c13834d607de03dd7e376a2",
    "btc_weekly_deepseek_no_examples_20261208": "990e7a962615b1987ec65e63eab2c47af18023b4c9bab5823ba3cb9c0830e37e",
    "btc_weekly_deepseek_clean_prompt_20261208": "b272d98cfabd19f7b887e72346e485f6085da0a66ccf0676d2ee1503ee5bb376",
    "btc_weekly_deepseek_required_integer_20261208": "d6217db6bc289c59a780583cf0342cd7c8f0e60e51027bc12e3a87b594928f47",
}


def checked_bytes(path, expected):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ValueError(f"Unexpected SHA-256: {path}")
    return raw


def compare(actual, expected, location):
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise ValueError(f"Wrong object at {location}")
        for key, value in expected.items():
            if key not in actual:
                raise ValueError(f"Missing field: {location}.{key}")
            compare(actual[key], value, f"{location}.{key}")
    elif isinstance(expected, list):
        if not isinstance(actual, (list, tuple)) or len(actual) != len(expected):
            raise ValueError(f"Wrong sequence at {location}")
        for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
            compare(left, right, f"{location}[{index}]")
    elif type(expected) is float:
        if type(actual) not in (int, float) or not isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-9):
            raise ValueError(f"Numerical result differs at {location}: {actual!r} != {expected!r}")
    elif actual != expected:
        raise ValueError(f"Result differs at {location}: {actual!r} != {expected!r}")


def load_predictions():
    path = REPO / "results/archived_predictions.csv"
    raw = checked_bytes(path, PREDICTIONS_SHA256)
    companion = (REPO / "results/archived_predictions.sha256").read_text(encoding="ascii")
    if companion != f"{PREDICTIONS_SHA256}  archived_predictions.csv\n" or len(raw) != 44977:
        raise ValueError("Normalized prediction archive metadata differs")
    reader = csv.DictReader(io.StringIO(raw.decode("ascii"), newline=""))
    if tuple(reader.fieldnames or ()) != FIELDS:
        raise ValueError("Unexpected normalized prediction columns")
    rows = list(reader)
    if len(rows) != 936 or any(set(row) != set(FIELDS) or None in row.values() for row in rows):
        raise ValueError("Expected exactly 936 complete normalized prediction rows")
    keys = [(row["model_id"], row["target_week_start_utc"]) for row in rows]
    if keys != sorted(keys) or len(set(keys)) != len(rows):
        raise ValueError("Prediction rows must have unique, deterministically ordered keys")
    expected_weeks = [(date(2023, 1, 2) + timedelta(weeks=i)).isoformat() for i in range(104)]
    results = {model: {} for model in (*MAIN_MODELS, REVERSE, *VARIANTS)}
    for row in rows:
        model, week, status, text = (row[field] for field in FIELDS)
        if model not in results or status not in ("ok", "abstained", "invalid_response", "runtime_failure"):
            raise ValueError("Unexpected model identifier or response status")
        if status == "ok":
            if not re.fullmatch(r"0|-?[1-9][0-9]*", text):
                raise ValueError("Accepted predictions require canonical integer basis points")
            bps = int(text)
            if bps < -10000:
                raise ValueError("Accepted simple returns cannot be below -10000 basis points")
        else:
            if text:
                raise ValueError("Non-accepted predictions must leave return_bps empty")
            bps = None
        results[model][week] = {
            "status": status, "prediction_bps": bps,
            "prediction": bps / 10000 if bps is not None else None,
        }
    if any(list(series) != expected_weeks for series in results.values()):
        raise ValueError("Every archived series must cover the identical 104 consecutive weeks")
    counts = dict(Counter(row["status"] for row in rows))
    if counts != {"ok": 790, "abstained": 90, "invalid_response": 56}:
        raise ValueError("Archived status counts differ")
    return results, counts


def load_base(base_path, documented):
    raw = base_path.read_bytes()
    base = json.loads(raw)
    interface = {
        "training_rows": base["training_rows"],
        "validation_rows": [{key: value for key, value in row.items() if key != "predictions"}
                            for row in base["validation_rows"]],
    }
    encoded = json.dumps(interface, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                         allow_nan=False).encode("ascii")
    if sha256(encoded).hexdigest() != INTERFACE_SHA256:
        raise ValueError("Weekly dates, rounded model inputs, labels or availability audits differ from the original archive")
    protocol_path = REPO / "configs/btc_weekly_development_v1.json"
    protocol_sha = "a4c6c05560762ff98fe5062317f1217b8e822845a6dd3e2dc43da83590501606"
    protocol = json.loads(checked_bytes(protocol_path, protocol_sha))
    weekly = base_path.with_name("weekly.csv")
    weekly_sha = documented["local_artifact_sha256"]["weekly.csv"]
    weekly_raw = checked_bytes(weekly, weekly_sha)
    checked_bytes(CODE / "btc_validation_kalman.py", "a339aa889ccf6c54f2f0db4d1ad28baf9e5c33b5b0e2090c40846ce4e3e6bc66")
    kernel = REPO / "src/user_kalman_kernel.py"
    checked_bytes(kernel, "0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf")
    import btc_weekly_baselines as baselines

    rows = list(csv.DictReader(io.StringIO(weekly_raw.decode("utf-8"), newline="")))
    rebuilt = baselines.forecast(rows, protocol["first_validation_week"], protocol["last_validation_week"],
                                 kernel, protocol["kalman_process_to_observation_ratio_per_week"])
    rebuilt.update(
        weekly_input_sha256=weekly_sha, protocol=protocol, protocol_sha256=protocol_sha,
        code_sha256={name: documented["code_sha256"][name] for name in (
            "217_btc_weekly_development_benchmark.py", "btc_weekly_baselines.py",
            "btc_weekly_llm.py", "btc_weekly_scoring.py",
        )},
    )
    if set(base) != set(rebuilt):
        raise ValueError("Unexpected reconstructed-base fields")
    compare(base, rebuilt, "base_recomputed_from_pinned_weekly_data")
    compare(base["metadata"], documented["baseline_metadata"], "original_calibration")
    return base, sha256(raw).hexdigest()


def replay(base_path):
    receipts = {
        name: json.loads(checked_bytes(REPO / "evidence/restart_20261009" / name / "completion.json", digest))
        for name, digest in RECEIPT_PINS.items()
    }
    documented = receipts["btc_weekly_development_20261208"]
    archive_only = {"218_btc_weekly_agent_strategy.py", "btc_weekly_agent_strategy.py"}
    for filename, expected in documented["code_sha256"].items():
        if filename in archive_only and not (CODE / filename).is_file():
            continue
        checked_bytes(CODE / filename, expected)
    for name, script in (
        ("no_examples", "220_replay_btc_weekly_deepseek_no_examples.py"),
        ("clean_prompt", "221_replay_btc_weekly_deepseek_clean_prompt.py"),
        ("required_integer", "222_replay_btc_weekly_deepseek_required_integer.py"),
    ):
        checked_bytes(CODE / script, receipts[f"btc_weekly_deepseek_{name}_20261208"]["code_sha256"])
    base, actual_base_sha = load_base(base_path, documented)
    weekly = base_path.with_name("weekly.csv")
    results, counts = load_predictions()
    rows = base["validation_rows"]
    weeks = [row["target_week_start_utc"] for row in rows]
    if weeks != list(results[MAIN_MODELS[0]]) or tuple(base["protocol"]["model_ids"]) != MAIN_MODELS:
        raise ValueError("The normalized archive does not match the reconstructed benchmark")
    count = base["protocol"]["example_count"]
    training = base["training_rows"]
    indices = [round(i * (len(training) - 1) / (count - 1)) for i in range(count)]
    demonstrations = [round(10000 * training[i]["realized_return"]) for i in indices]
    interval = base["protocol"]["development_interval"]
    main = scoring.summarize(rows, {model: (results[model], demonstrations) for model in MAIN_MODELS}, interval)
    compare(main["common_support_metrics"], documented["metrics_common"], "main")
    compare(main["kalman_vs_static_ols"], documented["kalman_vs_fixed_ols"], "kalman_vs_fixed_ols")
    compare(main["model_diagnostics"], documented["model_diagnostics"], "model_diagnostics")
    audit = run_path(str(CODE / "219_audit_btc_weekly_benchmark.py"))
    inputs = audit["audit_boundaries"](base, weekly)
    expanding = audit["additional_expanding_ols"](base, inputs)
    reference = {row["target_week_start_utc"]: row["predictions"]["training_mean"] for row in rows}
    online = {row["target_week_start_utc"]: row["predictions"]["online_kalman"] for row in rows}
    expanding_metrics = scoring.paired_metrics(rows, expanding, reference, interval)
    online_vs_expanding = scoring.paired_metrics(rows, online, expanding, interval)
    sensitivity = documented["independent_audit"]["expanding_ols_sensitivity"]
    compare(expanding_metrics, sensitivity["expanding_ols_vs_training_mean"], "expanding_ols")
    compare(online_vs_expanding, sensitivity["online_kalman_vs_expanding_ols"], "online_vs_expanding")
    numeric = {
        model: {week: item["prediction"] for week, item in series.items() if item["status"] == "ok"}
        for model, series in results.items()
    }
    selected = {"deepseek_few_shot": numeric[MAIN_MODELS[1]], **{name: numeric[name] for name in VARIANTS}}
    required = run_path(str(CODE / "222_replay_btc_weekly_deepseek_required_integer.py"))
    ablations = required["score"](base, selected)
    expected = receipts["btc_weekly_deepseek_required_integer_20261208"]
    for key in ("weeks_eligible", "common_weeks", "available_metrics", "common_metrics", "required_integer_paired"):
        compare(ablations[key], expected[key], f"ablation.{key}")
    if ablations["common_weeks"] != 11:
        raise ValueError("The four-version common support must contain exactly 11 weeks")
    cleaned = receipts["btc_weekly_deepseek_clean_prompt_20261208"]
    compare(ablations["available_metrics"], cleaned["available_metrics"], "clean_available")
    empty = receipts["btc_weekly_deepseek_no_examples_20261208"]
    compare(ablations["available_metrics"][VARIANTS[0]], empty["metrics_common"]["deepseek_no_examples"], "empty_available")
    original = results[MAIN_MODELS[1]]
    reverse = results[REVERSE]
    order = {
        "common_numeric_weeks": len(weeks),
        "changed_numeric_predictions": sum(original[week]["prediction_bps"] != reverse[week]["prediction_bps"] for week in weeks),
        "original_last_demo_bp": demonstrations[-1], "reversed_last_demo_bp": demonstrations[0],
        "original_matches_last_demo": sum(item["prediction_bps"] == demonstrations[-1] for item in original.values()),
        "reversed_matches_last_demo": sum(item["prediction_bps"] == demonstrations[0] for item in reverse.values()),
    }
    compare(order, documented["deepseek_example_order_diagnostic"], "example_order")
    main_table = {**main["coverage_and_available_metrics"], "expanding_ols": {"coverage": 1.0, **expanding_metrics}}
    return {
        "schema": "btc_weekly_archived_prediction_replay_v1",
        "mode": "CPU arithmetic replay of previously generated development predictions",
        "base_sha256": actual_base_sha, "original_archive_base_sha256": BASE_SHA256,
        "base_bytes_match_original": actual_base_sha == BASE_SHA256,
        "model_input_interface_sha256": INTERFACE_SHA256,
        "weekly_csv_sha256": base["weekly_input_sha256"],
        "archived_predictions_sha256": PREDICTIONS_SHA256,
        "aggregate_receipt_sha256": RECEIPT_PINS,
        "archived_prediction_rows": 936, "archived_series": 9, "status_counts": counts,
        "main_table": main_table, "main_model_diagnostics": main["model_diagnostics"],
        "kalman_vs_fixed_ols": main["kalman_vs_static_ols"], "kalman_vs_expanding_ols": online_vs_expanding,
        "deepseek_example_order_diagnostic": order,
        "deepseek_reverse_metrics": scoring.paired_metrics(rows, numeric[REVERSE], reference, interval),
        "deepseek_ablation": ablations,
        "documented_aggregate_results_matched": True,
        "raw_model_responses_rechecked_in_this_run": False,
        "normalized_export_source_validation": "All 936 source request/reply records were checked against the original pinned receipts before export; this run verifies the fixed normalized export.",
        "fresh_inference_calls": 0, "network_calls": 0, "formal_holdout_opened": False,
        "limits": [
            "Historical development forecast errors; no trading returns or prospective forecasts.",
            "Available-sample metrics use model-specific weeks; compare methods on the reported identical paired support.",
            "Failed and abstained model responses retain status and have no numerical forecast in the normalized export.",
            "The expanding-OLS sensitivity is recalculated from the existing development weekly data using its original availability rule.",
            "Base-file floating-point serialization may differ across platforms; the exact input interface and source hashes are required, and numeric reconstruction uses relative tolerance 1e-12 and absolute tolerance 1e-9.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description="Reproduce weekly BTC paper tables from normalized archived predictions without model inference")
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.output.exists():
            raise ValueError("Choose a new output file; archived or previous results are never overwritten")
        result = replay(args.base)
        raw = (json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        with args.output.open("xb") as stream:
            stream.write(raw)
        print(f"Reproduced {len(result['main_table'])} main rows and four DeepSeek versions; common support: 11 weeks. No fresh inference.")
    except (KeyError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
