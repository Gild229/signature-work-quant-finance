# Replay weekly DeepSeek forecasts with a required integer output.
import argparse
from collections import Counter
import json
from pathlib import Path
from runpy import run_path
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from btc_weekly_scoring import paired_metrics


clean = run_path(str(ROOT / "221_replay_btc_weekly_deepseek_clean_prompt.py"))
llm = clean["llm"]
ablation = clean["ablation"]
canonical = llm.canonical
digest = clean["digest"]
read_json = clean["read_json"]
archived_calls = clean["archived_calls"]
checked_predictions = clean["checked_predictions"]
MODEL = clean["MODEL"]
OLD_CLEAN = clean["NEW"]
REQUIRED = "deepseek_required_integer"
ABSTENTION_TEXT = ", or null if you abstain"


def integer_request(previous):
    request = json.loads(previous, object_pairs_hook=ablation["UNIQUE_FIELDS"])
    message, = request["messages"]
    instructions, separate, payload = message["content"].partition("\n\n")
    if message["role"] != "user" or not separate or instructions.count(ABSTENTION_TEXT) != 1:
        raise ValueError("The cleaned prompt must contain the one original abstention allowance")
    if json.loads(payload, object_pairs_hook=ablation["UNIQUE_FIELDS"])["training_examples"] != []:
        raise ValueError("The input must use the original empty demonstration list")
    if request["response_format"] != {"type": "json_schema", "schema": llm.runtime.baseline.SCHEMA}:
        raise ValueError("Unexpected previous reply grammar")
    message["content"] = instructions.replace(ABSTENTION_TEXT, "", 1) + separate + payload
    request["response_format"]["schema"]["properties"]["return_bps"]["type"] = "integer"
    return canonical(request)


def verified_jobs(base, profile, few, empty, cleaned):
    empty_jobs, _ = ablation["prepare_jobs"](base, profile, few)
    weeks = {week for week, _ in empty_jobs}
    if set(empty) != weeks or set(cleaned) != weeks:
        raise ValueError("The earlier ledgers must cover exactly the same 104 forecast weeks")
    jobs = []
    for week, empty_request in empty_jobs:
        clean_request = clean["clean_request"](empty_request)
        for ledger, expected in ((empty, empty_request), (cleaned, clean_request)):
            row = ledger[week]
            if expected != row["request_json"].encode("ascii") or ablation["digest_bytes"](expected) != row["request_sha256"]:
                raise ValueError(f"Previous forecast input does not match its recorded request for {week}")
        jobs.append((week, integer_request(clean_request)))
    return jobs


def score(base, predictions):
    rows = base["validation_rows"]
    interval = base["protocol"]["development_interval"]
    statistics = {method: {row["target_week_start_utc"]: row["predictions"][method] for row in rows}
                  for method in rows[0]["predictions"]}
    methods = statistics | predictions
    comparison = statistics["training_mean"]
    common = set.intersection(*(set(series) for series in methods.values()))
    restrict = clean["restrict"]
    values = methods[REQUIRED]
    pairs = {}
    for name, reference in methods.items():
        if name == REQUIRED:
            continue
        on_weeks = set(values) & set(reference)
        pairs[name] = {
            "required_integer": paired_metrics(rows, restrict(values, on_weeks), restrict(reference, on_weeks), interval),
            "comparator": paired_metrics(rows, restrict(reference, on_weeks), restrict(comparison, on_weeks), interval),
        }
    return {
        "weeks_eligible": len(rows),
        "common_weeks": len(common),
        "available_metrics": {name: {
            "coverage": len(series) / len(rows), **paired_metrics(rows, series, comparison, interval)
        } for name, series in methods.items()},
        "common_metrics": {name: paired_metrics(rows, restrict(series, common), comparison, interval)
                           for name, series in methods.items()},
        "required_integer_paired": pairs,
    }


def run(args):
    original = args.baseline_run / MODEL
    profile, weights, template, profile_hash = llm.runtime.load_profile(original / "profile.json", args.assets_dir)
    base_path = args.baseline_run / "base.json"
    base = read_json(base_path)
    base_hash = digest(base_path)
    runtime_hash = digest(original / "runtime.json")
    original_method = read_json(original / "method.json")
    if (original_method["base_sha256"], original_method["profile_sha256"], profile["model_id"]) != (
        base_hash, profile_hash, MODEL
    ):
        raise ValueError("Original comparison does not bind the same feature matrix and model")
    for status_dir in (args.previous_no_examples, args.previous_cleaned):
        earlier = read_json(status_dir / "summary.json")
        if (earlier["base_sha256"], earlier["profile_sha256"], earlier["runtime_sha256"]) != (
            base_hash, profile_hash, runtime_hash
        ) or earlier["calls_sha256"] != digest(status_dir / "calls.jsonl"):
            raise ValueError("Prior ablation does not bind the same base, runtime and forecast evidence")
    few = archived_calls(original)
    empty = archived_calls(args.previous_no_examples)
    cleaned = archived_calls(args.previous_cleaned)
    jobs = verified_jobs(base, profile, few, empty, cleaned)
    clean["launch"](args, profile, weights, template, runtime_hash, jobs)

    calls = archived_calls(args.output)
    if set(calls) != set(cleaned):
        raise ValueError("Mandatory-integer run does not cover the original dates")
    for week, expected in jobs:
        row = calls[week]
        if expected != row["request_json"].encode("ascii") or ablation["digest_bytes"](expected) != row["request_sha256"]:
            raise ValueError(f"New request differs from its recorded forecast for {week}")
    predictions = {
        "deepseek_few_shot": checked_predictions(few, profile),
        "deepseek_no_examples_original_prompt": checked_predictions(empty, profile),
        OLD_CLEAN: checked_predictions(cleaned, profile),
        REQUIRED: checked_predictions(calls, profile),
    }
    statuses = Counter(item["status"] if item["status"] != "abstained" else "invalid_response"
                       for item in calls.values())
    rejects = Counter(item.get("error", item["status"]) if item["status"] != "abstained"
                      else "Unexpected null under mandatory integer schema"
                      for item in calls.values() if item["status"] != "ok")
    frequencies = Counter(calls[week]["prediction_bps"] for week in predictions[REQUIRED])
    llm.write_json(args.output / "summary.json", {
        "stage": "Retrospective DeepSeek mandatory integer experiment on BTC weekly development dates",
        "prompt_change": f"Deleted '{ABSTENTION_TEXT}'",
        "schema_change": "return_bps now requires integer, dropping null",
        "training_examples": [],
        "model_id": MODEL,
        "model_revision": profile["revision"],
        "base_sha256": base_hash,
        "profile_sha256": profile_hash,
        "runtime_sha256": runtime_hash,
        "calls_sha256": digest(args.output / "calls.jsonl"),
        "code_sha256": digest(Path(__file__)),
        "status_counts": dict(statuses),
        "invalid_or_failed_reasons": dict(rejects),
        "output_histogram_bp": dict(sorted(frequencies.items())),
        "valid_gt_100_percent": sum(count for value, count in frequencies.items() if value > 10000),
        **score(base, predictions),
        "formal_holdout_opened": False,
    })


def main():
    parser = argparse.ArgumentParser(description="Offline DeepSeek weekly mandatory-integer point forecast")
    parser.add_argument("--baseline-run", type=Path, required=True)
    parser.add_argument("--previous-no-examples", type=Path, required=True)
    parser.add_argument("--previous-cleaned", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--assets-dir", type=Path, required=True)
    parser.add_argument("--engine-assets-dir", type=Path, required=True)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
