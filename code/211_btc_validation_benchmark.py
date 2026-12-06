import argparse
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite, sqrt
from pathlib import Path
import platform
import runpy
import sys

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
CONFIG = ROOT / "configs/btc_matched_validation_v1.json"
METHODS = ("zero_return", "training_mean", "static_ols", "kalman_online", "smollm3_few_shot")
PAIRS = (("kalman_online", "static_ols"), ("smollm3_few_shot", "static_ols"),
         ("smollm3_few_shot", "kalman_online"))


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def inputs():
    plan = read_json(CONFIG)
    e01 = runpy.run_path(str(ROOT / "09_fit_static_baselines.py"))
    original, _, _ = e01["load_experiment"](ROOT, e01["DEFAULT_CONFIG"])
    train, val, hashes = e01["load_inputs"](ROOT, original)
    predictors = plan["predictors"]
    if (predictors != original["features"] or plan["target"] != original["target"]
            or len(train) != plan["training_rows"] or len(val) != plan["validation_rows"]
            or any(name.endswith("/test.csv") for name in hashes)):
        raise ValueError("Source window or target changed")
    precision = plan["shared_feature_decimals"]
    xt = np.round(train[predictors].to_numpy(dtype=float), precision)
    xv = np.round(val[predictors].to_numpy(dtype=float), precision)
    return plan, e01, train, val, xt, xv, hashes


def make_packets(plan, xt, xv, train, val):
    indices = np.rint(np.linspace(0, len(train) - 1, plan["agent_examples"])).astype(int)
    train_y = train[plan["target"]].to_numpy(dtype=float)
    examples = [{"features": xt[index].tolist(), "return_bps": int(np.rint(train_y[index] * 10000))}
                for index in indices]
    fixed = {"feature_names": plan["predictors"], "examples": examples}
    return [{"feature_date": row.date().isoformat(), "features": values.tolist(), "fixed_training": fixed}
            for row, values in zip(val["date"], xv, strict=True)], train.iloc[indices]["date"].dt.strftime("%Y-%m-%d").tolist()


def source_paths():
    return (Path(__file__).resolve(), CONFIG, ROOT / "09_fit_static_baselines.py",
            ROOT / "research_models.py", ROOT / "btc_validation_kalman.py",
            ROOT / "btc_validation_local_agent.py")


def sources():
    return {str(path.relative_to(ROOT)): digest(path) for path in source_paths()}


def prepare(folder, kernel):
    plan, _, train, val, xt, xv, hashes = inputs()
    packets, examples = make_packets(plan, xt, xv, train, val)
    code_hashes = sources()
    kernel_digest = digest(kernel)
    folder.mkdir(parents=True)
    write_json(folder / "protocol.json", plan)
    write_json(folder / "agent_packets.json", packets)
    write_json(folder / "preparation.json", {
        "recorded_at_utc": now(), "project_code_and_spec": code_hashes,
        "input_hashes": hashes, "kalman_kernel_sha256": kernel_digest,
        "agent_packets_sha256": digest(folder / "agent_packets.json"),
        "agent_training_example_dates": examples,
        "training_last_label_end_utc": train["label_period_end_utc"].max().isoformat(),
        "validation_first_origin_utc": val["feature_period_end_utc"].min().isoformat(),
        "validation_last_origin_utc": val["feature_period_end_utc"].max().isoformat(),
        "python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__,
        "platform": platform.platform(), "retrospective_validation_only": True,
    })
    print(f"Prepared {len(packets)} validation packets")


def bind(folder):
    prep = read_json(folder / "preparation.json")
    if (prep["project_code_and_spec"] != sources()
            or digest(folder / "agent_packets.json") != prep["agent_packets_sha256"]):
        raise ValueError("Benchmark code, settings or packets changed after preparation")
    return prep


def statistical(folder, kernel):
    prep = bind(folder)
    plan, e01, train, val, xt, xv, hashes = inputs()
    if prep["input_hashes"] != hashes or prep["kalman_kernel_sha256"] != digest(kernel):
        raise ValueError("Pinned statistical inputs changed")
    reference = e01["fit_training_only"].__globals__["research_models"]
    y_train = train[plan["target"]].to_numpy(dtype=float)
    y_val = val[plan["target"]].to_numpy(dtype=float)
    model = reference.fit_static_baselines(xt, y_train, plan["predictors"])
    fixed = reference.predict_static_baselines(xv, model, plan["predictors"])
    kalman = runpy.run_path(str(ROOT / "btc_validation_kalman.py"))
    model_choice = dict(plan["kalman"], kernel_path=kernel, initial_coefficients=model["coefficients"])
    state, metadata = kalman["forecast"](
        xt, y_train, train["label_period_end_utc"], xv, y_val,
        val["feature_period_end_utc"], val["label_period_end_utc"], model_choice,
    )
    if not np.isclose(state[0], fixed["static_ols"][0], rtol=0, atol=1e-12):
        raise ValueError("Kalman initial prediction differs from static OLS")
    predictions = dict(fixed, kalman_online=state)
    write_json(folder / "statistical_predictions.json", {
        "dates": val["date"].dt.strftime("%Y-%m-%d").tolist(),
        "predictions": {key: np.asarray(values, dtype=float).tolist() for key, values in predictions.items()},
        "static_fit": model, "kalman_metadata": metadata,
    })
    print(f"Produced matched statistical predictions for {len(val)} rows")


def agent(folder):
    bind(folder)
    packets = read_json(folder / "agent_packets.json")
    helper = runpy.run_path(str(ROOT / "btc_validation_local_agent.py"))
    result = helper["predict_rows"](packets, folder / "agent")
    write_json(folder / "agent_predictions.json", result)


