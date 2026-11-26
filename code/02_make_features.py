"""AI-assisted BTC feature preparation for student review; no model or backtest.

These six features are development candidates, not a frozen research specification.
Input data: Binance Vision; retain its attribution and applicable dataset terms.
"""

from pathlib import Path
import hashlib
import json

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent
MONTH = "2026-10"
INPUT = ROOT / "data" / "clean" / f"BTCUSDT-1d-{MONTH}.csv"
SOURCE = ROOT / "data" / "processed" / f"BTCUSDT-1d-{MONTH}.csv"
QUALITY_REPORT = ROOT / "reports" / "quality" / f"BTCUSDT-1d-{MONTH}-quality.json"
FEATURES = [
    "return_oc", "range_pct", "close_location",
    "momentum_3d", "volatility_5d", "volume_surprise_5d",
]
LABEL = "label_next_oc"


def build_table(source):
   
    df = source.copy()
    required = ["date", "symbol", "exchange", "open", "high", "low", "close",
                "volume_btc", "open_time_utc", "bar_end_exclusive_utc"]
    if df.empty or not set(required).issubset(df.columns):
        raise ValueError("Empty input or missing required columns")
    if df[required].isna().any().any():
        raise ValueError("Source rows contain missing required values")
    if not df["symbol"].eq("BTCUSDT").all() or not df["exchange"].eq("Binance").all():
        raise ValueError("This script expects Binance BTCUSDT spot daily data only")

    df["date"] = pd.to_datetime(df["date"], format="%Y-%m-%d", utc=True)
    if df["date"].duplicated().any():
        raise ValueError("Duplicate dates; inspect the source instead of dropping rows")
    starts = pd.to_datetime(df["open_time_utc"], utc=True)
    ends = pd.to_datetime(df["bar_end_exclusive_utc"], utc=True)
    if not starts.eq(df["date"]).all() or not ends.eq(df["date"] + pd.Timedelta(days=1)).all():
        raise ValueError("Bars must cover one complete UTC calendar day")

    numeric = ["open", "high", "low", "close", "volume_btc"]
    df[numeric] = df[numeric].apply(pd.to_numeric, errors="raise")
    if not np.isfinite(df[numeric].to_numpy(dtype=float)).all():
        raise ValueError("Non-finite input number")
    prices = df[["open", "high", "low", "close"]]
    valid = (prices.gt(0).all(axis=1) & df["volume_btc"].ge(0)
             & df["low"].le(df[["open", "close"]].min(axis=1))
             & df["high"].ge(df[["open", "close"]].max(axis=1)))
    if not valid.all():
        raise ValueError("Invalid OHLC prices or negative volume")

    df = df.set_index("date").sort_index()
    observed_dates = df.index
    calendar = pd.date_range(df.index.min(), df.index.max(), freq="D")
    df = df.reindex(calendar)  # Missing days stay NaN, not copied from yesterday.
    df.index.name = "date"
    o, h, l, c, v = [df[name] for name in numeric]

    table = pd.DataFrame(index=df.index)
    table["symbol"], table["exchange"] = "BTCUSDT", "Binance"
    table["bar_present"] = df.index.isin(observed_dates)

    # X: each feature uses only this date and earlier dates.
    table["return_oc"] = c / o - 1
    table["range_pct"] = (h - l) / o
    price_range = h - l
    location = (2 * c - h - l) / price_range.where(price_range.ne(0))
    table["close_location"] = location.mask(price_range.eq(0), 0.0)
    table["momentum_3d"] = c / c.shift(3) - 1
    daily_return = c.pct_change(fill_method=None)
    table["volatility_5d"] = daily_return.rolling(5, min_periods=5).std(ddof=1)
    past_volume = v.shift(1).rolling(5, min_periods=5).mean()
    table["volume_surprise_5d"] = v / past_volume.where(past_volume.gt(0)) - 1

    # y: shift AFTER reindexing, so -1 means exactly the next UTC day.
    table[LABEL] = c.shift(-1) / o.shift(-1) - 1
    table[FEATURES + [LABEL]] = table[FEATURES + [LABEL]].replace([np.inf, -np.inf], np.nan)

    # Period ends are theoretical time bounds, not verified publication/receipt times.
    table["feature_period_end_utc"] = table.index + pd.Timedelta(days=1)
    table["label_date"] = table.index + pd.Timedelta(days=1)
    table["label_period_end_utc"] = table.index + pd.Timedelta(days=2)
    table["features_complete"] = table[FEATURES].notna().all(axis=1)
    table["label_observed"] = table[LABEL].notna()
    table["paired_complete"] = table["features_complete"] & table["label_observed"]
    return table


def main():
    # Use only a successful check of these exact source and clean files.
    if not QUALITY_REPORT.exists():
        raise ValueError("First run: .venv/bin/python 01b_check_clean_btc.py")
    report = json.loads(QUALITY_REPORT.read_text())
    if report.get("status") not in {"PASS", "PASS_WITH_FLAGS"} or report.get("month") != MONTH:
        raise ValueError("Quality check is incomplete or BLOCKED; inspect its report")
    for path, field in [(SOURCE, "source_sha256"), (INPUT, "clean_sha256")]:
        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != report.get(field):
            raise ValueError("Data changed since its quality check; rerun 01b_check_clean_btc.py")
    if report["status"] == "PASS_WITH_FLAGS":
        print("Quality warnings retained: inspect the issues CSV before formal research use.")
    table = build_table(pd.read_csv(INPUT))
    start = pd.Timestamp(f"{MONTH}-01", tz="UTC")
    expected_calendar = pd.date_range(start, start + pd.offsets.MonthEnd(0), freq="D")
    if not table.index.equals(expected_calendar):
        raise ValueError("Input date span does not cover the requested month")
    folder = ROOT / "data" / "features"
    folder.mkdir(parents=True, exist_ok=True)
    full_path = folder / f"BTCUSDT-1d-{MONTH}-features.csv"
    paired_path = folder / f"BTCUSDT-1d-{MONTH}-complete-pairs.csv"
    table.to_csv(full_path, index=True, na_rep="")
    table.loc[table["paired_complete"]].to_csv(paired_path, index=True, na_rep="")

    print(f"Calendar rows: {len(table)}")
    print(f"Missing source days: {int((~table['bar_present']).sum())}")
    print(f"Rows with complete features: {int(table['features_complete'].sum())}")
    print(f"Rows with observed next-day label: {int(table['label_observed'].sum())}")
    print(f"Complete feature-label pairs: {int(table['paired_complete'].sum())}")
    print(f"Saved: {full_path}\nSaved: {paired_path}")
    print("Development data only. No model, trading return or out-of-sample result.")


if __name__ == "__main__":
    main()
