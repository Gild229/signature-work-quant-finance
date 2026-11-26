"""Construct the existing six BTC features over the complete historical calendar.

AI-assisted teaching code for student review; no model fitting or backtest.
Binance Vision attribution and applicable dataset terms remain with the data.
The formulas are reused from 02_make_features.py without resetting each month.
"""
import argparse
import hashlib
import importlib.util
import io
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
DEFINITIONS = {
    "return_oc": "C_t / O_t - 1",
    "range_pct": "(H_t - L_t) / O_t",
    "close_location": "(2*C_t - H_t - L_t)/(H_t-L_t); 0 for an observed flat bar",
    "momentum_3d": "C_t / C_(t-3) - 1",
    "volatility_5d": "Sample standard deviation (ddof=1) of five daily close-to-close returns ending at t; not annualized",
    "volume_surprise_5d": "V_t / mean(V_(t-5),...,V_(t-1)) - 1; positive denominator required",
}


def load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def write_table(path, table):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    table.to_csv(temporary, index=True, na_rep="", date_format="%Y-%m-%dT%H:%M:%S%z")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-month", default="2018-01")
    parser.add_argument("--end-month", default="2026-10")
    args = parser.parse_args()
    download = load_script("btc_month_range", "03_download_btc_history.py")
    engine = load_script("btc_feature_engine", "02_make_features.py")
    months = download.month_range(args.start_month, args.end_month)
    first = pd.Timestamp(months[0] + "-01", tz="UTC")
    last = pd.Timestamp(months[-1] + "-01", tz="UTC") + pd.offsets.MonthEnd(0)
    calendar = pd.date_range(first, last, freq="D")
    stem = f"BTCUSDT-1d-{args.start_month}_{args.end_month}"
    clean_path = ROOT / "data" / "clean" / f"{stem}.csv"
    merged_path = ROOT / "data" / "processed" / f"{stem}-merged.csv"
    quality_path = ROOT / "reports" / "quality" / f"{stem}-quality.json"
    batch_path = ROOT / "reports" / "quality" / f"{stem}-download.json"
    report_path = ROOT / "reports" / "features" / f"{stem}-features.json"
    full_path = ROOT / "data" / "features" / f"{stem}-features.csv"
    paired_path = ROOT / "data" / "features" / f"{stem}-complete-pairs.csv"
    report = {
        "status": "RUNNING", "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "start_month": args.start_month, "end_month": args.end_month,
        "first_date": first.date().isoformat(), "last_date": last.date().isoformat(),
        "feature_columns": engine.FEATURES, "label_column": engine.LABEL,
        "feature_definitions": DEFINITIONS,
        "label_definition": "C_(t+1)/O_(t+1)-1 on the exact next UTC day; not close-to-close or realized strategy P&L",
        "units": "Returns/ratios in decimal units: 0.05 means 5%. close_location is dimensionless.",
        "timing": "Period-end fields are theoretical bounds, not measured release/receipt times. Same-boundary execution at next open is not assumed feasible.",
        "source": str(clean_path), "quality_report": str(quality_path),
        "full_file": str(full_path), "paired_file": str(paired_path),
        "attribution": "Binance Vision; retain applicable dataset terms",
        "terms_url": "https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md",
        "research_boundary": "Six development candidates only. No frozen factors/splits, scaling, model fit, trading or prospective result.",
    }
    write_json(report_path, report)  # Old outputs are not approved if this run fails.
    try:
        quality_bytes = quality_path.read_bytes()
        quality = json.loads(quality_bytes)
        if (quality.get("status") not in {"PASS", "PASS_WITH_FLAGS"}
                or quality.get("first_expected_date") != str(first.date())
                or quality.get("last_expected_date") != str(last.date())):
            raise ValueError("History quality check is incomplete or covers another interval; run step 04")
        batch_bytes = batch_path.read_bytes()
        batch = json.loads(batch_bytes)
        if (batch.get("status") != "COMPLETE"
                or [r["month"] for r in batch.get("months", [])] != months
                or hashlib.sha256(batch_bytes).hexdigest() != quality.get("batch_manifest_sha256")):
            raise ValueError("Download state changed or is incomplete; finish step 03 and rerun step 04")
        if sha256(ROOT / "01b_check_clean_btc.py") != quality.get("quality_code_sha256"):
            raise ValueError("Quality-check code changed; rerun step 04")
        if sha256(merged_path) != quality.get("merged_sha256"):
            raise ValueError("Merged input changed; rerun step 04")
        clean_bytes = clean_path.read_bytes()
        clean_hash = hashlib.sha256(clean_bytes).hexdigest()
        if clean_hash != quality.get("clean_sha256"):
            raise ValueError("Clean history changed since its quality check; rerun step 04")
        if set(engine.FEATURES) != set(DEFINITIONS) or engine.LABEL != "label_next_oc":
            raise ValueError("Feature names changed; update and review the specification before proceeding")

        # ONE call on the entire history: no per-month groupby, no window restart.
        source = pd.read_csv(io.BytesIO(clean_bytes))
        table = engine.build_table(source)
        if not table.index.equals(calendar) or not table["bar_present"].all():
            raise ValueError("Input must cover every requested UTC day; gaps are not filled")
        if not table.iloc[-1][engine.FEATURES].notna().any():
            raise ValueError("Final input row has no usable feature; inspect data")
        if pd.notna(table.iloc[-1][engine.LABEL]):
            raise ValueError("Final next-day label must be missing outside the acquired interval")
        if np.isinf(table[engine.FEATURES + [engine.LABEL]].to_numpy(dtype=float)).any():
            raise ValueError("Infinite feature or label encountered")
        paired = table.loc[table["paired_complete"]]
        write_table(full_path, table)
        write_table(paired_path, paired)
        report.update(
            status="COMPLETE", clean_sha256=clean_hash,
            quality_report_sha256=hashlib.sha256(quality_bytes).hexdigest(),
            batch_manifest_sha256=hashlib.sha256(batch_bytes).hexdigest(),
            feature_engine_sha256=sha256(ROOT / "02_make_features.py"),
            producer_sha256=sha256(Path(__file__)),
            full_sha256=sha256(full_path), paired_sha256=sha256(paired_path),
            calendar_rows=len(table), missing_source_days=int((~table["bar_present"]).sum()),
            rows_with_complete_features=int(table["features_complete"].sum()),
            rows_with_observed_label=int(table["label_observed"].sum()), complete_pairs=len(paired),
            feature_missing_counts={c: int(table[c].isna().sum()) for c in engine.FEATURES},
            label_missing_dates=[str(d.date()) for d in table.index[table[engine.LABEL].isna()]],
            incomplete_feature_dates=[str(d.date()) for d in table.index[~table["features_complete"]]],
            quality_warning_issues=quality.get("warning_issues", 0),
            quality_flags_retained=True,
            dependencies={"pandas": pd.__version__, "numpy": np.__version__},
        )
        write_json(report_path, report)
    except Exception as error:
        report.update(status="BLOCKED", failure=str(error))
        write_json(report_path, report)
        raise SystemExit(f"BLOCKED: {error}\nSee: {report_path}")

    print(f"Calendar rows: {report['calendar_rows']}")
    print(f"Missing source days: {report['missing_source_days']}")
    print(f"Rows with complete features: {report['rows_with_complete_features']}")
    print(f"Rows with observed next-day label: {report['rows_with_observed_label']}")
    print(f"Complete feature-label pairs: {report['complete_pairs']}")
    print(f"Input quality warnings retained: {report['quality_warning_issues']}")
    print(f"Saved: {full_path}\nSaved: {paired_path}\nReport: {report_path}")
    print("Run 06_check_btc_history_features.py to verify saved values and month boundaries.")
    print("Feature preparation only; no fitted model or strategy-return result.")


if __name__ == "__main__":
    main()
