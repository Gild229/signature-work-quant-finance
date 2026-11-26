"""Chronological BTC blocks with train-only scaling, for student review.

All dates are feature dates in UTC. Drop labels that finish after their block.
This prepares retrospective datasets; it neither fits a predictive model nor
establishes that the historical design is unaffected by prior information.
"""
import argparse
import hashlib
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
FEATURES = ["return_oc", "range_pct", "close_location", "momentum_3d",
            "volatility_5d", "volume_surprise_5d"]
LABEL = "label_next_oc"
TIME_COLUMNS = ["date", "feature_period_end_utc", "label_date", "label_period_end_utc"]
OUTPUT_COLUMNS = ["date"] + FEATURES + [LABEL] + TIME_COLUMNS[1:]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    temporary.replace(path)


def write_csv(path, frame):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".csv.tmp")
    frame.to_csv(temporary, index=False, na_rep="")
    temporary.replace(path)


def validate_config(config):
    if not re.fullmatch(r"[a-z0-9_]+", config["split_id"]):
        raise ValueError("Use a simple versioned split_id")
    if config["feature_columns"] != FEATURES or config["label_column"] != LABEL:
        raise ValueError("Only the six declared predictor columns and next-day OC label are supported")
    if [b["name"] for b in config["blocks"]] != ["train", "validation", "test"]:
        raise ValueError("Blocks must be train, validation, test in that order")
    previous_end = None
    for block in config["blocks"]:
        start = pd.Timestamp(block["start"], tz="UTC")
        end = pd.Timestamp(block["end_exclusive"], tz="UTC")
        if start != start.normalize() or end != end.normalize() or start >= end:
            raise ValueError("Block boundaries must be ordered UTC dates")
        if previous_end is not None and start != previous_end:
            raise ValueError("This version uses contiguous, nonoverlapping calendar blocks")
        previous_end = end
    dev_start = pd.Timestamp(config["development_only_start"], tz="UTC")
    dev_end = pd.Timestamp(config["development_only_end_exclusive"], tz="UTC")
    if dev_start != previous_end or dev_start >= dev_end:
        raise ValueError("Development-only interval must follow the test block")


def split_frame(source, config):
    """Select by dates and target maturity; no statistical fitting here."""
    validate_config(config)
    df = source.copy()
    for column in TIME_COLUMNS:
        df[column] = pd.to_datetime(df[column], utc=True, errors="raise")
    if df[TIME_COLUMNS].isna().any().any() or df["date"].duplicated().any():
        raise ValueError("Missing timestamps or duplicate feature dates")
    df = df.sort_values("date").reset_index(drop=True)
    if not df["date"].eq(df["date"].dt.normalize()).all():
        raise ValueError("Feature dates must be UTC midnight")
    for column, days in [("feature_period_end_utc", 1), ("label_date", 1), ("label_period_end_utc", 2)]:
        if not df[column].eq(df["date"] + pd.Timedelta(days=days)).all():
            raise ValueError(f"Unexpected time alignment: {column}")
    numbers = df[FEATURES + [LABEL]].apply(pd.to_numeric, errors="raise")
    if np.isinf(numbers.to_numpy(dtype=float)).any():
        raise ValueError("Infinite feature/label value; inspect upstream feature preparation")
    df[FEATURES + [LABEL]] = numbers
    finite_features = np.isfinite(df[FEATURES]).all(axis=1)
    observed_label = np.isfinite(df[LABEL])

    ledger = df[["date", "label_date", "label_period_end_utc"]].copy()
    ledger["candidate_split"] = "outside_blocks"
    ledger["assigned_split"] = "excluded"
    ledger["exclusion_reason"] = "outside_blocks"
    splits = {}
    for block in config["blocks"]:
        start, end = (pd.Timestamp(block[k], tz="UTC") for k in ["start", "end_exclusive"])
        inside = df["date"].ge(start) & df["date"].lt(end)
        label_inside = df["label_period_end_utc"].le(end)
        accepted = inside & finite_features & observed_label & label_inside
        ledger.loc[inside, "candidate_split"] = block["name"]
        ledger.loc[inside & ~finite_features, "exclusion_reason"] = "missing_features"
        ledger.loc[inside & finite_features & ~observed_label, "exclusion_reason"] = "missing_label"
        ledger.loc[inside & finite_features & observed_label & ~label_inside, "exclusion_reason"] = "label_crosses_boundary"
        ledger.loc[accepted, ["assigned_split", "exclusion_reason"]] = [block["name"], ""]
        splits[block["name"]] = df.loc[accepted, OUTPUT_COLUMNS].copy()
        if splits[block["name"]].empty:
            raise ValueError(f"No usable rows in {block['name']}")
    development = df["date"].ge(pd.Timestamp(config["development_only_start"], tz="UTC")) & df["date"].lt(pd.Timestamp(config["development_only_end_exclusive"], tz="UTC"))
    # Development is the primary reason even when the final date lacks a label.
    ledger.loc[development, ["candidate_split", "assigned_split", "exclusion_reason"]] = ["development_only", "excluded", "development_only_period"]
    ledger = ledger[["date", "candidate_split", "assigned_split", "exclusion_reason", "label_date", "label_period_end_utc"]]
    return splits, ledger


