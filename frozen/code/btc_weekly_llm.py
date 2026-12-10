# Build and validate local language-model requests for weekly return forecasts.
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from time import monotonic

import btc_validation_expanded_agent as runtime


FEATURE_NAMES = ("momentum_7d", "volatility_7d", "volume_surprise_7d")
FEATURE_DEFINITIONS = {
    "momentum_7d": "Last of seven completed daily closes divided by the first day's open minus one.",
    "volatility_7d": "Sample standard deviation of seven completed daily close-to-close simple returns.",
    "volume_surprise_7d": "Total BTC volume in the latest seven completed days divided by total volume in the previous seven days minus one.",
}
SYSTEM = (
    "Forecast the next complete UTC week's Binance BTCUSDT spot simple return. "
    "The week begins Monday 00:00 UTC and ends the following Monday 00:00 UTC. "
    "Its return is Sunday close divided by Monday open minus one. "
    "The price and volume inputs were completed before the week starts. "
    "Numeric inputs use training-only standardization. Use the examples to estimate the expected return "
    "conditional on the current features. Do not assume a single example label is the answer. "
    "Return one signed integer in basis points (1 bp = 0.0001), or null if you abstain. "
    "Return exactly one JSON object with the key return_bps. Do not infer or mention calendar dates."
)
canonical = runtime.baseline.canonical
write_json = runtime.write_json


def feature_vector(value):
    if len(value) != len(FEATURE_NAMES):
        raise ValueError("Unexpected weekly feature count")
    if any(type(number) not in (int, float) or not isfinite(number) or number != round(number, 8)
           for number in value):
        raise ValueError("Expected finite weekly features rounded to eight decimal places")
    return list(value)


def model_input(base, example_count, reverse=False):
    train = base["training_rows"]
    if type(example_count) is not int or not 2 <= example_count <= len(train):
        raise ValueError("Weekly demonstrations need at least two distinct training rows")
    indices = [round(i * (len(train) - 1) / (example_count - 1)) for i in range(example_count)]
    if reverse:
        indices.reverse()
    examples = [{
        "features": feature_vector(train[i]["features"]),
        "return_bps": round(10000 * train[i]["realized_return"]),
    } for i in indices]
    return indices, examples


def payload(profile, features, examples):
    data = canonical({
        "feature_definitions": FEATURE_DEFINITIONS,
        "training_examples": examples,
        "current_features_to_forecast": feature_vector(features),
    }).decode("ascii")
    if profile["message_layout"] == "user_only":
        messages = [{"role": "user", "content": f"{SYSTEM}\n\n{data}"}]
    else:
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": data}]
    return canonical({
        "model": profile["model_id"],
        "temperature": 0,
        "seed": 17,
        "max_tokens": runtime.baseline.MAX_TOKENS,
        "cache_prompt": True,
        "chat_template_kwargs": profile["chat_template_kwargs"],
        "response_format": {"type": "json_schema", "schema": runtime.baseline.SCHEMA},
        "messages": messages,
    })


def classify(record):
    result = {**record}
    if result["status"] == "ok" and result["prediction_bps"] < -10000:
        result.update(status="invalid_response", prediction=None,
                      error="A simple spot return cannot be below -10000 basis points")
    return result


def resolve_profile(model_id, expanded_plan):
    if model_id == "smollm3_few_shot":
        model = runtime.baseline.MODEL
        return {
            "model_id": model_id, "display_name": "SmolLM3-3B",
            "repository": model["repository"], "revision": model["revision"],
            "model_path": model["file"], "weights_sha256": model["weights_sha256"],
            "chat_template_sha256": model["chat_template_sha256"],
        }
    matches = [item for item in expanded_plan["models"] if item["model_id"] == model_id]
    if len(matches) != 1:
        raise ValueError(f"No unique profile for {model_id}")
    return matches[0]


def run(base_path, model_id, profile_config, output, assets_dir, engine_assets, example_count, *, reverse=False):
    base_bytes = base_path.read_bytes()
    base = json.loads(base_bytes)
    indices, examples = model_input(base, example_count, reverse)
    profile_config_bytes = profile_config.read_bytes()
    declared = resolve_profile(model_id, json.loads(profile_config_bytes))
    output.mkdir()
    profile_path = output / "profile.json"
    write_json(profile_path, declared)
    if "chat_template_file" in declared:
        name = declared["chat_template_file"]
        if Path(name).name != name:
            raise ValueError("The template must be beside the pinned profile configuration")
        (output / name).write_bytes((profile_config.parent / name).read_bytes())
    profile, weights, template, profile_hash = runtime.load_profile(profile_path, assets_dir)
    flags = runtime.runtime_flags(profile)
    jobs = [(row["target_week_start_utc"], payload(profile, row["features"], examples))
            for row in base["validation_rows"]]
    write_json(output / "method.json", {
        "method": "offline_weekly_llm_few_shot_point_forecast_v1",
        "base_sha256": sha256(base_bytes).hexdigest(),
        "runner_sha256": runtime.baseline.digest_path(Path(__file__)),
        "runtime_adapter_sha256": runtime.baseline.digest_path(Path(runtime.__file__)),
        "profile_sha256": profile_hash,
        "model_catalog_sha256": sha256(profile_config_bytes).hexdigest(),
        "model_id": model_id,
        "model_revision": profile["revision"],
        "weights_sha256": profile["weights_sha256"],
        "engine_archive_sha256": runtime.baseline.MODEL["engine_archive_sha256"],
        "system_prompt": SYSTEM,
        "training_example_indices": indices,
        "training_example_bps": [example["return_bps"] for example in examples],
        "reverse_examples": reverse,
        "schema": runtime.baseline.SCHEMA,
        "expected_weeks": len(jobs),
    })
    start = monotonic()
    answers = {}
    try:
        with runtime.run_server(profile, weights, template, engine_assets, output, flags) as (port, key), \
                (output / "calls.jsonl").open("xb") as calls, \
                ThreadPoolExecutor(max_workers=profile["slots"]) as pool:
            def invoke(job):
                week, body = job
                record, _ = runtime.forecast_attempt(port, key, profile, week, body, 1)
                record.pop("feature_date")
                return {**classify(record), "target_week_start_utc": week}

            for record in pool.map(invoke, jobs):
                runtime.append_record(calls, record)
                week = record["target_week_start_utc"]
                answers[week] = {name: record.get(name) for name in ("status", "prediction", "prediction_bps")}
                if len(answers) % 25 == 0 or len(answers) == len(jobs):
                    print(f"{model_id}: {len(answers)}/{len(jobs)}", flush=True)
        write_json(output / "predictions.json", answers)
    except Exception as error:
        write_json(output / "failure.json", {
            "completed_rows": len(answers), "error": f"{type(error).__name__}: {error}",
        })
        raise
    write_json(output / "summary.json", {
        "elapsed_seconds": monotonic() - start,
        "counts": {status: sum(row["status"] == status for row in answers.values())
                   for status in ("ok", "abstained", "invalid_response", "runtime_failure")},
    })
