"""E01 research runner: static prediction references on BTC validation data.

TRAIN-only estimation; paired daily losses for subsequent rolling/Kalman comparison.
Experiment configuration and input/code snapshots are retained for each run.
AI-assisted implementation; the study specification still requires student review.
"""
import argparse
import hashlib
import io
import json
import platform
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import research_models

ROOT = Path(__file__).resolve().parent
FEATURES = ["return_oc", "range_pct", "close_location", "momentum_3d",
            "volatility_5d", "volume_surprise_5d"]
LABEL = "label_next_oc"
TIMES = ["date", "feature_period_end_utc", "label_date", "label_period_end_utc"]
DEFAULT_CONFIG = "configs/experiment_e01_v1.json"


def digest(content):
    return hashlib.sha256(content).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def load_experiment(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Experiment config must be inside the project")
    content = path.read_bytes()
    plan = json.loads(content)
    if not re.fullmatch(r"[A-Za-z0-9_]+", plan["experiment_id"]):
        raise ValueError("Use a simple versioned experiment_id")
    fixed = {"fit_block": "train", "evaluation_block": "validation",
             "models": ["zero_return", "training_mean", "static_ols"],
             "features": FEATURES, "target": LABEL, "primary_metric": "mse",
             "secondary_metrics": ["mae", "rmse", "mse_skill_vs_training_mean"],
             "test_used": False, "trading_returns_computed": False}
    for key, value in fixed.items():
        if plan.get(key) != value:
            raise ValueError(f"E01 does not implement this setting: {key}; review code/config together")
    return plan, content, path


def load_inputs(root=ROOT, experiment=None, captured_bytes=None):
    """Bind the existing checked snapshot; read only TRAIN/VALIDATION observations."""
    identity = {}
    split_config = (experiment or {"split_config": "configs/btc_time_split_v1.json"})["split_config"]

    def read(relative):
        path = (root / relative).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError("Input path must stay within the project")
        content = path.read_bytes()
        if captured_bytes is not None:
            captured_bytes[relative] = content
        identity[relative] = digest(content)
        return content

    config_bytes = read(split_config)
    config = json.loads(config_bytes)
    split_id = config["split_id"]
    if not split_id or Path(split_id).name != split_id or split_id in {".", ".."}:
        raise ValueError("Invalid split_id")
    if config["feature_columns"] != FEATURES or config["label_column"] != LABEL:
        raise ValueError("Feature/target contract changed; review this development baseline first")
    prefix = f"reports/splits/{split_id}"
    summary_bytes = read(prefix + "-summary.json")
    summary = json.loads(summary_bytes)
    checks = json.loads(read(prefix + "-checks.json"))
    if summary.get("status") != "COMPLETE" or checks.get("status") != "PASS":
        raise ValueError("Complete steps 07 and 08 first")
    if checks["summary_sha256"] != digest(summary_bytes):
        raise ValueError("Split check is stale; rerun step 08")
    if summary["config_sha256"] != digest(config_bytes) or checks["config_sha256"] != digest(config_bytes):
        raise ValueError("Split dates/config changed; rerun steps 07 and 08")
    for path, expected in [("07_split_scale_btc.py", summary["producer_sha256"]),
                           ("08_check_btc_time_split.py", checks["checker_sha256"])]:
        if digest(read(path)) != expected:
            raise ValueError(f"Changed preparation code: {path}; rerun steps 07 and 08")

    # A repeated download check can change its manifest without changing bar values.
    # Require refreshed upstream records rather than silently bypassing that change.
    stem = config["source_stem"]
    if not stem or Path(stem).name != stem or stem in {".", ".."}:
        raise ValueError("Invalid source_stem")
    feature_report_bytes = read(f"reports/features/{stem}-features.json")
    feature_report = json.loads(feature_report_bytes)
    batch_bytes = read(f"reports/quality/{stem}-download.json")
    if feature_report["batch_manifest_sha256"] != digest(batch_bytes):
        raise ValueError("Download report changed; refresh steps 04 through 08")
    if json.loads(batch_bytes).get("status") != "COMPLETE":
        raise ValueError("Historical archive preparation is incomplete")
    feature_check_bytes = read(f"reports/features/{stem}-feature-checks.json")
    if summary["feature_checks_sha256"] != digest(feature_check_bytes):
        raise ValueError("Feature check changed; rerun steps 07 and 08")
    feature_check = json.loads(feature_check_bytes)
    if (feature_report.get("status") != "COMPLETE" or feature_check.get("status") != "PASS"
            or feature_check["feature_report_sha256"] != digest(feature_report_bytes)
            or feature_check["full_sha256"] != summary["source_sha256"]):
        raise ValueError("Feature production/check/split records differ; refresh steps 06 through 08")

    folder = f"data/splits/{split_id}"
    artifacts = summary["artifacts_sha256"]
    scaler_bytes = read(folder + "/scaler.json")
    if digest(scaler_bytes) != artifacts[folder + "/scaler.json"]:
        raise ValueError("Scaler changed; rerun steps 07 and 08")
    scaler = json.loads(scaler_bytes)
    if scaler["fit_split"] != "train" or scaler["feature_columns"] != FEATURES:
        raise ValueError("Expected the existing training-only scaler")
    frames = {}
    for name in ["train", "validation"]:
        relative = folder + f"/{name}.csv"
        content = read(relative)
        if digest(content) != artifacts[relative]:
            raise ValueError(f"{name} data changed; rerun steps 07 and 08")
        frame = pd.read_csv(io.BytesIO(content))
        if list(frame.columns) != ["date"] + FEATURES + [LABEL] + TIMES[1:]:
            raise ValueError(f"Unexpected schema in {name}")
        if len(frame) != summary["counts"][name] or frame.empty:
            raise ValueError(f"Unexpected row count in {name}")
        for column in TIMES:
            frame[column] = pd.to_datetime(frame[column], utc=True, errors="raise")
        dates = frame["date"]
        if frame[TIMES].isna().any().any() or dates.duplicated().any() or not dates.is_monotonic_increasing:
            raise ValueError(f"Invalid time ordering in {name}")
        block = next(b for b in config["blocks"] if b["name"] == name)
        start, end = (pd.Timestamp(block[k], tz="UTC") for k in ["start", "end_exclusive"])
        if not (dates.ge(start) & dates.lt(end) & frame["label_period_end_utc"].le(end)).all():
            raise ValueError(f"Rows or labels cross the {name} boundary")
        for column, days in [("feature_period_end_utc", 1), ("label_date", 1), ("label_period_end_utc", 2)]:
            if not frame[column].eq(dates + pd.Timedelta(days=days)).all():
                raise ValueError(f"Incorrect {column} alignment")
        if not np.isfinite(frame[FEATURES + [LABEL]].to_numpy(dtype=float)).all():
            raise ValueError(f"Missing or infinite model input in {name}")
        frames[name] = frame
    if frames["train"]["label_period_end_utc"].max() > frames["validation"]["date"].min():
        raise ValueError("Training targets extend into the validation feature block")
    if scaler["fit_rows"] != len(frames["train"]):
        raise ValueError("Scaler sample differs from training sample")
    return frames["train"], frames["validation"], identity


def fit_training_only(train):
    return research_models.fit_static_baselines(
        train[FEATURES].to_numpy(dtype=float), train[LABEL].to_numpy(dtype=float), FEATURES)


def predict_features_only(features, fitted):
    if list(features.columns) != FEATURES:
        raise ValueError("Prediction accepts only the six named features in order")
    return research_models.predict_static_baselines(features.to_numpy(dtype=float), fitted, FEATURES)


def score_predictions(y, predictions):
    return research_models.prediction_metrics(y, predictions)


def write_latex_table(path, metrics):
    """A numerical table for Overleaf; no significance or profitability claims."""
    names = {"zero_return": "Zero return", "training_mean": "Training mean", "static_ols": "Static OLS"}
    rows = [r"\begin{table}[htbp]", r"\centering",
            r"\caption{E01: retrospective validation prediction errors. Errors are reported in basis points (bp); MSE reduction is relative to the fixed training-mean forecast.}",
            r"\label{tab:e01-validation}", r"\begin{tabular}{lrrr}", r"\hline",
            r"Model & MAE (bp) & RMSE (bp) & MSE reduction (\%) \\", r"\hline"]
    for row in metrics:
        skill = row["mse_skill_vs_training_mean"]
        value = "--" if skill is None else f"{100 * skill:.2f}"
        rows.append(f"{names[row['model']]} & {row['mae_bps']:.2f} & {row['rmse_bps']:.2f} & {value}" + r" \\")
    rows.extend([r"\hline", r"\end{tabular}", r"\end{table}"])
    path.write_text("\n".join(rows) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    experiment, config_bytes, config_path = load_experiment(ROOT, args.config)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    out = ROOT / "results" / experiment["experiment_id"] / run_id
    out.mkdir(parents=True, exist_ok=False)
    # The exact requested specification is saved before fitting or scoring.
    (out / "experiment.json").write_bytes(config_bytes)
    receipt = {"status": "STARTED", "run_id": run_id, "experiment_id": experiment["experiment_id"],
               "specification_status": experiment["specification_status"],
               "experiment_sha256": digest(config_bytes),
               "versions": {"python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__, "platform": platform.platform()},
               "test_file_opened": False, "validation_metrics_computed": False,
               "static_ols_fits_completed": 0, "training_mean_estimates_completed": 0,
               "strategy_returns_computed": False, "statistical_inference_performed": False}
    write_json(out / "run.json", receipt)
    try:
        source_files = {"09_fit_static_baselines.py": Path(__file__).read_bytes(),
                        "research_models.py": Path(research_models.__file__).read_bytes(),
                        config_path.relative_to(ROOT.resolve()).as_posix(): config_bytes}
        captured = {}
        train, validation, identity = load_inputs(ROOT, experiment, captured)
        receipt["inputs_sha256"] = identity
        for relative, content in {**captured, **source_files}.items():
            path = out / "snapshot" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        receipt["code_sha256"] = {name: digest(content) for name, content in source_files.items() if name.endswith(".py")}
        receipt["snapshot_sha256"] = {name: digest(content) for name, content in {**captured, **source_files}.items()}
        fitted = fit_training_only(train)
        receipt.update(static_ols_fits_completed=1, training_mean_estimates_completed=1)
        fitted.update(train_first_feature_date=train["date"].min().isoformat(),
                      train_last_feature_date=train["date"].max().isoformat(),
                      train_last_target_period_end=train["label_period_end_utc"].max().isoformat(),
                      coefficient_units=experiment["coefficient_units"])
        write_json(out / "fitted_training_model.json", fitted)
        predictions = predict_features_only(validation[FEATURES], fitted)
        # Store the fixed forecasts before calculating prediction errors.
        table = validation[TIMES + [LABEL]].copy()
        for name, values in predictions.items():
            table["pred_" + name] = values
        table.to_csv(out / "validation_predictions.csv", index=False)
        metrics = score_predictions(validation[LABEL].to_numpy(), predictions)
        receipt.update(validation_metrics_computed=True, metrics=metrics)
        write_json(out / "run.json", receipt)
        losses = validation[TIMES].copy()
        for name, values in research_models.paired_losses(validation[LABEL].to_numpy(), predictions).items():
            losses[name] = values
        losses.to_csv(out / "validation_losses.csv", index=False)
        comparison = []
        for baseline in ["training_mean", "zero_return"]:
            field = "loss_difference_ols_minus_" + baseline
            values = losses[field].to_numpy(dtype=float)
            comparison.append({"model": "static_ols", "benchmark": baseline, "n": len(values),
                               "mean_squared_error_difference": float(values.mean()),
                               "negative_favors": "static_ols", "confidence_interval_computed": False})
        pd.DataFrame(comparison).to_csv(out / "paired_loss_summary.csv", index=False)
        pd.DataFrame(metrics).to_csv(out / "validation_metrics.csv", index=False)
        pd.DataFrame({"term": fitted["coefficient_order"], "coefficient": fitted["coefficients"]}).to_csv(out / "ols_coefficients.csv", index=False)
        write_latex_table(out / "validation_table.tex", metrics)
        receipt.update(status="COMPLETE", train_rows=len(train), validation_rows=len(validation),
                       validation_first_feature_date=validation["date"].min().isoformat(),
                       validation_last_feature_date=validation["date"].max().isoformat(),
                       attribution=experiment["source_attribution"], data_terms=experiment["data_terms_url"],
                       warning="Historical validation comparison; protocol review, source-flag review and statistical inference remain outstanding. No test or trading evaluation.")
        receipt["outputs_sha256"] = {p.name: digest(p.read_bytes()) for p in out.iterdir() if p.is_file() and p.name != "run.json"}
        print("E01 VALIDATION EXPERIMENT COMPLETE")
        print(f"TRAIN: {len(train)} rows | VALIDATION: {len(validation)} rows")
        print(pd.DataFrame(metrics).to_string(index=False))
        print(f"Results: {out}")
    except Exception as error:
        receipt.update(status="BLOCKED", failure=str(error))
        raise SystemExit(f"BLOCKED: {error}\nSee: {out / 'run.json'}") from error
    finally:
        write_json(out / "run.json", receipt)


if __name__ == "__main__":
    main()
