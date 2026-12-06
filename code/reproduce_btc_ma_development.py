"""Rebuild and verify the archived BTCUSDT moving-average signal replay."""

import argparse
import csv
import hashlib
import io
import json
import runpy
import shutil
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import HTTPSHandler, build_opener
from zipfile import BadZipFile, ZipFile

import certifi


CODE = Path(__file__).resolve().parent
ROOT = CODE.parent
MANIFEST = ROOT / "configs/btc_ma_development_archives.json"
RECEIPT = ROOT / "evidence/restart_20261009/btc_agent_ma_full_archive_replay_20261203/completion.json"
SOURCE = "https://data.binance.vision/data/spot"
OUTPUT_FILES = {
    "daily_signals.csv", "entry_signals.csv", "exit_signals.csv",
    "holding_periods.csv", "holding_summary.json", "summary.json",
}


def verify_hash(data, expected, description):
    observed = hashlib.sha256(data).hexdigest()
    if observed != expected:
        raise ValueError(f"SHA-256 mismatch for {description}. Expected {expected}, received {observed}.")


def read_source(name, limit, cache, fetch):
    if cache is None:
        return fetch(name, limit)
    with (cache / name).open("rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError(f"Cached source is empty or exceeds the byte limit: {name}")
    return data


def read_pair(group, day_or_month, record, cache, opener, bounded_get):
    name = f"BTCUSDT-1d-{day_or_month}.zip"
    base = f"{SOURCE}/{group}/klines/BTCUSDT/1d/"

    def fetch(filename, limit):
        return bounded_get(opener, base + filename, limit)

    try:
        checksum = read_source(name + ".CHECKSUM", 1024, cache, fetch)
        archive = read_source(name, 32768, cache, fetch)
    except (OSError, ValueError) as error:
        raise ValueError(f"Could not read the pinned {group} source {name}: {error}") from error
    verify_hash(checksum, record["checksum_sha256"], name + ".CHECKSUM")
    verify_hash(archive, record["archive_sha256"], name)
    fields = checksum.decode("ascii").split()
    if len(fields) != 2 or fields[0].lower() != record["archive_sha256"] or fields[1].lstrip("*") != name:
        raise ValueError(f"The publisher checksum does not match {name}")
    return name, archive, checksum


def parse_month(name, raw, month, parse_bars):
    member = name.removesuffix(".zip") + ".csv"
    with ZipFile(io.BytesIO(raw)) as archive:
        if archive.namelist() != [member] or not 0 < archive.getinfo(member).file_size <= 65536:
            raise ValueError(f"Unexpected archive content: {name}")
        bars, _ = parse_bars(archive.read(member).decode("utf-8-sig"), month)
    return bars


def rebuild_inputs(output, manifest, args):
    download = runpy.run_path(str(CODE / "03_download_btc_history.py"))
    quality = runpy.run_path(str(CODE / "01b_check_clean_btc.py"))
    daily = runpy.run_path(str(CODE / "175_collect_btc_daily_november_development_history.py"))
    history = manifest["monthly"]
    extension = manifest["daily"]
    months = download["month_range"](history["start_date"][:7], history["end_date"][:7])
    dates = [day.isoformat() for day in daily["DAYS"]]
    if months != list(history["archives"]) or dates != list(extension["archives"]):
        raise ValueError("The source manifest does not cover the archived calendar")

    opener = None
    if args.download:
        context = ssl.create_default_context(cafile=certifi.where())
        opener = build_opener(HTTPSHandler(context=context), daily["NoRedirect"]())
    bounded_get = daily["bounded_get"]
    parse_bars = download["one"].parse_bars
    parsed_months = []
    for month, record in history["archives"].items():
        name, raw, _ = read_pair("monthly", month, record, args.monthly_cache, opener, bounded_get)
        parsed_months.extend(parse_month(name, raw, month, parse_bars))
    clean_rows, _, quality_report = quality["check_rows"](
        parsed_months, start_date=history["start_date"], end_date=history["end_date"],
    )
    if quality_report["status"] not in {"PASS", "PASS_WITH_FLAGS"}:
        raise ValueError("The rebuilt monthly history did not pass its source quality checks")
    history_path = output / "BTCUSDT-1d-2018-01_2026-10.csv"
    with history_path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=quality["COLS"])
        writer.writeheader()
        writer.writerows(clean_rows)
    verify_hash(history_path.read_bytes(), history["rebuilt_csv_sha256"], history_path.name)

    parsed_days = []
    for day in daily["DAYS"]:
        day_key = day.isoformat()
        name, raw, checksum = read_pair(
            "daily", day_key, extension["archives"][day_key], args.daily_cache, opener, bounded_get,
        )
        parsed_days.append(daily["decode_bar"](raw, checksum, name, day))
    extension_path = output / "daily_extension.csv"
    extension_bytes = daily["csv_bytes"](parsed_days)
    verify_hash(extension_bytes, extension["rebuilt_csv_sha256"], extension_path.name)
    extension_path.write_bytes(extension_bytes)
    return history_path, extension_path, quality_report