def fit_scaler(train):
    """The caller supplies ONLY the eligible training block. y is never read."""
    x_train = train[FEATURES].astype(float)
    if len(x_train) < 2 or not np.isfinite(x_train.to_numpy()).all():
        raise ValueError("Scaler needs at least two finite training rows")
    mean = x_train.mean(axis=0)
    std = x_train.std(axis=0, ddof=0)
    if not np.isfinite(mean.to_numpy()).all() or not np.isfinite(std.to_numpy()).all():
        raise ValueError("Nonfinite training statistics; cannot substitute an arbitrary scale")
    constants = x_train.nunique().eq(1)
    if ((std == 0) & ~constants).any():
        raise ValueError("Numerical zero variance in a nonconstant training column")
    # Exact constants can otherwise have tiny nonzero deviations from float summation.
    mean.loc[constants] = x_train.iloc[0].loc[constants]
    std.loc[constants] = 0.0
    scale = std.where(~constants, 1.0)
    return {"feature_columns": FEATURES, "fit_split": "train", "ddof": 0,
            "fit_rows": len(train), "mean": mean.to_dict(), "std": std.to_dict(),
            "scale": scale.to_dict(), "constant_features": list(std.index[constants]),
            "train_first_date": str(train["date"].min().date()),
            "train_last_date": str(train["date"].max().date())}


def transform(frame, scaler):
    """Apply fixed training parameters; labels and timestamps stay unchanged."""
    if scaler["feature_columns"] != FEATURES:
        raise ValueError("Scaler feature order does not match")
    mean = pd.Series(scaler["mean"])[FEATURES]
    scale = pd.Series(scaler["scale"])[FEATURES]
    if not np.isfinite(mean).all() or not np.isfinite(scale).all() or not scale.gt(0).all():
        raise ValueError("Invalid saved scaling parameters")
    result = frame.copy()
    result[FEATURES] = (frame[FEATURES] - mean) / scale
    if not np.isfinite(result[FEATURES].to_numpy()).all():
        raise ValueError("Scaling produced missing or infinite predictors")
    return result


