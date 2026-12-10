# Replay weekly DeepSeek forecasts with example references removed from the prompt.
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from runpy import run_path
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from btc_weekly_scoring import paired_metrics


ablation = run_path(str(ROOT / "220_replay_btc_weekly_deepseek_no_examples.py"))
llm = ablation["llm"]
read_json = ablation["read_json"]
archived_calls = ablation["archived_calls"]
checked_predictions = ablation["checked_predictions"]
digest = llm.runtime.baseline.digest_path
MODEL = ablation["MODEL"]
DELETED = (
    "Use the examples to estimate the expected return conditional on the current features. ",
    "Do not assume a single example label is the answer. ",
)
NEW = "deepseek_no_examples_clean_prompt"


def clean_request(previous):
    request = json.loads(previous, object_pairs_hook=ablation["UNIQUE_FIELDS"])
    message, = request["messages"]
    instructions, separator, payload = message["content"].partition("\n\n")
    if message["role"] != "user" or not separator or instructions != llm.SYSTEM:
        raise ValueError("Unexpected original DeepSeek message layout or system instructions")
    if json.loads(payload, object_pairs_hook=ablation["UNIQUE_FIELDS"])["training_examples"] != []:
        raise ValueError("The previous ablation must have an empty training example list")
    for sentence in DELETED:
        if instructions.count(sentence) != 1:
            raise ValueError("The expected instruction did not appear exactly once")
        instructions = instructions.replace(sentence, "", 1)
    message["content"] = instructions + separator + payload
    return llm.canonical(request)


def launch(args, profile, weights, template, runtime_hash, jobs):
    args.output.mkdir()
    flags = llm.runtime.runtime_flags(profile)
    with llm.runtime.run_server(profile, weights, template, args.engine_assets_dir, args.output, flags) as (port, key), \
            (args.output / "calls.jsonl").open("xb") as ledger, \
            ThreadPoolExecutor(max_workers=profile["slots"]) as pool:
        if digest(args.output / "runtime.json") != runtime_hash:
            raise ValueError("Active runtime differs from the previous experiments")

        def invoke(job):
            week, request = job
            record, _ = llm.runtime.forecast_attempt(port, key, profile, week, request, 1)
            record.pop("feature_date")
            return {**llm.classify(record), "target_week_start_utc": week}

        for index, record in enumerate(pool.map(invoke, jobs), 1):
            llm.runtime.append_record(ledger, record)
            if index % 25 == 0 or index == len(jobs):
                print(f"{index}/{len(jobs)} clean-prompt forecast records", flush=True)


def restrict(series, weeks):
    return {week: value for week, value in series.items() if week in weeks}


def score(base, estimates):
    rows = base["validation_rows"]
    settings = base["protocol"]["development_interval"]
    weeks = {row["target_week_start_utc"] for row in rows}
    stats = {name: {row["target_week_start_utc"]: row["predictions"][name] for row in rows}
             for name in rows[0]["predictions"]}
    series = stats | estimates
    reference = series["training_mean"]
    common = set.intersection(*(set(values) for values in series.values()))
    cleaned = series[NEW]
    pairs = {}
    for name, benchmark in series.items():
        if name == NEW:
            continue
        matched = cleaned.keys() & benchmark.keys()
        pairs[name] = paired_metrics(rows, restrict(cleaned, matched), restrict(benchmark, matched), settings)
    return {
        "eligible_weeks": len(weeks),
        "common_weeks": len(common),
        "available_metrics": {name: {"coverage": len(values) / len(weeks), **paired_metrics(rows, values, reference, settings)}
                              for name, values in series.items()},
        "common_metrics": {name: paired_metrics(rows, restrict(values, common), reference, settings)
                           for name, values in series.items()},
        "clean_prompt_vs_each_comparator": pairs,
    }


def run(args):
    original = args.baseline_run / MODEL
    base_path = args.baseline_run / "base.json"
    base = read_json(base_path)
    pre = read_json(original / "method.json")
    prev = read_json(args.previous_no_examples / "summary.json")
    base_hash = digest(base_path)
    profile, weights, template, profile_hash = llm.runtime.load_profile(original / "profile.json", args.assets_dir)
    runtime_hash = digest(original / "runtime.json")
    if (base_hash != pre["base_sha256"] or base_hash != prev["base_sha256"]
            or profile_hash != pre["profile_sha256"] or profile_hash != prev["profile_sha256"]
            or profile["model_id"] != MODEL or digest(args.previous_no_examples / "runtime.json") != runtime_hash
            or digest(args.previous_no_examples / "calls.jsonl") != prev["calls_sha256"]):
        raise ValueError("The prior runs do not bind the same development sample or pinned DeepSeek runtime")
    few_calls = archived_calls(original)
    empty_calls = archived_calls(args.previous_no_examples)
    empty_jobs, _ = ablation["prepare_jobs"](base, profile, few_calls)
    if set(empty_calls) != {week for week, _ in empty_jobs}:
        raise ValueError("The previous no-example forecast weeks differ")
    jobs = []
    for week, expected in empty_jobs:
        recorded = empty_calls[week]["request_json"].encode("ascii")
        if recorded != expected or sha256(recorded).hexdigest() != empty_calls[week]["request_sha256"]:
            raise ValueError(f"Previous no-example request cannot be reproduced on {week}")
        jobs.append((week, clean_request(recorded)))

    launch(args, profile, weights, template, runtime_hash, jobs)
    calls = archived_calls(args.output)
    if set(calls) != set(empty_calls):
        raise ValueError("New forecast ledger does not cover the original dates")
    for week, expected in jobs:
        if calls[week]["request_json"].encode("ascii") != expected or calls[week]["request_sha256"] != sha256(expected).hexdigest():
            raise ValueError(f"New forecast request cannot be reproduced on {week}")
    estimates = {
        "deepseek_few_shot": checked_predictions(few_calls, profile),
        "deepseek_no_examples_original_prompt": checked_predictions(empty_calls, profile),
        NEW: checked_predictions(calls, profile),
    }
    frequencies = Counter(calls[week]["prediction_bps"] for week in estimates[NEW])
    report = {
        "stage": "Retrospective DeepSeek no-example prompt cleanup",
        "base_sha256": base_hash,
        "profile_sha256": profile_hash,
        "runtime_sha256": runtime_hash,
        "model_id": MODEL,
        "model_revision": profile["revision"],
        "previous_no_examples_summary_sha256": digest(args.previous_no_examples / "summary.json"),
        "calls_sha256": digest(args.output / "calls.jsonl"),
        "code_sha256": digest(Path(__file__)),
        "deleted_sentences": [sentence.strip() for sentence in DELETED],
        "training_examples": [],
        "status_counts": dict(Counter(item["status"] for item in calls.values())),
        "non_ok_reasons": dict(Counter(item.get("error", item["status"]) for item in calls.values()
                                       if item["status"] != "ok")),
        "clean_output_histogram_bp": dict(sorted(frequencies.items())),
        "valid_gt_100_percent": sum(count for value, count in frequencies.items() if value > 10000),
        **score(base, estimates),
        "formal_holdout_opened": False,
    }
    llm.write_json(args.output / "summary.json", report)


def main():
    parser = argparse.ArgumentParser(description="Offline DeepSeek forecast ablation removing two example instructions")
    parser.add_argument("--baseline-run", type=Path, required=True)
    parser.add_argument("--previous-no-examples", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--assets-dir", type=Path, required=True)
    parser.add_argument("--engine-assets-dir", type=Path, required=True)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