def run_stage(script, *arguments):
    command = [sys.executable, "-I", "-B", str(CODE / script), *(str(arg) for arg in arguments)]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    if completed.returncode:
        raise ValueError(f"{script} exited with {completed.returncode}: {completed.stderr.strip()}")
    return completed.stdout


def rebuild_replay(output, history_path, extension_path, receipt):
    study = receipt["policy_replay"]
    factors = output / "factors.csv"
    receipt_path = output / "factor_run.json"
    replay = output / "signals"
    factor_log = run_stage(
        "207_build_btc_agent_ma_composite.py", "--config", ROOT / "configs/btc_agent_ma_composite_v0_1.json",
        "--bars", history_path, extension_path, "--start-date", study["start_date_utc"],
        "--end-date", study["end_date_utc"], "--output", factors,
    )
    receipt_path.write_bytes(factor_log.encode("utf-8"))
    run_stage(
        "208_replay_btc_agent_ma_composite.py", "--policy", ROOT / "configs/btc_agent_ma_composite_policy_v0_1.json",
        "--factors", factors, "--factor-run", receipt_path, "--initial-position", study["initial_signal_position"],
        "--output-dir", replay,
    )
    run_stage("209_summarize_btc_agent_ma_holding_periods.py", "--replay-dir", replay)
    expected_hashes = receipt["outputs_sha256"]
    if expected_hashes.keys() != OUTPUT_FILES:
        raise ValueError("The archived receipt does not pin all six replay files")
    for filename, expected in expected_hashes.items():
        verify_hash((replay / filename).read_bytes(), expected, filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path, help="A new directory for the verified outputs")
    source_mode = parser.add_mutually_exclusive_group(required=True)
    source_mode.add_argument("--download", action="store_true", help="Fetch only the pinned public Binance Vision sources")
    source_mode.add_argument("--monthly-cache", type=Path, help="Directory with the archived monthly ZIPs and checksums")
    parser.add_argument("--daily-cache", type=Path, help="Directory with the archived daily ZIPs and checksums")
    args = parser.parse_args()
    if (args.daily_cache is None) != args.download:
        parser.error("Use both --monthly-cache and --daily-cache, or use --download by itself")
    destination = args.output_dir
    if destination.exists() or destination.is_symlink():
        parser.error(f"Output directory already exists: {destination}")

    try:
        manifest_bytes = MANIFEST.read_bytes()
        manifest = json.loads(manifest_bytes)
        archived = json.loads(RECEIPT.read_bytes())
        with tempfile.TemporaryDirectory(prefix="sw-btc-ma-reproduction-") as workspace:
            root = Path(workspace)
            history, extension, quality = rebuild_inputs(root, manifest, args)
            rebuild_replay(root, history, extension, archived)
            verification = {
                "status": "verified_development_signal_replay",
                "data_attribution": manifest["attribution"],
                "source_specification": manifest["source_specification"],
                "source_terms": manifest["source_terms"],
                "input_mode": "official_public_archive_download" if args.download else "local_original_archives",
                "source_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
                "monthly_quality_status": quality["status"],
                "monthly_quality_warnings": quality["warning_issues"],
                "monthly_rows": quality["output_rows"],
                "daily_extension_rows": len(manifest["daily"]["archives"]),
                "reproduced_signals": archived["policy_replay"]["action_counts"],
                "summary_hashes_matched": len(archived["outputs_sha256"]),
                "fills_simulated": 0,
                "formal_evaluation": False,
            }
            (root / "verification.json").write_text(json.dumps(verification, indent=2) + "\n", encoding="utf-8")
            shutil.copytree(root, destination)
    except (ArithmeticError, BadZipFile, KeyError, OSError, ValueError) as error:
        parser.exit(1, f"Reproduction failed: {error}\n")

    print(f"Verified all six archived signal replay files. Outputs: {destination}")


if __name__ == "__main__":
    main()
