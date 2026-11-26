"""AI-assisted BTC data checks for student review; no model or backtest.

Input: the local Binance Vision spot BTCUSDT UTC daily-bar CSV from step 01.
Keep Binance attribution and its applicable dataset terms with derived files.
Only whitespace, equivalent numeric/time formats, order and exact duplicates
are cleaned. Missing observations and suspicious prices are never filled.
"""

import calendar
import csv
import hashlib
import io
import json
import math
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parent
MONTH = "2026-10"
STEM = f"BTCUSDT-1d-{MONTH}"
INPUT = ROOT / "data" / "processed" / f"{STEM}.csv"
OUTPUT = ROOT / "data" / "clean" / f"{STEM}.csv"
REPORT = ROOT / "reports" / "quality" / f"{STEM}-quality.json"
ISSUES = REPORT.with_name(f"{STEM}-issues.csv")
RULE_VERSION = "btc-daily-quality-v1.1-calendar-range"
COLS = ["date", "symbol", "exchange", "open_time_utc", "bar_end_exclusive_utc",
        "open", "high", "low", "close", "volume_btc", "quote_volume_usdt", "trade_count"]
NUMERIC = COLS[5:]
ISSUE_COLS = ["severity", "rule", "date", "source_line", "detail"]
# Screening thresholds, NOT proven errors, trading rules or sample-fitted cutoffs.
LIMITS = {"absolute_return": "0.15", "range_over_open": "0.25",
          "volume_multiple": "5", "past_volume_days": 7,
          "quote_tolerance_usdt": "0.01", "quote_relative_tolerance": "0.000001"}


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def check_rows(rows, month=MONTH, now=None, start_date=None, end_date=None):
    """Return normalized rows, issues and counts. No files are changed here."""
    now = now or datetime.now(timezone.utc)
    if start_date is None and end_date is None:
        year, number = map(int, month.split("-"))
        first, last = date(year, number, 1), date(year, number, calendar.monthrange(year, number)[1])
    elif start_date is not None and end_date is not None:
        first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    else:
        raise ValueError("Provide both start_date and end_date, or neither")
    if first > last:
        raise ValueError("Start date must not be after end date")
    expected = {(first + timedelta(days=i)).isoformat()
                for i in range((last - first).days + 1)}
    issues, cleaned, seen, seen_dates, observed = [], [], {}, {}, set()
    duplicates = whitespace = 0

    def note(severity, rule, day="", line="", detail=""):
        issues.append(dict(zip(ISSUE_COLS, [severity, rule, day, line, detail])))

    for line, raw in enumerate(rows, start=2):  # CSV line 1 is the header.
        if set(raw) != set(COLS) or any(not isinstance(raw[c], str) for c in COLS):
            note("ERROR", "row_shape", line=line, detail="Wrong field count or missing cell")
            continue
        r = {c: raw[c].strip() for c in COLS}
        whitespace += sum(raw[c] != r[c] for c in COLS)
        day = r["date"]
        try:
            d = date.fromisoformat(day)
            if d.isoformat() != day:
                raise ValueError("date must be YYYY-MM-DD")
            observed.add(day)
            for c in NUMERIC:
                r[c] = Decimal(r[c])
                if not r[c].is_finite() or not math.isfinite(float(r[c])):
                    raise ValueError(f"non-finite number in {c}")
            for c in ["open_time_utc", "bar_end_exclusive_utc"]:
                t = datetime.fromisoformat(r[c])
                if t.tzinfo is None or t.utcoffset() != timedelta(0):
                    raise ValueError(f"{c} must explicitly use UTC")
                r[c] = t.isoformat()
        except (ValueError, ArithmeticError, OverflowError) as error:
            note("ERROR", "invalid_or_missing_value", day, line, str(error))
            continue

        # Compare ALL source fields. Decimal equality avoids float-rounding deduplication.
        key = tuple(r[c] for c in COLS)
        if key in seen:
            duplicates += 1
            note("INFO", "identical_duplicate_removed", day, line,
                 f"Same normalized values as source line {seen[key]}")
            continue
        seen[key] = line
        if day in seen_dates:
            note("ERROR", "conflicting_date", day, line,
                 f"Different values for the same day; compare line {seen_dates[day]}")
        seen_dates[day] = line
        cleaned.append(r)

        if r["symbol"] != "BTCUSDT" or r["exchange"] != "Binance":
            note("ERROR", "wrong_market", day, line, "Expected Binance spot BTCUSDT")
        if day not in expected:
            note("ERROR", "outside_requested_period", day, line, f"{first} through {last}")
        start = datetime.combine(d, datetime.min.time(), timezone.utc)
        end = start + timedelta(days=1)
        if r["open_time_utc"] != start.isoformat() or r["bar_end_exclusive_utc"] != end.isoformat():
            note("ERROR", "invalid_bar_boundaries", day, line, "Expected midnight-to-midnight UTC")
        if end > now:
            note("ERROR", "unfinished_bar", day, line, "UTC day has not ended")
        o, h, low, close, volume, quote, trades = (r[c] for c in NUMERIC)
        if min(o, h, low, close) <= 0 or not (low <= min(o, close) <= max(o, close) <= h):
            note("ERROR", "invalid_ohlc", day, line, "Positive prices and low <= open/close <= high required")
        if min(volume, quote, trades) < 0 or trades != trades.to_integral_value():
            note("ERROR", "invalid_volume_or_count", day, line, "Volumes >= 0; trade_count is a nonnegative integer")
        if volume == 0 or quote == 0 or trades == 0:
            note("WARNING", "zero_activity_field", day, line, "Retained; check source and units")
        if h == low:
            note("WARNING", "flat_bar", day, line, "Retained; all prices should match")
        if volume > 0 and min(low, h) > 0:
            tolerance = max(Decimal(LIMITS["quote_tolerance_usdt"]),
                            abs(quote) * Decimal(LIMITS["quote_relative_tolerance"]))
            if not low * volume - tolerance <= quote <= h * volume + tolerance:
                note("WARNING", "quote_base_consistency", day, line,
                     "Quote volume outside [low*BTC volume, high*BTC volume] plus tolerance; retained for review")

    missing = sorted(expected - observed)
    for day in missing:
        note("ERROR", "missing_day", day, detail="Not filled; obtain the missing observation")
    cleaned.sort(key=lambda row: row["date"])
    unavailable_volume_baseline = 0
    # Return/volume screens require a valid, unique, continuous calendar first.
    if not any(item["severity"] == "ERROR" for item in issues):
        for i, r in enumerate(cleaned):
            day, line = r["date"], seen_dates[r["date"]]
            oc = r["close"] / r["open"] - 1
            cc = r["close"] / cleaned[i - 1]["close"] - 1 if i else None
            if abs(oc) >= Decimal(LIMITS["absolute_return"]) or (cc is not None and abs(cc) >= Decimal(LIMITS["absolute_return"])):
                note("WARNING", "large_return", day, line, "Absolute OC or CC return >= 15%; retained")
            if (r["high"] - r["low"]) / r["open"] >= Decimal(LIMITS["range_over_open"]):
                note("WARNING", "wide_range", day, line, "(High-low)/open >= 25%; retained")
            n = LIMITS["past_volume_days"]
            baseline = median(x["volume_btc"] for x in cleaned[i-n:i]) if i >= n else None
            if baseline is None or baseline <= 0:
                unavailable_volume_baseline += 1
            elif r["volume_btc"] / baseline >= Decimal(LIMITS["volume_multiple"]):
                note("WARNING", "volume_spike", day, line, "Volume >= 5x median of previous 7 days; retained")

    counts = Counter(item["severity"] for item in issues)
    status = "BLOCKED" if counts["ERROR"] else "PASS_WITH_FLAGS" if counts["WARNING"] else "PASS"
    summary = {"status": status, "input_rows": len(rows), "expected_days": len(expected),
               "missing_dates": missing, "identical_duplicates_removed": duplicates,
               "whitespace_cells_trimmed": whitespace,
               "output_rows": len(cleaned) if status != "BLOCKED" else 0,
               "error_issues": counts["ERROR"], "warning_issues": counts["WARNING"],
               "issue_counts_by_rule": dict(Counter(x["rule"] for x in issues)),
               "volume_baseline_unavailable_days": unavailable_volume_baseline,
               "extreme_value_screens_run": status != "BLOCKED"}
    return cleaned, issues, summary