def metrics(target, guess, reference, eligible):
    if not eligible.any():
        return {"n": 0}
    errors = guess[eligible] - target[eligible]
    mse = float(np.mean(errors ** 2))
    reference_mse = float(np.mean((reference[eligible] - target[eligible]) ** 2))
    return {"n": int(eligible.sum()), "mse_decimal_squared": mse,
            "rmse_bps": 10000 * sqrt(mse), "mae_bps": 10000 * float(np.mean(abs(errors))),
            "mse_skill_vs_training_mean": None if not reference_mse else 1 - mse / reference_mse}


def paired_loss_calendar(target, a, b, eligible, lags):
    n = int(eligible.sum())
    if not n:
        return {"n": 0}
    diff_bps2 = ((a[eligible] - target[eligible]) ** 2 - (b[eligible] - target[eligible]) ** 2) * 10000 ** 2
    mean = float(np.mean(diff_bps2))
    result = {"n": n, "mean_squared_loss_difference_bps2": mean, "intervals": {}}
    if n <= max(lags) + 1:
        return result
    centered = np.zeros(len(target))
    centered[eligible] = diff_bps2 - mean
    for lag in lags:
        numerator = float(centered @ centered)
        numerator += 2 * sum((1 - offset / (lag + 1)) * float(centered[offset:] @ centered[:-offset])
                             for offset in range(1, lag + 1))
        se = sqrt(max(numerator, 0.0)) / n
        result["intervals"][str(lag)] = {"standard_error_bps2": se,
                                        "ci95_bps2": [mean - 1.96 * se, mean + 1.96 * se]}
    return result


def score(folder):
    prep = bind(folder)
    plan, _, _, val, _, _, hashes = inputs()
    if prep["input_hashes"] != hashes:
        raise ValueError("Inputs changed after preparation")
    statistical_record = read_json(folder / "statistical_predictions.json")
    dates = val["date"].dt.strftime("%Y-%m-%d").tolist()
    if dates != statistical_record["dates"] or not val["date"].diff().iloc[1:].eq(pd.Timedelta(days=1)).all():
        raise ValueError("Validation prediction dates differ from the contiguous calendar")
    target = val[plan["target"]].to_numpy(dtype=float)
    raw_agent = read_json(folder / "agent_predictions.json")
    if not isinstance(raw_agent, dict) or not set(raw_agent).issubset(dates):
        raise ValueError("Agent responses contain a non-validation identifier")
    forecasts = {key: np.array(values, dtype=float) for key, values in statistical_record["predictions"].items()}
    if set(forecasts) != set(METHODS[:-1]) or any(a.shape != target.shape or not np.isfinite(a).all()
                                                for a in forecasts.values()):
        raise ValueError("Invalid statistical predictions")
    statuses = []
    llm_predictions = []
    for date in dates:
        row = raw_agent.get(date, {"prediction": None, "status": "not_run"})
        guess, state = row["prediction"], row["status"]
        if guess is not None and (state != "ok" or type(guess) not in (float, int) or not isfinite(guess)):
            raise ValueError(f"Invalid finite Agent response for {date}")
        if guess is None and state == "ok":
            raise ValueError(f"Agent success without a prediction for {date}")
        llm_predictions.append(np.nan if guess is None else guess)
        statuses.append(state)
    forecasts["smollm3_few_shot"] = np.array(llm_predictions)
    available = {key: np.isfinite(values) for key, values in forecasts.items()}
    matched = np.logical_and.reduce(list(available.values()))
    reference = forecasts["training_mean"]
    comparison = {
        "recorded_at_utc": now(), "validation_rows": len(dates), "all_methods_common_rows": int(matched.sum()),
        "agent_status_counts": {state: statuses.count(state) for state in sorted(set(statuses))},
        "available_case": {key: metrics(target, value, reference, available[key])
                           for key, value in forecasts.items()},
        "common_support": {key: metrics(target, value, reference, matched) for key, value in forecasts.items()},
        "paired_loss_differences": {
            f"{a}_minus_{b}": paired_loss_calendar(
                target, forecasts[a], forecasts[b], available[a] & available[b],
                plan["paired_inference"]["lags_days"],
            ) for a, b in PAIRS},
        "preparation_sha256": digest(folder / "preparation.json"),
        "agent_prediction_sha256": digest(folder / "agent_predictions.json"),
        "statistical_prediction_sha256": digest(folder / "statistical_predictions.json"),
        "test_opened": False, "formal_holdout": False, "trading_returns_computed": False,
    }
    with (folder / "predictions.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("feature_date_utc", "prediction_origin_utc", "label_end_utc",
                         "realized_return_decimal", *METHODS, "agent_status"))
        for i, date in enumerate(dates):
            writer.writerow((date, val["feature_period_end_utc"].iloc[i].isoformat(),
                             val["label_period_end_utc"].iloc[i].isoformat(), target[i],
                             *(float(forecasts[m][i]) if available[m][i] else "" for m in METHODS), statuses[i]))
    write_json(folder / "comparison.json", comparison)
    print(json.dumps(comparison, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("prepare", "statistical", "agent", "score"))
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--kernel", type=Path)
    args = parser.parse_args()
    folder = args.run_dir.resolve()
    if args.stage in ("prepare", "statistical"):
        if args.kernel is None:
            parser.error("--kernel is required for preparation and statistical predictions")
        task = prepare if args.stage == "prepare" else statistical
        task(folder, args.kernel.resolve())
    else:
        task = agent if args.stage == "agent" else score
        task(folder)


if __name__ == "__main__":
    main()
