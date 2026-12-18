# Run and verify the frozen weekly BTCUSDT research benchmark.
import argparse
from hashlib import sha256
import json
from pathlib import Path
from runpy import run_path
from shutil import copytree, ignore_patterns
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parent
CODE = ROOT / "code"
DEVELOPMENT = ROOT / "configs/btc_weekly_development_v1.json"
HOLDOUT = ROOT / "configs/btc_weekly_holdout_protocol_v1.json"
CATALOG = ROOT / "configs/btc_expanded_validation_v1.json"
KERNEL = ROOT / "src/user_kalman_kernel.py"
BENCHMARK = "217_btc_weekly_development_benchmark.py"
DEEPSEEK = "deepseek_r1_distill_qwen_1_5b"

LAYOUT = run_path(str(ROOT / "paths.py"))


def invoke(script, *args):
    subprocess.run([sys.executable, "-I", "-B", str(CODE / script), *map(str, args)],
                   cwd=ROOT, check=True)


def prepare(args):
    run = args.run_dir
    weekly = run / "weekly.csv"
    base = run / "base.json"
    if base.is_file():
        if not weekly.is_file():
            raise ValueError(f"{base} requires its matching weekly.csv")
        return
    if not weekly.is_file():
        run.mkdir(parents=True, exist_ok=True)
        processed = args.processed_dir
        if processed is None:
            market = run / "market"
            invoke("download_history.py", "--work-dir", market)
            processed = market / "data/processed"
        invoke("216_build_btc_weekly_dataset.py", "--processed-dir", processed,
               "--start-date", "2018-01-01", "--end-date", "2024-12-31",
               "--output", weekly, "--summary", run / "data_summary.json")
    invoke(BENCHMARK, "prepare", "--weekly-csv", weekly, "--run-dir", run,
           "--protocol", DEVELOPMENT, "--kernel-path", KERNEL)


def replay(args):
    output = args.run_dir / "paper_results.json"
    if output.exists():
        raise ValueError(f"Output already exists: {output}. Use a new run directory.")
    prepare(args)
    invoke("replay_paper_predictions.py", "--base", args.run_dir / "base.json",
           "--output", output)


def infer(args):
    run = args.run_dir
    profile = json.loads(DEVELOPMENT.read_bytes())
    if (run / profile["model_ids"][0]).exists() or (run / "summary.json").exists():
        raise ValueError("Fresh inference needs a run directory without existing model outputs.")
    prepare(args)
    common = ("--run-dir", run, "--catalog", CATALOG, "--assets-dir", args.assets_dir,
              "--engine-assets-dir", args.engine_assets_dir)
    for method in profile["model_ids"]:
        invoke(BENCHMARK, "model", "--model", method, *common)
    invoke(BENCHMARK, "model", "--model", DEEPSEEK, "--reverse-examples", *common)
    invoke(BENCHMARK, "score", "--run-dir", run)
    invoke("219_audit_btc_weekly_benchmark.py", "--run-dir", run)
    if args.ablations:
        variants = ("--baseline-run", run, "--assets-dir", args.assets_dir,
                    "--engine-assets-dir", args.engine_assets_dir)
        no_examples = run / "ablation_no_examples"
        clean = run / "ablation_clean_prompt"
        invoke("220_replay_btc_weekly_deepseek_no_examples.py", *variants, "--output", no_examples)
        invoke("221_replay_btc_weekly_deepseek_clean_prompt.py", *variants,
               "--previous-no-examples", no_examples, "--output", clean)
        invoke("222_replay_btc_weekly_deepseek_required_integer.py", *variants,
               "--previous-no-examples", no_examples, "--previous-cleaned", clean,
               "--output", run / "ablation_required_integer")


def preflight(_args):
    raw = HOLDOUT.read_bytes()
    original = sha256(raw).hexdigest()
    if original != "d557c12e052ddf99f28a5e8f1e504a709ecf691cb2dbbc71b509c87e7d2ff70b":
        raise ValueError("Frozen protocol SHA-256 mismatch")
    portable = {
        "code/225_verify_btc_weekly_calibration.py": "5ae41fd9bf9abbec7695430bae7decfdc2750d13e781833ba66de194e8627ad9",
        "code/btc_validation_kalman.py": "3f0431dc0cc43cc435d992251295fb3ea5c1e822da0a100369ed19e6d628c168",
        "code/btc_validation_local_agent.py": "18f9d8474c5fb634328be6f91d545a71f37e017f3a931809a30d091bb766a6d9"
    }
    manifest = json.loads(raw)
    manifest["frozen_artifacts"].update(portable)
    verify = run_path(str(CODE / "223_preflight_btc_weekly_holdout.py"))["preflight"]
    with TemporaryDirectory(prefix="btc-pins-") as folder:
        path = Path(folder) / HOLDOUT.name
        path.write_text(json.dumps(manifest), encoding="utf-8")
        receipt = verify(path, ROOT)
    receipt["portable_manifest_sha256"] = receipt["protocol_sha256"]
    receipt["protocol_sha256"] = original
    receipt["repository_relative_artifacts"] = portable
    print(json.dumps(receipt, indent=2))


def split_sensitivity(args):
    invoke("226_btc_weekly_split_sensitivity.py", "--weekly-csv", args.weekly_csv,
           "--output", args.output)


def run_from_frozen_snapshot():
    with TemporaryDirectory(prefix="btc-weekly-") as temporary:
        frozen = Path(temporary) / "frozen"
        copytree(ROOT, frozen, ignore=ignore_patterns("__pycache__", "*.pyc"))
        for name, archived in LAYOUT["ARCHIVE_PATHS"].items():
            target = frozen / archived
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise ValueError(f"Conflicting archive path: {archived}")
            (frozen / name).rename(target)
        for directory in ("code", "src"):
            for path in (frozen / directory).glob("*.py"):
                path.write_bytes(LAYOUT["archived_source"](path.read_bytes()))
        return subprocess.call([sys.executable, "-I", "-B", str(frozen / "run_benchmark.py"), *sys.argv[1:]])


def main():
    parser = argparse.ArgumentParser(description="Reproduce the BTCUSDT weekly research benchmark")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, action, help_text in (
        ("prepare", prepare, "Build weekly inputs and statistical forecasts"),
        ("replay", replay, "Recompute the draft tables from archived numeric forecasts"),
        ("infer", infer, "Run fresh local inference with the pinned checkpoints"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--run-dir", type=Path, required=True)
        command.add_argument("--processed-dir", type=Path)
        command.set_defaults(action=action)
    inference = commands.choices["infer"]
    inference.add_argument("--assets-dir", type=Path, required=True)
    inference.add_argument("--engine-assets-dir", type=Path, required=True)
    inference.add_argument("--ablations", action="store_true")
    commands.add_parser("preflight", help="Verify the locked calendar and file hashes").set_defaults(action=preflight)
    sensitivity = commands.add_parser("split-sensitivity", help="Evaluate the archived chronological splits")
    sensitivity.add_argument("--weekly-csv", type=Path, required=True)
    sensitivity.add_argument("--output", type=Path, required=True)
    sensitivity.set_defaults(action=split_sensitivity)
    args = parser.parse_args()
    for name in ("run_dir", "processed_dir", "assets_dir", "engine_assets_dir", "weekly_csv", "output"):
        path = getattr(args, name, None)
        if path is not None:
            setattr(args, name, path.resolve())
    try:
        args.action(args)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    if (CODE / "preflight.py").is_file():
        raise SystemExit(run_from_frozen_snapshot())
    main()
