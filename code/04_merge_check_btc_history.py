"""Merge the verified monthly snapshot, then check a continuous UTC calendar.

AI-assisted teaching code: student review required. No model or strategy run.
Retain Binance Vision attribution and the applicable dataset terms.
"""
import argparse
import calendar
import csv
import hashlib
import importlib.util
import io
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def save_csv(path, columns, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-month", default="2018-01")
    parser.add_argument("--end-month", default="2026-10")
    args = parser.parse_args()
    download = load_script("btc_history_download", "03_download_btc_history.py")
    qa = load_script("btc_daily_quality", "01b_check_clean_btc.py")
    months = download.month_range(args.start_month, args.end_month)
    first = date.fromisoformat(months[0] + "-01")
    y, m = map(int, months[-1].split("-"))
    last = date(y, m, calendar.monthrange(y, m)[1])
    stem = f"BTCUSDT-1d-{args.start_month}_{args.end_month}"
    batch_path = ROOT / "reports" / "quality" / f"{stem}-download.json"
    report_path = batch_path.with_name(f"{stem}-quality.json")
    issues_path = batch_path.with_name(f"{stem}-issues.csv")
    yearly_path = batch_path.with_name(f"{stem}-yearly.csv")
    merged_path = ROOT / "data" / "processed" / f"{stem}-merged.csv"
    clean_path = ROOT / "data" / "clean" / f"{stem}.csv"
    issue_columns = qa.ISSUE_COLS + ["source_file", "source_file_line"]
    report = {"status": "RUNNING", "checked_at_utc": datetime.now(timezone.utc).isoformat(),
              "first_expected_date": str(first), "last_expected_date": str(last),
              "rule_version": qa.RULE_VERSION, "thresholds": qa.LIMITS,
              "batch_manifest": str(batch_path), "merged_file": str(merged_path),
              "clean_file": str(clean_path), "issues_file": str(issues_path),
              "attribution": "Binance Vision spot BTCUSDT, daily UTC bars; prices in USDT",
              "terms_url": "https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md",
              "research_boundary": "Historical acquisition/QA only; no frozen split, model, backtest or prospective result."}
    qa.write_json(report_path, report)  # Invalidate any previous success for this range.
    try:
        manifest_bytes = batch_path.read_bytes()
        manifest = json.loads(manifest_bytes)
        if (manifest.get("status") != "COMPLETE"
                or manifest.get("start_month") != args.start_month
                or manifest.get("end_month") != args.end_month
                or manifest.get("expected_months") != len(months)
                or manifest.get("completed_months") != len(months)
                or [r["month"] for r in manifest.get("months", [])] != months):
            raise ValueError("Download batch is incomplete or has a different range; run step 03 first")
        report["batch_manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        rows, provenance = [], {}
        # Read the exact monthly files listed in this batch, never a loose wildcard.
        for record in manifest["months"]:
            for file_field, hash_field in [
                ("archive_file", "archive_sha256"), ("checksum_file", "checksum_sha256"),
                ("source_csv_file", "source_csv_sha256"), ("processed_file", "processed_sha256")]:
                path = ROOT / record[file_field]
                if qa.sha256(path) != record[hash_field]:
                    raise ValueError(f"File changed since download verification: {path}")
            path = ROOT / record["processed_file"]
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != record["processed_sha256"]:
                raise ValueError(f"Monthly input changed while reading: {path}")
            reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
            if reader.fieldnames != qa.COLS:
                raise ValueError(f"Unexpected monthly header: {path}")
            count = 0
            for row in reader:
                provenance[len(rows) + 2] = (record["processed_file"], reader.line_num)
                rows.append(row)
                count += 1
            if count != record["rows"]:
                raise ValueError(f"Monthly row count differs from manifest: {path}")

        cleaned, issues, summary = qa.check_rows(rows, start_date=str(first), end_date=str(last))
        report.update(summary)
        report["months_verified"] = len(months)
        report["source_timestamp_units"] = dict(Counter(r["timestamp_unit"] for r in manifest["months"]))
        report["quality_code_sha256"] = qa.sha256(ROOT / "01b_check_clean_btc.py")
        for issue in issues:
            source_file, source_line = provenance.get(issue["source_line"], ("", ""))
            issue.update(source_file=source_file, source_file_line=source_line)
        save_csv(issues_path, issue_columns, issues)
        save_csv(merged_path, qa.COLS, rows)
        report["merged_sha256"] = qa.sha256(merged_path)

        # Calendar coverage only: no return or strategy-performance reporting here.
        yearly = []
        expected_dates = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        for year in sorted({d.year for d in expected_dates}):
            prefix = str(year)
            observed = [r for r in cleaned if r["date"].startswith(prefix)]
            subset = [i for i in issues if i["date"].startswith(prefix)]
            yearly.append({"year": year, "expected_days": sum(d.year == year for d in expected_dates),
                           "observed_rows_after_dedup": len(observed),
                           "unique_dates": len({r["date"] for r in observed}),
                           "missing_days": sum(d.startswith(prefix) for d in report["missing_dates"]),
                           "warning_days": len({i["date"] for i in subset if i["severity"] == "WARNING"}),
                           "warning_issues": sum(i["severity"] == "WARNING" for i in subset),
                           "error_issues": sum(i["severity"] == "ERROR" for i in subset)})
        save_csv(yearly_path, list(yearly[0]), yearly)
        report["yearly_file"] = str(yearly_path)
        report["yearly_sha256"] = qa.sha256(yearly_path)
        if report["status"] != "BLOCKED":
            save_csv(clean_path, qa.COLS, cleaned)
            report["clean_sha256"] = qa.sha256(clean_path)
        qa.write_json(report_path, report)
    except Exception as error:
        report.update(status="BLOCKED", output_rows=0, failure=str(error),
                      error_issues=1, warning_issues=0, issue_counts_by_rule={"run_failure": 1})
        save_csv(issues_path, issue_columns, [{"severity": "ERROR", "rule": "run_failure",
                                             "detail": str(error)}])
        qa.write_json(report_path, report)
        raise SystemExit(f"BLOCKED: {error}\nSee: {report_path}")

    for key in ["status", "months_verified", "expected_days", "input_rows",
                "identical_duplicates_removed", "output_rows", "error_issues", "warning_issues",
                "volume_baseline_unavailable_days"]:
        print(f"{key}: {report[key]}")
    print(f"missing_days: {len(report['missing_dates'])}")
    print(f"Date range: {first} through {last} (UTC)")
    print(f"Issues: {issues_path}\nYearly coverage: {yearly_path}\nQuality report: {report_path}")
    if report["status"] == "BLOCKED":
        raise SystemExit("No current clean history approved; do not use an older output.")
    print(f"Clean history: {clean_path}")
    print("Warnings are retained for source review. No gaps filled; no extreme prices deleted.")
    print("Historical data preparation only; no model or strategy-performance result.")


if __name__ == "__main__":
    main()
