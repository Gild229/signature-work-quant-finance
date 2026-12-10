# Replay weekly DeepSeek forecasts with the original examples removed.
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import btc_weekly_llm as llm
from btc_weekly_scoring import paired_metrics


MODEL = "deepseek_r1_distill_qwen_1_5b"
UNIQUE_FIELDS = llm.runtime.baseline.unique_fields


def digest_bytes(data):
    return sha256(data).hexdigest()


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=UNIQUE_FIELDS)


def archived_calls(directory):
    with (directory / "calls.jsonl").open(encoding="utf-8") as stream:
        rows = [json.loads(line, object_pairs_hook=UNIQUE_FIELDS) for line in stream]
    days = [row["target_week_start_utc"] for row in rows]
    if len(rows) != len(set(days)):
        raise ValueError("The forecast ledger has duplicated weeks")
    return dict(zip(days, rows, strict=True))


def prepare_jobs(base, profile, original_calls):
    start = date(2023, 1, 2)
    weeks = [(start + timedelta(weeks=i)).isoformat() for i in range(104)]
    validation = base["validation_rows"]
    if weeks != [row["target_week_start_utc"] for row in validation] or set(weeks) != set(original_calls):
        raise ValueError("The ablation must use the original 104 consecutive development weeks")
    _, examples = llm.model_input(base, base["protocol"]["example_count"])
    jobs = []
    for row in validation:
        week = row["target_week_start_utc"]
        expected = llm.payload(profile, row["features"], examples)
        archived = original_calls[week]
        if archived["request_json"].encode("ascii") != expected or archived["request_sha256"] != digest_bytes(expected):
            raise ValueError(f"The original request no longer matches the archived input on {week}")
        jobs.append((week, llm.payload(profile, row["features"], [])))
    return jobs, examples


def checked_predictions(calls, profile):
    results = {}
    for week, record in calls.items():
        if record["status"] not in ("ok", "abstained"):
            continue
        raw = record["response_body"].encode("utf-8")
        if digest_bytes(raw) != record["response_sha256"]:
            raise ValueError(f"Reply checksum failed on {week}")
        parsed = llm.classify(llm.runtime.decode_response(raw, profile))
        if any(parsed[name] != record[name] for name in ("status", "prediction", "prediction_bps")):
            raise ValueError(f"Reply and normalized prediction differ on {week}")
        if parsed["status"] == "ok":
            results[week] = parsed["prediction"]
    return results


def run(args):
    base_path = args.baseline_run / "base.json"
    base = read_json(base_path)
    base_hash = llm.runtime.baseline.digest_path(base_path)
    original = args.baseline_run / MODEL
    reverse = args.baseline_run / f"{MODEL}_reverse_examples"
    method = read_json(original / "method.json")
    profile, weights, template, profile_hash = llm.runtime.load_profile(original / "profile.json", args.assets_dir)
    if any((base_hash != method["base_sha256"], profile_hash != method["profile_sha256"],
            profile["model_id"] != MODEL, method["system_prompt"] != llm.SYSTEM)):
        raise ValueError("The comparison no longer binds the frozen main benchmark and original model")
    original_calls = archived_calls(original)
    jobs, examples = prepare_jobs(base, profile, original_calls)
    reverse_method = read_json(reverse / "method.json")
    if (reverse_method["base_sha256"], reverse_method["profile_sha256"], reverse_method["reverse_examples"]) != (
        base_hash, profile_hash, True
    ):
        raise ValueError("The reversed-order diagnostic does not bind the same inputs and model")
    references = {"deepseek_few_shot": checked_predictions(original_calls, profile),
                  "deepseek_reversed_examples": checked_predictions(archived_calls(reverse), profile)}
    args.output.mkdir()
    for key in base["validation_rows"][0]["predictions"]:
        references[key] = {row["target_week_start_utc"]: row["predictions"][key] for row in base["validation_rows"]}
    flags = llm.runtime.runtime_flags(profile)
    runtime_hash = llm.runtime.baseline.digest_path(original / "runtime.json")
    with llm.runtime.run_server(profile, weights, template, args.engine_assets_dir, args.output, flags) as (port, key), \
            (args.output / "calls.jsonl").open("xb") as calls, \
            ThreadPoolExecutor(max_workers=profile["slots"]) as pool:
        if llm.runtime.baseline.digest_path(args.output / "runtime.json") != runtime_hash:
            raise ValueError("Local model runtime differs from the original experiment")

        def invoke(job):
            week, request = job
            record, _ = llm.runtime.forecast_attempt(port, key, profile, week, request, 1)
            record.pop("feature_date")
            return {**llm.classify(record), "target_week_start_utc": week}

        for number, record in enumerate(pool.map(invoke, jobs), start=1):
            llm.runtime.append_record(calls, record)
            if number % 25 == 0 or number == len(jobs):
                print(f"{number}/{len(jobs)} no-example forecast records", flush=True)

    records = archived_calls(args.output)
    for week, request in jobs:
        if records[week]["request_sha256"] != digest_bytes(request) or records[week]["request_json"].encode("ascii") != request:
            raise ValueError(f"The recorded no-example prompt differs on {week}")
    estimates = checked_predictions(records, profile)
    rows = base["validation_rows"]
    common = set(estimates).intersection(*(set(values) for values in references.values()))
    scores = {name: {week: value for week, value in series.items() if week in common}
              for name, series in (references | {"deepseek_no_examples": estimates}).items()}
    settings = base["protocol"]["development_interval"]
    no_examples = scores["deepseek_no_examples"]
    frequencies = Counter(records[week]["prediction_bps"] for week in estimates)
    original_demo_bps = [item["return_bps"] for item in examples]
    report = {
        "stage": "Retrospective DeepSeek no-example development ablation",
        "changed_prompt_field": "training_examples set to []",
        "system_prompt_unchanged": True,
        "model_id": MODEL,
        "model_revision": profile["revision"],
        "base_sha256": base_hash,
        "profile_sha256": profile_hash,
        "runtime_sha256": runtime_hash,
        "code_sha256": llm.runtime.baseline.digest_path(Path(__file__)),
        "calls_sha256": llm.runtime.baseline.digest_path(args.output / "calls.jsonl"),
        "attempted": len(records),
        "status_counts": dict(Counter(entry["status"] for entry in records.values())),
        "common_weeks": len(common),
        "unique_no_example_outputs": len(frequencies),
        "no_example_output_histogram_bps": dict(sorted(frequencies.items())),
        "number_equal_to_original_demo_value": sum(frequencies[val] for val in set(original_demo_bps)),
        "changed_vs_original_few_shot_weeks": sum(value != scores["deepseek_few_shot"][week]
                                                for week, value in no_examples.items()),
        "metrics_common": {name: paired_metrics(rows, prediction, scores["training_mean"], settings)
                           for name, prediction in scores.items()},
        "no_examples_vs_comparators": {name: paired_metrics(rows, no_examples, scores[name], settings)
                                      for name in ("deepseek_few_shot", "fixed_ols", "online_kalman", "expanding_mean")},
        "formal_holdout_opened": False,
    }
    llm.write_json(args.output / "summary.json", report)


def main():
    parser = argparse.ArgumentParser(description="Offline DeepSeek weekly no-example ablation")
    parser.add_argument("--baseline-run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--assets-dir", type=Path, required=True)
    parser.add_argument("--engine-assets-dir", type=Path, required=True)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
