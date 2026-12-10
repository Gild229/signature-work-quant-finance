"""Download and validate monthly Binance BTCUSDT daily development data.

AI-assisted code for student review. Data attribution: Binance Vision.
Terms: https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md
License: https://creativecommons.org/licenses/by-nc-sa/4.0/
This is historical data ingestion, not a strategy-return or prospective result.
"""

import argparse
import calendar
import csv
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FIRST_DEVELOPMENT_MONTH = "2018-01"
LAST_DEVELOPMENT_MONTH = "2024-12"
DEFAULT_WORK_DIR = ROOT.parent / "work" / "btc_weekly_development_data"


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def month_range(start, end):
    """Return inclusive, ordered YYYY-MM values; reject unfinished UTC months."""
    for value in (start, end):
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
            raise ValueError(f"Expected YYYY-MM, received {value!r}")
        datetime.strptime(value, "%Y-%m")
    if start > end:
        raise ValueError("Start month must not follow end month")
    if start < FIRST_DEVELOPMENT_MONTH or end > LAST_DEVELOPMENT_MONTH:
        raise ValueError(f"Only development months {FIRST_DEVELOPMENT_MONTH} through {LAST_DEVELOPMENT_MONTH} are allowed")
    if end >= datetime.now(timezone.utc).strftime("%Y-%m"):
        raise ValueError("Only completed UTC months may be downloaded")
    year, month = map(int, start.split("-"))
    months = []
    while f"{year:04d}-{month:02d}" <= end:
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def digest(content):
    return hashlib.sha256(content).hexdigest()


