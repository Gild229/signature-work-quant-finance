# Run the local SmolLM3 benchmark for next-day BTC return forecasts.
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import file_digest, sha256
from http.client import HTTPConnection, HTTPException
import json
from math import isfinite
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic, sleep


DEFAULT_ASSETS = (Path(__file__).resolve().parents[2] / "work"
                  / "polymarket_smollm3_runtime_preservation_20261126/assets")
FEATURE_NAMES = [
    "return_oc", "range_pct", "close_location", "momentum_3d",
    "volatility_5d", "volume_surprise_5d",
]
MODEL = {
    "repository": "ggml-org/SmolLM3-3B-GGUF",
    "revision": "4965cb60b150737b68a0408c36aeefb65078f894",
    "file": "SmolLM3-Q4_K_M.gguf",
    "weights_sha256": "8334b850b7bd46238c16b0c550df2138f0889bf433809008cc17a8b05761863e",
    "engine_archive": "llama-b12721-bin-macos-arm64.tar.gz",
    "engine_archive_sha256": "e7556f473f84b03dbca8860b00da3cbc98ea5f54e7d30a4690311c5007c38b2e",
    "engine_server_sha256": "685941b8df982e4e205fd20492f9aaa9418f2d1224ba3d311a686abd0edb0439",
    "chat_template_sha256": "b9b66f04c64fbb8695cf5b35c37780efd0b8e0829fbfe3e30fafb9f469b7d30e",
}
METHOD = "smollm3_3b_train_few_shot_btc_next_utc_day_oc_v1"
ALIAS = "sw-btc-validation-smollm3"
SLOTS = 4
CONTEXT_PER_SLOT = 2048
TIMEOUT_SECONDS = 45
MAX_TOKENS = 32
SYSTEM = (
    "Make one point forecast of the next UTC day's open-to-close return on Binance BTCUSDT spot. "
    "The target is 10000 times (next UTC daily close divided by next UTC daily open minus one). "
    "Return the signed number of basis points as a JSON integer field return_bps, rounded to the nearest integer. "
    "Use only the supplied standardized features and labeled training examples for this prediction, and do not infer the date. "
    "The six feature definitions in order are: the current day's open-to-close return; high-minus-low divided by open; "
    "the close's centered position within the daily high-low range; three-day closing-price momentum; "
    "five-day volatility of close-to-close returns; current volume divided by its prior five-day average minus one. "
    "Features were standardized using training data only, so zero denotes the training mean, not zero raw return. "
    "All example targets are actual training returns in basis points, given as illustrations rather than fixed rules. "
    "Return only a JSON object with the key return_bps and an integer value or null if you abstain."
)
SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["return_bps"],
    "properties": {"return_bps": {"type": ["integer", "null"]}},
}


