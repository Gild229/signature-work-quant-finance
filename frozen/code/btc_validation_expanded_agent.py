# Run and record local language-model forecasts using configured runtime profiles.
import argparse
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from hashlib import sha256
from http.client import HTTPException
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep


BASELINE_SPEC = spec_from_file_location(
    "btc_validation_local_agent", Path(__file__).with_name("btc_validation_local_agent.py")
)
baseline = module_from_spec(BASELINE_SPEC)
BASELINE_SPEC.loader.exec_module(baseline)

PROFILE_DEFAULTS = {
    "slots": baseline.SLOTS,
    "context_per_slot": baseline.CONTEXT_PER_SLOT,
    "max_attempts": 2,
    "chat_template_kwargs": {"enable_thinking": False},
    "reasoning": "off",
    "reasoning_budget": 0,
    "message_layout": "system_user",
}
PROFILE_REQUIRED = {"model_id", "repository", "revision", "model_path", "weights_sha256"}
PROFILE_METADATA = {"base_model", "display_name", "model_card"}
PROFILE_OPTIONAL = set(PROFILE_DEFAULTS) | PROFILE_METADATA | {
    "bytes", "chat_template_sha256", "chat_template_file", "embedded_chat_template_sha256", "startup_timeout_seconds",
}
RETRY_HTTP_STATUSES = {429, *range(500, 600)}
TRANSPORT_ERRORS = (OSError, HTTPException)


def load_profile(profile_path, assets_dir):
    declared = json.loads(profile_path.read_bytes(), object_pairs_hook=baseline.unique_fields)
    if not isinstance(declared, dict) or not PROFILE_REQUIRED <= set(declared) <= PROFILE_REQUIRED | PROFILE_OPTIONAL:
        raise ValueError(f"Profile fields must include exactly these required keys plus optional controls: {sorted(PROFILE_REQUIRED)}")
    profile = {**PROFILE_DEFAULTS, **declared}
    for field in PROFILE_REQUIRED | ((PROFILE_METADATA | {"chat_template_file"}) & profile.keys()):
        if not isinstance(profile[field], str) or not profile[field].strip():
            raise ValueError(f"{field} must be a nonempty string")
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", profile["model_id"]):
        raise ValueError("model_id must contain only letters, numbers, and ._/-")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", profile["revision"]):
        raise ValueError("revision must pin a complete lowercase commit hash")
    for field in {"weights_sha256", "chat_template_sha256", "embedded_chat_template_sha256"} & profile.keys():
        if not isinstance(profile[field], str) or not re.fullmatch(r"[0-9a-f]{64}", profile[field]):
            raise ValueError(f"{field} must pin a complete lowercase SHA-256 hash")
    for field, lower, upper in (("slots", 1, 16), ("context_per_slot", 512, 8192), ("max_attempts", 1, 2),
                                ("reasoning_budget", -1, baseline.MAX_TOKENS)):
        if type(profile[field]) is not int or not lower <= profile[field] <= upper:
            raise ValueError(f"{field} must be an integer in [{lower}, {upper}]")
    if profile["reasoning"] not in ("off", "auto", "on"):
        raise ValueError("reasoning must be off, auto, or on")
    if profile["message_layout"] not in ("system_user", "user_only"):
        raise ValueError("message_layout must be system_user or user_only")
    if not isinstance(profile["chat_template_kwargs"], dict):
        raise ValueError("chat_template_kwargs must be a JSON object")
    if "bytes" in profile and (type(profile["bytes"]) is not int or profile["bytes"] <= 0):
        raise ValueError("bytes must be a positive integer")
    if "startup_timeout_seconds" in profile:
        timeout = profile["startup_timeout_seconds"]
        if type(timeout) is not int or not 45 <= timeout <= 240:
            raise ValueError("Startup timeout must be between 45 and 240 seconds")
    baseline.canonical(profile["chat_template_kwargs"])
    model_path = Path(profile["model_path"])
    base_path = assets_dir if assets_dir is not None else profile_path.parent
    template_path = None
    if "chat_template_file" in profile:
        if not {"chat_template_sha256", "embedded_chat_template_sha256"} <= set(profile):
            raise ValueError("A chat template override must record both override and model-native SHA-256 pins")
        template_path = profile_path.parent / profile["chat_template_file"]
    return profile, (base_path / model_path), template_path, baseline.digest_path(profile_path)


def frozen_features(row):
    features = baseline.features_of(row)
    if features != row["features"]:
        raise ValueError("Shared standardized features must already be quantized to eight decimal places")
    return features