def download_month(month, work_dir, ingestion):
    """Validate cached/downloaded bytes before preserving monthly artifacts."""
    name = f"BTCUSDT-1d-{month}"
    url = f"https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1d/{name}.zip"
    raw = work_dir / "data" / "raw" / "binance"
    paths = {
        "archive": raw / (name + ".zip"),
        "checksum": raw / (name + ".zip.CHECKSUM"),
        "source_csv": raw / (name + ".csv"),
        "processed": work_dir / "data" / "processed" / (name + ".csv"),
    }
    fetched = []
    contents = {}
    archive_downloaded_at = None
    for kind, suffix in (("checksum", ".CHECKSUM"), ("archive", "")):
        if paths[kind].exists():
            contents[kind] = paths[kind].read_bytes()
        else:
            contents[kind] = ingestion.fetch(url + suffix)
            fetched.append(kind)
            if kind == "archive":
                archive_downloaded_at = now_utc()
    parts = contents["checksum"].decode("utf-8").strip().split()
    if (len(parts) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0])
            or parts[1].lstrip("*") != name + ".zip"):
        raise ValueError("Checksum must name this archive and provide a SHA-256 digest")
    if digest(contents["archive"]) != parts[0].lower():
        raise ValueError("Archive does not match the publisher's SHA-256")
    with zipfile.ZipFile(io.BytesIO(contents["archive"])) as archive:
        if archive.namelist() != [name + ".csv"]:
            raise ValueError("ZIP must contain exactly the requested monthly CSV")
        contents["source_csv"] = archive.read(name + ".csv")
    bars, unit = ingestion.parse_bars(contents["source_csv"].decode("utf-8-sig"), month)
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(bars[0]))
    writer.writeheader()
    writer.writerows(bars)
    contents["processed"] = buffer.getvalue().encode("utf-8")

    manifest = {
        "source_url": url, "sha256": digest(contents["archive"]), "rows": len(bars),
        "first_date": bars[0]["date"], "last_date": bars[-1]["date"],
        "source_timestamp_unit": unit, "bar_timezone": "UTC",
        "zero_volume_rows": sum(float(bar["volume_btc"]) == 0 for bar in bars),
        "checked_at_utc": now_utc(), "retrieval": "downloaded" if fetched else "cached",
        "downloaded_files_this_check": fetched, "terms_url": ingestion.TERMS,
        "attribution": "Binance Vision", "license": "CC BY-NC-SA 4.0 and dataset terms",
        "use": "historical development data; no model or strategy-return result",
        "code_assistance": "AI-assisted; student review pending",
    }
    if archive_downloaded_at is not None:
        manifest["downloaded_at_utc"] = archive_downloaded_at
    manifest_path = raw / (name + ".manifest.json")
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        for key in ("source_url", "sha256", "rows", "first_date", "last_date", "source_timestamp_unit"):
            if previous.get(key) != manifest[key]:
                raise ValueError(f"Existing monthly manifest disagrees: {key}")
    for kind, path in paths.items():
        if path.exists() and path.read_bytes() != contents[kind]:
            raise ValueError(f"Existing file differs; inspect before replacing: {path}")
    for kind, path in paths.items():
        ingestion.save_unchanged(path, contents[kind])
    if not manifest_path.exists():
        ingestion.save_unchanged(manifest_path, (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
    record = {
        "month": month, "rows": len(bars), "timestamp_unit": unit, "source_url": url,
        "retrieval": "downloaded" if fetched else "cached",
    }
    for kind, path in paths.items():
        record[kind + "_file"] = path.relative_to(work_dir).as_posix()
        record[kind + "_sha256"] = digest(contents[kind])
    return record


def save_batch(path, batch):
    """Atomically update the mutable progress manifest, never monthly manifests."""
    batch["checked_at_utc"] = now_utc()
    batch["completed_months"] = len(batch["months"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
        handle.write(json.dumps(batch, indent=2) + "\n")
        temporary = Path(handle.name)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-month", default=FIRST_DEVELOPMENT_MONTH)
    parser.add_argument("--end-month", default=LAST_DEVELOPMENT_MONTH)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    args = parser.parse_args(argv)
    try:
        months = month_range(args.start_month, args.end_month)
    except ValueError as error:
        parser.error(str(error))
    spec = importlib.util.spec_from_file_location("btc_month_ingestion", ROOT / "01_download_btc.py")
    ingestion = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ingestion)
    work_dir = args.work_dir.expanduser().resolve()
    expected_days = sum(calendar.monthrange(*map(int, month.split("-")))[1] for month in months)
    path = work_dir / "reports" / "quality" / f"BTCUSDT-1d-{args.start_month}_{args.end_month}-download.json"
    batch = {
        "status": "RUNNING", "start_month": args.start_month, "end_month": args.end_month,
        "expected_months": len(months), "expected_days": expected_days,
        "completed_months": 0, "verified_months_this_run": 0, "months": [],
        "terms_url": ingestion.TERMS, "attribution": "Binance Vision",
        "license_url": "https://creativecommons.org/licenses/by-nc-sa/4.0/",
        "use": "historical development data; no strategy-return or prospective result",
    }
    if path.exists():
        previous = json.loads(path.read_text(encoding="utf-8"))
        for key in ("start_month", "end_month", "expected_months"):
            if previous.get(key) != batch[key]:
                raise ValueError(f"Existing batch manifest disagrees: {key}")
        records = previous.get("months", [])
        if [record["month"] for record in records] != months[:len(records)]:
            raise ValueError("Existing batch records are not a chronological prefix")
        batch["months"] = records
    save_batch(path, batch)
    for index, month in enumerate(months):
        try:
            record = download_month(month, work_dir, ingestion)
            if index < len(batch["months"]):
                old = batch["months"][index]
                if {k: v for k, v in old.items() if k != "retrieval"} != {
                        k: v for k, v in record.items() if k != "retrieval"}:
                    raise ValueError("Previously recorded monthly data or hashes differ")
                batch["months"][index] = record
            else:
                batch["months"].append(record)
            batch["verified_months_this_run"] = index + 1
            save_batch(path, batch)
            print(f"[{index + 1:03d}/{len(months):03d}] {month} | {record['retrieval']} | {record['rows']} rows", flush=True)
        except Exception as error:
            batch.update(status="FAILED", failed_month=month, error=f"{type(error).__name__}: {error}")
            save_batch(path, batch)
            print(f"FAILED at {month}: {error}\nRerun after resolving the cause; no month was skipped.", file=sys.stderr)
            return 1
    batch["status"] = "COMPLETE"
    batch["total_rows"] = sum(record["rows"] for record in batch["months"])
    save_batch(path, batch)
    print(f"COMPLETE: {len(months)} verified months; {batch['total_rows']} rows (expected {expected_days}).")
    print("Historical development data only. No strategy-return or prospective evaluation result.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