def canonical(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest_path(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys in model response")
    return result


def request(port, key, path, payload=None, timeout=TIMEOUT_SECONDS):
    with closing(HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        connection.request("GET" if payload is None else "POST", path, body=payload,
                           headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("Local runtime response exceeds 65536 bytes")
        return response.status, raw


def wait_ready(port, key, process):
    deadline = monotonic() + 45
    while monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Pinned llama-server exited during startup ({process.returncode})")
        try:
            if request(port, key, "/health", timeout=1)[0] == 200:
                return
        except (OSError, HTTPException):
            pass
        sleep(0.2)
    raise RuntimeError("Pinned llama-server readiness timeout")


@contextmanager
def local_runtime(output):
    assets = Path(os.environ.get("SW_BTC_AGENT_ASSET_DIR", DEFAULT_ASSETS))
    model = assets / MODEL["file"]
    archive = assets / MODEL["engine_archive"]
    if (digest_path(model) != MODEL["weights_sha256"]
            or digest_path(archive) != MODEL["engine_archive_sha256"]):
        raise ValueError("Archived weights or llama.cpp distribution differ from their SHA-256 pins")
    with TemporaryDirectory(prefix="sw-btc-validation-agent-") as folder:
        with tarfile.open(archive, "r:gz") as contents:
            contents.extractall(folder, filter="data")
        server = Path(folder) / "llama-b12721/llama-server"
        if digest_path(server) != MODEL["engine_server_sha256"]:
            raise ValueError("llama-server differs from its SHA-256 pin")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        flags = [
            "--parallel", str(SLOTS), "--ctx-size", str(SLOTS * CONTEXT_PER_SLOT),
            "--device", "MTL0", "--n-gpu-layers", "all", "--threads", "4",
            "--jinja", "--offline", "--no-webui", "--no-warmup", "--fit", "off",
            "--flash-attn", "on", "--batch-size", "512", "--ubatch-size", "256",
            "--no-context-shift", "--cache-ram", "0", "--verbosity", "5",
        ]
        key = secrets.token_urlsafe(24)
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith(("DYLD_", "GGML_", "LLAMA_"))}
        command = [str(server), "--host", "127.0.0.1", "--port", str(port), "--model", str(model),
                   "--alias", ALIAS, *flags, "--api-key", key]
        with (output / "runtime.log").open("wb") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=environment)
            try:
                wait_ready(port, key, process)
                status, raw = request(port, key, "/props")
                if status != 200:
                    raise RuntimeError(f"Cannot check local runtime properties (HTTP {status})")
                props = json.loads(raw)
                if sha256(props["chat_template"].encode()).hexdigest() != MODEL["chat_template_sha256"]:
                    raise ValueError("Actual chat template differs from its SHA-256 pin")
                if props.get("total_slots") != SLOTS or props["default_generation_settings"]["n_ctx"] != CONTEXT_PER_SLOT:
                    raise ValueError("Runtime slot/context configuration differs from the declared method")
                runtime_log = (output / "runtime.log").read_text(errors="replace")
                if "using device MTL0" not in runtime_log or "offloading" not in runtime_log:
                    raise RuntimeError("Declared Metal offload was not observed in the runtime log")
                yield port, key, flags
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


def features_of(row):
    values = row["features"]
    if len(values) != len(FEATURE_NAMES) or not all(type(v) in (int, float) and isfinite(v) for v in values):
        raise ValueError("Expected six finite standardized numeric inputs per row")
    return [round(float(v), 8) for v in values]


def request_body(features, examples):
    user = {"feature_names": FEATURE_NAMES, "training_examples": examples,
            "current_features_to_forecast": features}
    return canonical({
        "model": ALIAS, "temperature": 0, "seed": 17, "max_tokens": MAX_TOKENS, "cache_prompt": True,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "schema": SCHEMA},
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": canonical(user).decode("ascii")}],
    })


def decode_reply(raw):
    envelope = json.loads(raw, object_pairs_hook=unique_fields)
    choice, = envelope["choices"]
    if envelope["model"] != ALIAS or choice["finish_reason"] != "stop":
        raise ValueError("Unexpected model alias or generation stop")
    message = choice["message"]
    if message.get("reasoning_content") or message.get("tool_calls"):
        raise ValueError("Unexpected reasoning or tool calls")
    usage = envelope["usage"]
    prompt_tokens, completion_tokens = usage["prompt_tokens"], usage["completion_tokens"]
    if (type(prompt_tokens) is not int or type(completion_tokens) is not int
            or not 0 < prompt_tokens <= CONTEXT_PER_SLOT - MAX_TOKENS
            or not 0 < completion_tokens <= MAX_TOKENS
            or usage["total_tokens"] != prompt_tokens + completion_tokens):
        raise ValueError("Unexpected token accounting or inadequate declared context")
    result = json.loads(message["content"], object_pairs_hook=unique_fields)
    if not isinstance(result, dict) or list(result) != ["return_bps"]:
        raise ValueError("Unexpected forecast JSON fields")
    basis_points = result["return_bps"]
    if basis_points is not None and type(basis_points) is not int:
        raise ValueError("Forecast must be integer basis points or null")
    return basis_points, usage


def forecast(port, key, date, payload):
    row = {"feature_date": date, "request_sha256": sha256(payload).hexdigest(),
           "request_json": payload.decode("ascii"), "status": "runtime_failure", "prediction": None}
    start = monotonic()
    try:
        status, raw = request(port, key, "/v1/chat/completions", payload)
        row.update(http_status=status, response_sha256=sha256(raw).hexdigest(),
                   response_body=raw.decode("utf-8", errors="replace"))
        if status == 200:
            row["status"] = "invalid_response"
            bps, usage = decode_reply(raw)
            row.update(status="abstained" if bps is None else "ok", prediction_bps=bps,
                       prediction=None if bps is None else bps / 10000, usage=usage)
    except (OSError, HTTPException, OverflowError, KeyError, TypeError, ValueError) as error:
        row["error"] = str(error)
    row["elapsed_seconds"] = monotonic() - start
    return row


def predict_rows(packets, output_dir):
    packets = list(packets)
    if not packets:
        raise ValueError("No forecast packets supplied")
    fixed = packets[0]["fixed_training"]
    if set(fixed) != {"feature_names", "examples"} or list(fixed["feature_names"]) != FEATURE_NAMES:
        raise ValueError("Unexpected fixed training context")
    examples = []
    for row in fixed["examples"]:
        if set(row) != {"features", "return_bps"} or type(row["return_bps"]) is not int:
            raise ValueError("Expected an integer bp training label")
        examples.append({"features": features_of(row), "return_bps": row["return_bps"]})
    jobs = []
    for row in packets:
        if set(row) != {"feature_date", "features", "fixed_training"} or row["fixed_training"] != fixed:
            raise ValueError("Each request must carry the identical fixed TRAIN context and one current feature row")
        date = row["feature_date"]
        if not isinstance(date, str) or not date:
            raise ValueError("Expected a nonempty string feature_date")
        jobs.append((date, request_body(features_of(row), examples)))
    if len({date for date, _ in jobs}) != len(jobs):
        raise ValueError("Duplicate forecast date")

    output = Path(output_dir)
    output.mkdir(parents=True)
    answers = {}
    with local_runtime(output) as (port, key, flags):
        manifest = {"method": METHOD, "model": MODEL, "configuration": flags, "slots": SLOTS,
                    "max_tokens": MAX_TOKENS, "temperature": 0, "seed": 17,
                    "timeout_seconds": TIMEOUT_SECONDS, "system_prompt": SYSTEM,
                    "unit": "decimal return; 1 basis point = 0.0001",
                    "schema": SCHEMA, "feature_names": FEATURE_NAMES, "examples": examples,
                    "code_sha256": digest_path(Path(__file__)),
                    "prompt_contains_date": False, "prompt_contains_other_validation_rows": False,
                    "predictions_expected": len(jobs)}
        (output / "method.json").write_bytes(canonical(manifest) + b"\n")
        with ThreadPoolExecutor(max_workers=SLOTS) as pool, (output / "agent_calls.jsonl").open("wb") as log:
            for index, row in enumerate(pool.map(lambda job: forecast(port, key, *job), jobs), start=1):
                log.write(canonical(row) + b"\n")
                log.flush()
                os.fsync(log.fileno())
                answers[row["feature_date"]] = {"prediction": row["prediction"], "status": row["status"]}
                if index % 25 == 0 or index == len(jobs):
                    print(f"Agent forecast records: {index}/{len(jobs)}", flush=True)
    return answers


def main():
    parser = argparse.ArgumentParser(description="Offline, date-blind SmolLM3 next-day BTC return forecaster")
    parser.add_argument("--packets", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    with args.packets.open(encoding="utf-8") as stream:
        packets = [json.loads(line) for line in stream if line.strip()]
    answers = predict_rows(packets, args.output_dir)
    (args.output_dir / "agent_predictions.json").write_bytes(canonical(answers) + b"\n")


if __name__ == "__main__":
    main()