def forecast_jobs(packets, profile):
    if not isinstance(packets, list) or not packets:
        raise ValueError("The frozen packet file must contain a nonempty JSON array")
    fixed = packets[0]["fixed_training"]
    if set(fixed) != {"feature_names", "examples"} or fixed["feature_names"] != baseline.FEATURE_NAMES:
        raise ValueError("Unexpected frozen training context or feature order")
    examples = []
    for example in fixed["examples"]:
        if set(example) != {"features", "return_bps"} or type(example["return_bps"]) is not int:
            raise ValueError("Each frozen training example requires six features and one integer-bp label")
        examples.append({"features": frozen_features(example), "return_bps": example["return_bps"]})
    if len(examples) != 12:
        raise ValueError("Expected the same twelve TRAIN examples as the reference forecaster")
    jobs = []
    for packet in packets:
        if set(packet) != {"feature_date", "features", "fixed_training"} or packet["fixed_training"] != fixed:
            raise ValueError("Each packet must contain one current row and the identical frozen training context")
        day = packet["feature_date"]
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("feature_date must be a canonical ISO calendar date")
        user = {"feature_names": baseline.FEATURE_NAMES, "training_examples": examples,
                "current_features_to_forecast": frozen_features(packet)}
        data = baseline.canonical(user).decode("ascii")
        if profile["message_layout"] == "user_only":
            messages = [{"role": "user", "content": f"{baseline.SYSTEM}\n\n{data}"}]
        else:
            messages = [{"role": "system", "content": baseline.SYSTEM}, {"role": "user", "content": data}]
        payload = baseline.canonical({
            "model": profile["model_id"], "temperature": 0, "seed": 17,
            "max_tokens": baseline.MAX_TOKENS, "cache_prompt": True,
            "chat_template_kwargs": profile["chat_template_kwargs"],
            "response_format": {"type": "json_schema", "schema": baseline.SCHEMA},
            "messages": messages,
        })
        jobs.append((day, payload))
    dates = [day for day, _ in jobs]
    if dates != sorted(set(dates)):
        raise ValueError("Forecast packets must have unique, ascending dates")
    return jobs, examples


def runtime_flags(profile):
    return [
        "--parallel", str(profile["slots"]), "--ctx-size", str(profile["slots"] * profile["context_per_slot"]),
        "--device", "MTL0", "--n-gpu-layers", "all", "--threads", "4",
        "--jinja", "--offline", "--no-webui", "--no-warmup", "--fit", "off",
        "--flash-attn", "on", "--batch-size", "512", "--ubatch-size", "256",
        "--no-context-shift", "--cache-ram", "0", "--verbosity", "5",
        "--reasoning", profile["reasoning"], "--reasoning-budget", str(profile["reasoning_budget"]),
    ]


def wait_for_runtime(port, key, process, timeout):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Pinned llama-server exited during startup ({process.returncode})")
        try:
            if baseline.request(port, key, "/health", timeout=1)[0] == 200:
                return
        except TRANSPORT_ERRORS:
            pass
        sleep(0.2)
    raise RuntimeError("Pinned llama-server readiness timeout")