def load_verified_source(config):
    stem = config["source_stem"]
    feature_report = ROOT / "reports/features" / f"{stem}-features.json"
    check_path = ROOT / "reports/features" / f"{stem}-feature-checks.json"
    checked = json.loads(check_path.read_text())
    produced = json.loads(feature_report.read_text())
    if checked.get("status") != "PASS" or produced.get("status") != "COMPLETE":
        raise ValueError("Run steps 05 and 06 successfully first")
    dependencies = {
        "clean": ROOT / "data/clean" / f"{stem}.csv",
        "quality_report": ROOT / "reports/quality" / f"{stem}-quality.json",
        "feature_engine": ROOT / "02_make_features.py",
        "producer": ROOT / "05_make_btc_history_features.py",
        "full": ROOT / "data/features" / f"{stem}-features.csv",
        "paired": ROOT / "data/features" / f"{stem}-complete-pairs.csv",
        "feature_report": feature_report,
        "checker": ROOT / "06_check_btc_history_features.py",
    }
    for name, path in dependencies.items():
        if sha(path) != checked.get(name + "_sha256"):
            raise ValueError(f"Changed upstream {name}; rerun the affected preparation/check steps")
    batch_path = ROOT / "reports/quality" / f"{stem}-download.json"
    if sha(batch_path) != produced["batch_manifest_sha256"] or json.loads(batch_path.read_text())["status"] != "COMPLETE":
        raise ValueError("Download state changed; rerun steps 04, 05 and 06")
    content = dependencies["full"].read_bytes()
    if hashlib.sha256(content).hexdigest() != checked["full_sha256"]:
        raise ValueError("Feature input changed during reading")
    return pd.read_csv(io.BytesIO(content)), checked, {"source_sha256": checked["full_sha256"], "feature_checks_sha256": sha(check_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="configs/btc_time_split_v1.json")
    args = parser.parse_args()
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = ROOT / config_path
    config_bytes = config_path.read_bytes()
    config = json.loads(config_bytes)
    validate_config(config)
    folder = ROOT / "data/splits" / config["split_id"]
    report_path = ROOT / "reports/splits" / f"{config['split_id']}-summary.json"
    report = {"status": "RUNNING", "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
              "split_id": config["split_id"], "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
              "producer_sha256": sha(Path(__file__)), "protocol_status": config["protocol_status"],
              "boundary": "Train-only preprocessing for retrospective evaluation. No predictive model or performance result; overfitting is not eliminated.",
              "code_assistance": "AI-assisted; student review pending"}
    write_json(report_path, report)
    try:
        source, checked, identity = load_verified_source(config)
        report.update(identity)
        splits, ledger = split_frame(source, config)
        scaler = fit_scaler(splits["train"])
        artifacts = []
        for name, frame in splits.items():
            path = folder / f"{name}.csv"
            write_csv(path, transform(frame, scaler))
            artifacts.append(path)
        scaler_path = folder / "scaler.json"
        write_json(scaler_path, scaler)
        ledger_path = folder / "split_membership.csv"
        write_csv(ledger_path, ledger)
        scaled_train = transform(splits["train"], scaler)
        diagnostics = pd.DataFrame({"feature": FEATURES,
            "training_raw_mean": [scaler["mean"][f] for f in FEATURES],
            "training_raw_std_ddof0": [scaler["std"][f] for f in FEATURES],
            "scale_used": [scaler["scale"][f] for f in FEATURES],
            "training_scaled_mean": scaled_train[FEATURES].mean().to_numpy(),
            "training_scaled_std_ddof0": scaled_train[FEATURES].std(ddof=0).to_numpy()})
        diagnostic_path = folder / "training_scaler_diagnostics.csv"
        write_csv(diagnostic_path, diagnostics)
        artifacts.extend([scaler_path, ledger_path, diagnostic_path])
        intervals = {name: {"first_feature_date": str(frame.date.min().date()),
                            "last_feature_date": str(frame.date.max().date()),
                            "last_label_date": str(frame.label_date.max().date()),
                            "last_label_period_end_utc": frame.label_period_end_utc.max().isoformat()}
                     for name, frame in splits.items()}
        report.update(status="COMPLETE", counts={name: len(frame) for name, frame in splits.items()},
                      intervals=intervals, source_rows=len(source),
                      excluded_counts=ledger.loc[ledger.assigned_split.eq("excluded"), "exclusion_reason"].value_counts().to_dict(),
                      predictor_allowlist=FEATURES, label_scaled=False, shuffled=False,
                      constant_training_features=scaler["constant_features"],
                      artifacts_sha256={p.relative_to(ROOT).as_posix(): sha(p) for p in artifacts})
        write_json(report_path, report)
    except Exception as error:
        report.update(status="BLOCKED", failure=str(error))
        write_json(report_path, report)
        raise SystemExit(f"BLOCKED: {error}\nSee: {report_path}")
    for name in ["train", "validation", "test"]:
        dates = report["intervals"][name]
        print(f"{name}: {report['counts'][name]} rows | {dates['first_feature_date']} through {dates['last_feature_date']}")
    print(f"Excluded: {report['excluded_counts']}")
    print(f"Scaler fitted on TRAIN only: {scaler['fit_rows']} rows; ddof=0; target unchanged.")
    print(f"Saved: {folder}\nSummary: {report_path}")
    print("Run 08_check_btc_time_split.py to check chronology and train-only scaling.")
    print("No predictive model, validation/test score or trading result computed.")


if __name__ == "__main__":
    main()
