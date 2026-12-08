import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from runpy import run_path
from shutil import copyfile
import subprocess
import sys


CODE = Path(__file__).resolve().parent
REPO = CODE.parent
EVIDENCE = REPO / "evidence/restart_20261009"
PROTOCOL = REPO / "configs/btc_weekly_development_v1.json"
KERNEL = REPO / "src/user_kalman_kernel.py"
BENCHMARK = "217_btc_weekly_development_benchmark.py"
DEEPSEEK = "deepseek_r1_distill_qwen_1_5b"
REVERSE = DEEPSEEK + "_reverse_examples"
REVERSE_DIGESTS = {
    "method.json": "98b3feb4cbd2606d1523a049faf423d49cf891a33b42dc077491046b05f2839d",
    "predictions.json": "28dd90354222d63b2b2667cb414156e65b975b3627a8d0c415b2292496b7b881",
    "calls.jsonl": "87783078ec854073ceecca9adc5378640566f9d0403c243fe6fc8a72fc687777",
}
ABLATIONS = (
    ("no_examples", "220_replay_btc_weekly_deepseek_no_examples.py"),
    ("clean_prompt", "221_replay_btc_weekly_deepseek_clean_prompt.py"),
    ("required_integer", "222_replay_btc_weekly_deepseek_required_integer.py"),
)