@contextmanager
def run_server(profile, model_path, template_path, engine_assets, output, flags):
    archive = engine_assets / baseline.MODEL["engine_archive"]
    if "bytes" in profile and model_path.stat().st_size != profile["bytes"]:
        raise ValueError("Weights differ from the frozen profile byte count")
    if baseline.digest_path(model_path) != profile["weights_sha256"]:
        raise ValueError("Weights differ from the frozen profile SHA-256 pin")
    if baseline.digest_path(archive) != baseline.MODEL["engine_archive_sha256"]:
        raise ValueError("llama.cpp archive differs from the baseline SHA-256 pin")
    with TemporaryDirectory(prefix="sw-btc-expanded-agent-") as folder:
        with tarfile.open(archive, "r:gz") as contents:
            contents.extractall(folder, filter="data")
        server = Path(folder) / "llama-b12721/llama-server"
        if baseline.digest_path(server) != baseline.MODEL["engine_server_sha256"]:
            raise ValueError("llama-server differs from the baseline SHA-256 pin")
        template_flags = []
        if template_path is not None:
            template_bytes = template_path.read_bytes()
            if sha256(template_bytes).hexdigest() != profile["chat_template_sha256"]:
                raise ValueError("Chat template override differs from its frozen SHA-256 pin")
            verified_template = Path(folder) / "pinned_chat_template.jinja"
            verified_template.write_bytes(template_bytes)
            template_flags = ["--chat-template-file", str(verified_template)]
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        key = secrets.token_urlsafe(24)
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith(("DYLD_", "GGML_", "LLAMA_", "HF_", "HUGGING_FACE_"))}
        command = [str(server), "--host", "127.0.0.1", "--port", str(port), "--model", str(model_path),
                   "--alias", profile["model_id"], *flags, *template_flags, "--api-key", key]
        with (output / "runtime.log").open("wb") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=environment)
            try:
                wait_for_runtime(port, key, process, profile.get("startup_timeout_seconds", 45))
                status, raw = baseline.request(port, key, "/props")
                if status != 200:
                    raise RuntimeError(f"Cannot verify local runtime properties (HTTP {status})")
                properties = json.loads(raw, object_pairs_hook=baseline.unique_fields)
                template = properties["chat_template"]
                if not isinstance(template, str) or not template:
                    raise ValueError("Local runtime did not return an active embedded template")
                template_hash = sha256(template.encode()).hexdigest()
                if profile.get("chat_template_sha256", template_hash) != template_hash:
                    raise ValueError("Active embedded chat template differs from the profile SHA-256 pin")
                slots = properties["total_slots"]
                context = properties["default_generation_settings"]["n_ctx"]
                if slots != profile["slots"] or context != profile["context_per_slot"]:
                    raise ValueError("Runtime slot or context configuration differs from the frozen profile")
                runtime_log = (output / "runtime.log").read_text(errors="replace")
                if "using device MTL0" not in runtime_log or "offloading" not in runtime_log:
                    raise RuntimeError("Configured Metal offload did not appear in the runtime log")
                write_json(output / "runtime.json", {
                    "chat_template_sha256": template_hash, "slots": slots, "context_per_slot": context,
                    "chat_template_source": "pinned_override" if template_path else "model_embedded",
                    "device": "MTL0", "weights_sha256": profile["weights_sha256"],
                    "engine_server_sha256": baseline.MODEL["engine_server_sha256"],
                })
                yield port, key
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


def decode_response(raw, profile):
    envelope = json.loads(raw, object_pairs_hook=baseline.unique_fields)
    choice, = envelope["choices"]
    if envelope["model"] != profile["model_id"] or choice["finish_reason"] != "stop":
        raise ValueError("Unexpected model alias or generation stop")
    message = choice["message"]
    if message.get("reasoning_content") or message.get("tool_calls"):
        raise ValueError("Unexpected reasoning or tool calls")
    usage = envelope["usage"]
    prompt_tokens, completion_tokens = usage["prompt_tokens"], usage["completion_tokens"]
    if (type(prompt_tokens) is not int or type(completion_tokens) is not int
            or not 0 < prompt_tokens <= profile["context_per_slot"] - baseline.MAX_TOKENS
            or not 0 < completion_tokens <= baseline.MAX_TOKENS
            or usage["total_tokens"] != prompt_tokens + completion_tokens):
        raise ValueError("Unexpected token accounting or inadequate declared context")
    result = json.loads(message["content"], object_pairs_hook=baseline.unique_fields)
    if not isinstance(result, dict) or list(result) != ["return_bps"]:
        raise ValueError("Unexpected forecast JSON fields")
    bps = result["return_bps"]
    if bps is not None and type(bps) is not int:
        raise ValueError("Forecast must be integer basis points or null")
    return {"status": "abstained" if bps is None else "ok", "prediction_bps": bps,
            "prediction": None if bps is None else bps / 10000, "usage": usage}