def main():
    report = {"status": "RUNNING", "rule_version": RULE_VERSION, "month": MONTH,
              "checked_at_utc": datetime.now(timezone.utc).isoformat(), "thresholds": LIMITS,
              "source": str(INPUT), "clean_file": str(OUTPUT),
              "attribution": "Binance Vision; retain applicable dataset terms",
              "limitations": "Structural checks and heuristic flags only; no cross-exchange verification or trading results."}
    write_json(REPORT, report)  # Invalidate any previous PASS before reading input.
    try:
        source_bytes = INPUT.read_bytes()
        report["source_sha256"] = hashlib.sha256(source_bytes).hexdigest()
        reader = csv.DictReader(io.StringIO(source_bytes.decode("utf-8-sig")))
        if reader.fieldnames != COLS:
            raise ValueError("Unexpected header/order; use the processed CSV from step 01")
        cleaned, issues, summary = check_rows(list(reader))
        report.update(summary)
        with ISSUES.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=ISSUE_COLS)
            writer.writeheader()
            writer.writerows(issues)
        if report["status"] != "BLOCKED":
            OUTPUT.parent.mkdir(parents=True, exist_ok=True)
            temporary = OUTPUT.with_suffix(".csv.tmp")
            with temporary.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=COLS)
                writer.writeheader()
                writer.writerows(cleaned)
            temporary.replace(OUTPUT)
            report["clean_sha256"] = sha256(OUTPUT)
        write_json(REPORT, report)
    except Exception as error:
        report.update(status="BLOCKED", output_rows=0, failure=str(error),
                      error_issues=1, warning_issues=0, issue_counts_by_rule={"run_failure": 1})
        with ISSUES.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=ISSUE_COLS)
            writer.writeheader()
            writer.writerow(dict(zip(ISSUE_COLS, ["ERROR", "run_failure", "", "", str(error)])))
        write_json(REPORT, report)
        raise SystemExit(f"BLOCKED: {error}\nSee: {REPORT}")

    for name in ["status", "input_rows", "expected_days", "identical_duplicates_removed",
                 "output_rows", "error_issues", "warning_issues", "volume_baseline_unavailable_days"]:
        print(f"{name}: {report[name]}")
    print(f"missing_days: {len(report['missing_dates'])}")
    print(f"Report: {REPORT}\nIssues: {ISSUES}")
    if report["status"] == "BLOCKED":
        raise SystemExit("No current clean file approved. Any older clean file must not be used.")
    print(f"Clean data: {OUTPUT}")
    print("Flags, if any, are retained for review. No price/volume filling or outlier deletion.")
    print("Passed declared checks only. Not proof of source accuracy or strategy performance.")


if __name__ == "__main__":
    main()
