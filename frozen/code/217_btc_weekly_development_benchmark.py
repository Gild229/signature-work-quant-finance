# Prepare, run, and score the weekly BTCUSDT development benchmark.
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import btc_weekly_baselines as baselines
import btc_weekly_llm as llm
import btc_weekly_scoring as scoring


def digest(path):
    return llm.runtime.baseline.digest_path(path)


def prepare(args):
    config = json.loads(args.protocol.read_bytes())
    with args.weekly_csv.open(newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    if not rows or any(row["label_available_after_utc"][:10] > config["reserved_start_utc"] for row in rows):
        raise ValueError("Input week labels must lie entirely before the reserved calendar interval")
    base = baselines.forecast(
        rows, config["first_validation_week"], config["last_validation_week"],
        args.kernel_path, config["kalman_process_to_observation_ratio_per_week"],
    )
    base["weekly_input_sha256"] = digest(args.weekly_csv)
    base["protocol"] = config
    base["protocol_sha256"] = digest(args.protocol)
    base["code_sha256"] = {path.name: digest(path) for path in (
        Path(__file__), Path(baselines.__file__), Path(llm.__file__), Path(scoring.__file__),
    )}
    llm.write_json(args.run_dir / "base.json", base)
    print(f"Weekly training: {len(base['training_rows'])}; validation: {len(base['validation_rows'])}", flush=True)


def model(args):
    base_path = args.run_dir / "base.json"
    config = json.loads(base_path.read_bytes())["protocol"]
    if args.model not in config["model_ids"]:
        raise ValueError("This model was not declared by the development protocol")
    if args.reverse_examples and args.model != "deepseek_r1_distill_qwen_1_5b":
        raise ValueError("The declared order diagnostic uses the pinned DeepSeek checkpoint")
    output = args.run_dir / (args.model + ("_reverse_examples" if args.reverse_examples else ""))
    llm.run(base_path, args.model, args.catalog, output, args.assets_dir, args.engine_assets_dir,
            config["example_count"], reverse=args.reverse_examples)


def read_results(directory, base, base_hash, expected_id, reverse=False):
    method = json.loads((directory / "method.json").read_bytes())
    if method["base_sha256"] != base_hash or method["model_id"] != expected_id or method["reverse_examples"] != reverse:
        raise ValueError(f"{directory.name} does not bind the expected weekly inputs")
    indices, demos = llm.model_input(base, base["protocol"]["example_count"], reverse)
    demo_bps = [example["return_bps"] for example in demos]
    if method["training_example_indices"] != indices or method["training_example_bps"] != demo_bps:
        raise ValueError("Recorded examples do not match the declared training rows")
    profile = {**llm.runtime.PROFILE_DEFAULTS, **json.loads((directory / "profile.json").read_bytes())}
    if digest(directory / "profile.json") != method["profile_sha256"]:
        raise ValueError("The original model profile no longer matches its checksum")
    results = json.loads((directory / "predictions.json").read_bytes())
    verified = {}
    expected = {row["target_week_start_utc"]: row["features"] for row in base["validation_rows"]}
    with (directory / "calls.jsonl").open() as stream:
        for line in stream:
            record = json.loads(line)
            week = record["target_week_start_utc"]
            if week not in expected or week in verified:
                raise ValueError("Unexpected or duplicate validation week in model ledger")
            request = llm.payload(profile, expected[week], demos)
            if record["request_json"].encode("ascii") != request or sha256(request).hexdigest() != record["request_sha256"]:
                raise ValueError("Recorded prompt differs from the common inputs")
            if record["status"] in ("ok", "abstained"):
                raw = record["response_body"].encode("utf-8")
                if sha256(raw).hexdigest() != record["response_sha256"]:
                    raise ValueError("Recorded model reply fails checksum verification")
                decoded = llm.classify(llm.runtime.decode_response(raw, profile))
                if any(decoded[key] != record[key] for key in ("status", "prediction", "prediction_bps")):
                    raise ValueError("Saved prediction differs from the original model response")
            verified[week] = {key: record.get(key) for key in ("status", "prediction", "prediction_bps")}
    if verified != results or set(verified) != set(expected):
        raise ValueError("The ledger and prediction export do not cover identical weeks")
    return verified, demo_bps


def score(args):
    base_path = args.run_dir / "base.json"
    base = json.loads(base_path.read_bytes())
    base_hash = digest(base_path)
    config = base["protocol"]
    results = {}
    incomplete = {}
    for name in config["model_ids"]:
        directory = args.run_dir / name
        if (directory / "predictions.json").is_file():
            results[name] = read_results(directory, base, base_hash, name)
        else:
            incomplete[name] = "run_failed" if (directory / "failure.json").exists() else "not_completed"
    summary = scoring.summarize(base["validation_rows"], results, config["development_interval"])
    summary["base_sha256"] = base_hash
    summary["incomplete_models"] = incomplete
    summary["all_declared_models_completed"] = not incomplete
    diagnostic = args.run_dir / "deepseek_r1_distill_qwen_1_5b_reverse_examples"
    name = "deepseek_r1_distill_qwen_1_5b"
    if (diagnostic / "predictions.json").is_file() and name in results:
        reordered, reversed_demos = read_results(diagnostic, base, base_hash, name, reverse=True)
        original, original_demos = results[name]
        paired = [(original[week]["prediction_bps"], item["prediction_bps"]) for week, item in reordered.items()
                  if original[week]["status"] == item["status"] == "ok"]
        summary["deepseek_training_order_diagnostic"] = {
            "common_numeric_weeks": len(paired),
            "changed_numeric_predictions": sum(a != b for a, b in paired),
            "original_last_demo_bp": original_demos[-1],
            "reversed_last_demo_bp": reversed_demos[-1],
            "original_matches_last_demo": sum(a == original_demos[-1] for a, _ in paired),
            "reversed_matches_last_demo": sum(b == reversed_demos[-1] for _, b in paired),
        }
    llm.write_json(args.run_dir / "summary.json", summary)
    with (args.run_dir / "metrics.csv").open("x", newline="", encoding="utf-8") as file:
        keys = ["method", "coverage", "n", "rmse_bp", "mae_bp", "r2_vs_matched_reference"]
        writer = csv.DictWriter(file, fieldnames=keys)
        writer.writeheader()
        for name, values in summary["coverage_and_available_metrics"].items():
            writer.writerow({key: values.get(key) for key in keys[1:]} | {"method": name})
    print(f"Scored completed methods; common validation weeks: {summary['common_weeks']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Offline BTCUSDT weekly development benchmark")
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--weekly-csv", type=Path, required=True)
    prep.add_argument("--protocol", type=Path, default=ROOT / "configs/btc_weekly_development_v1.json")
    prep.add_argument("--kernel-path", type=Path)
    run = sub.add_parser("model")
    run.add_argument("--model", required=True)
    run.add_argument("--reverse-examples", action="store_true")
    run.add_argument("--catalog", type=Path, default=ROOT / "configs/btc_expanded_validation_v1.json")
    run.add_argument("--assets-dir", type=Path, required=True)
    run.add_argument("--engine-assets-dir", type=Path, required=True)
    summary = sub.add_parser("score")
    for action, subcommand in ((prepare, prep), (model, run), (score, summary)):
        subcommand.add_argument("--run-dir", type=Path, required=True)
        subcommand.set_defaults(action=action)
    args = parser.parse_args()
    args.action(args)


if __name__ == "__main__":
    main()