def forecast_attempt(port, key, profile, day, payload, attempt):
    row = {"feature_date": day, "attempt": attempt, "request_sha256": sha256(payload).hexdigest(),
           "request_json": payload.decode("ascii"), "status": "runtime_failure", "prediction": None}
    start = monotonic()
    retryable = False
    try:
        http_status, raw = baseline.request(port, key, "/v1/chat/completions", payload)
        row.update(http_status=http_status, response_sha256=sha256(raw).hexdigest())
        try:
            row["response_body"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            row["response_body_base64"] = b64encode(raw).decode("ascii")
        retryable = http_status in RETRY_HTTP_STATUSES
        if http_status == 200:
            row["status"] = "invalid_response"
            row.update(decode_response(raw, profile))
    except TRANSPORT_ERRORS as error:
        retryable = True
        row["error"] = f"{type(error).__name__}: {error}"
    except (OverflowError, KeyError, TypeError, ValueError) as error:
        row["error"] = f"{type(error).__name__}: {error}"
    row["elapsed_seconds"] = monotonic() - start
    return row, retryable


def append_record(stream, value):
    stream.write(baseline.canonical(value) + b"\n")
    stream.flush()
    os.fsync(stream.fileno())


def write_json(path, value):
    with path.open("xb") as stream:
        append_record(stream, value)


def predict_rows(packets_path, profile_path, output, *, assets_dir=None, engine_assets=baseline.DEFAULT_ASSETS):
    profile, model_path, template_path, profile_hash = load_profile(profile_path, assets_dir)
    packet_bytes = packets_path.read_bytes()
    packets = json.loads(packet_bytes, object_pairs_hook=baseline.unique_fields)
    jobs, examples = forecast_jobs(packets, profile)
    flags = runtime_flags(profile)
    output.mkdir(parents=True)
    write_json(output / "method.json", {
        "method": "offline_local_llm_train_few_shot_btc_next_utc_day_oc_v1",
        "model": {**profile, "model_path": model_path.name},
        "profile_sha256": profile_hash, "agent_packets_sha256": sha256(packet_bytes).hexdigest(),
        "engine_archive_sha256": baseline.MODEL["engine_archive_sha256"],
        "code_sha256": baseline.digest_path(Path(__file__)),
        "baseline_adapter_sha256": baseline.digest_path(Path(baseline.__file__)),
        "configuration": flags, "max_tokens": baseline.MAX_TOKENS, "temperature": 0, "seed": 17,
        "timeout_seconds": baseline.TIMEOUT_SECONDS, "system_prompt": baseline.SYSTEM,
        "unit": "decimal return; 1 basis point = 0.0001", "schema": baseline.SCHEMA,
        "feature_names": baseline.FEATURE_NAMES, "examples": examples, "predictions_expected": len(jobs),
        "prompt_contains_date": False, "prompt_contains_other_validation_rows": False,
        "retry_http_statuses": [429, "500-599"],
    })
    lock = Lock()
    answers = {}
    start = monotonic()
    try:
        with run_server(profile, model_path, template_path, engine_assets, output, flags) as (port, key), \
                (output / "agent_calls.jsonl").open("xb") as calls, \
                (output / "agent_attempts.jsonl").open("xb") as attempts, \
                ThreadPoolExecutor(max_workers=profile["slots"]) as pool:
            def predict(job):
                day, payload = job
                for attempt in range(1, profile["max_attempts"] + 1):
                    row, retryable = forecast_attempt(port, key, profile, day, payload, attempt)
                    retry_scheduled = retryable and attempt < profile["max_attempts"]
                    with lock:
                        append_record(attempts, {**row, "retry_scheduled": retry_scheduled})
                    if not retry_scheduled:
                        return row

            for index, row in enumerate(pool.map(predict, jobs), start=1):
                append_record(calls, row)
                answers[row["feature_date"]] = {"prediction": row["prediction"], "status": row["status"]}
                if index % 25 == 0 or index == len(jobs):
                    print(f"{profile['model_id']}: {index}/{len(jobs)} forecast records", flush=True)
        write_json(output / "agent_predictions.json", answers)
    except (OSError, HTTPException, RuntimeError, KeyError, TypeError, ValueError) as error:
        write_json(output / "runtime_failure.json", {
            "phase": "forecast" if (output / "runtime.json").exists() else "startup",
            "completed_rows": len(answers), "error": f"{type(error).__name__}: {error}",
            "wall_seconds": monotonic() - start,
        })
        raise
    write_json(output / "run_summary.json", {
        "wall_seconds": monotonic() - start, "completed_rows": len(answers),
        "status_counts": {status: sum(row["status"] == status for row in answers.values())
                          for status in ("ok", "abstained", "invalid_response", "runtime_failure")},
    })
    return answers


def main():
    parser = argparse.ArgumentParser(description="Offline matched next-UTC-day BTC return forecasting")
    parser.add_argument("--packets", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--assets-dir", type=Path)
    parser.add_argument("--engine-assets-dir", type=Path, default=baseline.DEFAULT_ASSETS)
    args = parser.parse_args()
    predict_rows(args.packets, args.profile, args.output_dir, assets_dir=args.assets_dir,
                 engine_assets=args.engine_assets_dir)


if __name__ == "__main__":
    main()