def read_json(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as stream:
        actual = sha256()
        for block in iter(lambda: stream.read(65536), b""):
            actual.update(block)
        return actual.hexdigest()


def verify_digest(path, expected):
    if digest(path) != expected:
        raise ValueError(f"Unexpected SHA-256 for {path}")


def run(script, *args):
    command = [sys.executable, "-I", "-B", str(CODE / script), *map(str, args)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{script}: {result.stderr.strip() or result.stdout.strip()}")


def stage_ledgers(archive, output, receipt):
    models = receipt["llm_runtime_models"]
    for name in (*receipt["scope"]["model_ids"], REVERSE):
        model = models[DEEPSEEK if name == REVERSE else name]
        checks = REVERSE_DIGESTS if name == REVERSE else model["artifact_sha256"]
        destination = output / name
        destination.mkdir()
        for filename, expected in {**checks, "profile.json": model["profile_sha256"]}.items():
            source = archive / name / filename
            verify_digest(source, expected)
            copyfile(source, destination / filename)
    return len(models), sum(item["expected_weeks"] for item in models.values())


def omit_sample_dates(value):
    if isinstance(value, dict):
        return {key: omit_sample_dates(item) for key, item in value.items() if key != "sample_dates"}
    return value


def verify_ablations(folders, output, base_sha):
    if not folders:
        return {}
    expected = {}
    for name, script in ABLATIONS:
        receipt = read_json(EVIDENCE / f"btc_weekly_deepseek_{name}_20261208/completion.json")
        expected[receipt["stage"]] = name, script, receipt

    variants = run_path(str(CODE / ABLATIONS[-1][1]))
    ablation = variants["ablation"]
    engine = variants["llm"]
    base = read_json(output / "base.json")
    original = output / DEEPSEEK
    profile = {**engine.runtime.PROFILE_DEFAULTS, **read_json(original / "profile.json")}
    original_calls = ablation["archived_calls"](original)
    jobs, _ = ablation["prepare_jobs"](base, profile, original_calls)
    clean_request = variants["clean"]["clean_request"]
    transform = {"no_examples": lambda request: request, "clean_prompt": clean_request,
                 "required_integer": lambda request: variants["integer_request"](clean_request(request))}
    reports = {}
    for folder in folders:
        summary = read_json(folder / "summary.json")
        name, script, receipt = expected[summary["stage"]]
        if name in reports:
            raise ValueError(f"Duplicate archived ablation stage: {name}")
        if summary["base_sha256"] != base_sha or any(receipt.get(key) != value for key, value in omit_sample_dates(summary).items()):
            raise ValueError(f"Archived ablation disagrees with its curated receipt: {name}")
        verify_digest(CODE / script, receipt["code_sha256"])
        verify_digest(original / "profile.json", receipt["profile_sha256"])
        verify_digest(folder / "calls.jsonl", receipt["calls_sha256"])
        verify_digest(folder / "runtime.json", receipt["runtime_sha256"])
        calls = ablation["archived_calls"](folder)
        if set(calls) != {week for week, _ in jobs}:
            raise ValueError(f"Wrong set of evaluation weeks in {name}")
        for week, empty_request in jobs:
            row = calls[week]
            request = transform[name](empty_request)
            raw = row["response_body"].encode("utf-8")
            if (row["request_json"].encode("ascii") != request or row["request_sha256"] != sha256(request).hexdigest()
                    or row["response_sha256"] != sha256(raw).hexdigest()):
                raise ValueError(f"Request or reply differs on {week} in {name}")
            parsed = engine.classify(engine.runtime.decode_response(raw, profile))
            if any(row[field] != parsed[field] for field in ("status", "prediction", "prediction_bps")):
                raise ValueError(f"Normalized reply differs on {week} in {name}")
        counts = dict(Counter(row["status"] for row in calls.values()))
        if counts != receipt["status_counts"]:
            raise ValueError(f"Response counts differ in {name}")
        reports[name] = {"evaluated_weeks": len(calls), "response_counts": counts,
                         "calls_sha256": receipt["calls_sha256"]}
    return reports


def verify(args):
    receipt = read_json(EVIDENCE / "btc_weekly_development_20261208/completion.json")
    artifact_digests = receipt["local_artifact_sha256"]
    output = args.output.resolve()
    archive = args.run_dir.resolve(strict=True)
    read_roots = [archive, args.processed_dir.resolve(strict=True), *(path.resolve(strict=True) for path in args.ablation_dir)]
    if any(output == source or source in output.parents for source in read_roots):
        raise ValueError("Use a new or empty output directory outside archived inputs")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("Use a new or empty output directory")
    for filename, expected in receipt["code_sha256"].items():
        verify_digest(CODE / filename, expected)
    for filename, expected in artifact_digests.items():
        verify_digest(archive / filename, expected)

    scope = receipt["scope"]
    weekly = output / "weekly.csv"
    source_summary = output / "data_summary.json"
    run("216_build_btc_weekly_dataset.py", "--processed-dir", args.processed_dir,
        "--start-date", scope["data_start_utc"], "--end-date", scope["data_end_utc"],
        "--output", weekly, "--summary", source_summary)
    verify_digest(weekly, artifact_digests["weekly.csv"])
    sources = read_json(source_summary)["sources"]
    if [{**item, "path": Path(item["path"]).name} for item in sources] != receipt["source_processed_months"]:
        raise ValueError("Processed monthly source checksums differ from the curated receipt")

    run(BENCHMARK, "prepare", "--weekly-csv", weekly, "--run-dir", output,
        "--protocol", PROTOCOL, "--kernel-path", KERNEL)
    base_sha = artifact_digests["base.json"]
    verify_digest(output / "base.json", base_sha)
    models, replies = stage_ledgers(archive, output, receipt)
    run(BENCHMARK, "score", "--run-dir", output)
    run("219_audit_btc_weekly_benchmark.py", "--run-dir", output)
    for filename in ("summary.json", "metrics.csv", "independent_audit.json"):
        verify_digest(output / filename, artifact_digests[filename])

    audit = read_json(output / "independent_audit.json")
    result = {
        "mode": "archive_replay_verification_without_fresh_inference",
        "source_months_verified": len(sources),
        "weekly_rows": receipt["data"]["weekly_rows"],
        "weekly_cutoffs_independently_verified": audit["independently_verified_availability_rows"],
        "scorecards_independently_verified": audit["independently_verified_rmse_and_mae"],
        "archived_forecast_models": models,
        "archived_main_forecast_records": replies,
        "archived_order_diagnostic_records": receipt["llm_forecasts_valid_order_diagnostic"],
        "artifact_sha256": artifact_digests,
        "ablations": verify_ablations(args.ablation_dir, output, base_sha),
        "fresh_inference_calls": 0,
        "formal_holdout_opened": False,
    }
    encoded = json.dumps(result, indent=2, sort_keys=True) + "\n"
    (output / "verification.json").write_text(encoded, encoding="utf-8")
    print(encoded, end="")


def main():
    parser = argparse.ArgumentParser(description="Verify the archived first-draft BTC weekly artifacts offline")
    parser.add_argument("--processed-dir", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ablation-dir", type=Path, action="append", default=[])
    args = parser.parse_args()
    try:
        verify(args)
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
