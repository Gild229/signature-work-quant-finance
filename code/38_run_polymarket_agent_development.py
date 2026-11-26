import argparse
from collections import Counter
from datetime import UTC, datetime
import fcntl
from hashlib import sha256
from pathlib import Path
import runpy
import secrets
import socket
import subprocess
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


HERE = Path(__file__).parent
native = runpy.run_path(str(HERE / "35_check_polymarket_native_context.py"))
pairing = runpy.run_path(str(HERE / "37_validate_polymarket_development_arms.py"))
strict_json = native["strict_json"]
canonical = native["canonical"]
METHOD_ID = "smollm3_archive_price_flow_development"
MODEL_ALIAS = "sw-development-smollm3"
CONTEXT = 57344
MAX_TOKENS = 384
SEED = 17
INSTRUCTION = (
    "You are a probability forecaster for BTC threshold contracts in a historical development replay. "
    "For each case estimate the probability of a YES settlement. The reference_open_seconds_from_cutoff "
    "field denotes the open of the reference one-minute Binance BTCUSDT candle. YES settles only when "
    "that candle's final closing price is strictly greater than strike_usdt. "
    "The data are archived Polymarket fills before a common cutoff. Each row represents an occupied second. "
    "Use observation_columns to interpret the arrays. seconds_from_cutoff is negative before the cutoff. "
    "The weighted event price is the observed YES-side price on a 0 to 1 scale; it is an imperfect proxy. "
    "Consider recency, price movement, and notional flow when estimating from observed fills. "
    "Use only the supplied packet. Do not infer the historical date or rely on outside knowledge. "
    "Return an object containing each exact case_id as a key. A numeric value is an integer in basis points: "
    "0 means 0 percent, 5000 means 50 percent, and 10000 means 100 percent. "
    "Use null for a case whose observations array is empty. Return only the requested JSON object."
)


def now():
    return datetime.now(UTC).isoformat()


def digest(data):
    return sha256(data).hexdigest()


def save(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(canonical(data) + b"\n")
    temporary.replace(path)


def event_request(document, cases):
    properties = {
        case["case_id"]: {"type": "integer", "minimum": 0, "maximum": 10000}
        if case["observations"] else {"type": "null"} for case in cases
    }
    schema = {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}
    return {
        "model": MODEL_ALIAS, "seed": SEED, "temperature": 0, "max_tokens": MAX_TOKENS,
        "cache_prompt": False, "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "schema": schema},
        "messages": [{"role": "system", "content": INSTRUCTION},
                     {"role": "user", "content": document.decode("utf-8")}],
    }


def prompt_tokens(origin, key, body):
    prompt = native["api"](origin, key, "/apply-template", body)["prompt"]
    if body["messages"][1]["content"] not in prompt:
        raise ValueError("Formatted prompt did not preserve the exact event packet")
    tokens = native["api"](origin, key, "/tokenize",
                           {"content": prompt, "add_special": True, "parse_special": True})["tokens"]
    if len(tokens) + MAX_TOKENS >= CONTEXT:
        raise ValueError("The complete event with its response reserve exceeds the local context")
    return len(tokens), digest(prompt.encode("utf-8")), digest(canonical(tokens))


def completion(origin, key, body):
    request = Request(origin + "/v1/chat/completions", data=canonical(body), headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + key,
    })
    with build_opener(ProxyHandler({})).open(request, timeout=3600) as response:
        return response.read()


def parse_answer(response, expected_tokens, cases):
    choice, = response["choices"]
    if choice["finish_reason"] != "stop" or response["usage"]["prompt_tokens"] != expected_tokens:
        raise ValueError("Response stopped early or model token usage disagrees with the full prompt")
    values = strict_json(choice["message"]["content"])
    if not isinstance(values, dict) or values.keys() != {case["case_id"] for case in cases}:
        raise ValueError("Response keys differ from the exact case roster")
    for case in cases:
        value = values[case["case_id"]]
        if case["observations"]:
            if type(value) is not int or not 0 <= value <= 10000:
                raise ValueError("An observed case needs an integer probability in basis points")
        elif value is not None:
            raise ValueError("An unobserved case must explicitly abstain")
    return values


def run_event(entry, document, cases, method_version, ledger, args, origin, key):
    event = args.output / "events" / Path(entry["file"]).stem
    event.mkdir(parents=True, exist_ok=True)
    event_file = event / "event_output.json"
    if event_file.exists():
        exported = strict_json(event_file.read_bytes())
        receipt = strict_json((event / "receipt.json").read_bytes())
        if (receipt["method_version"] != method_version or receipt["event_output_sha256"] != digest(event_file.read_bytes())
                or exported["input_sha256"] != entry["file_sha256"] or exported["event_group"] != entry["event_group"]):
            raise ValueError("Stored event result differs from this input or model method")
        return exported, receipt
    attempts = event / "attempts"
    attempts.mkdir(exist_ok=True)
    attempt = attempts / f"{len(list(attempts.iterdir()))+1:03d}"
    attempt.mkdir()
    body = event_request(document, cases)
    save(attempt / "request.json", body)
    tokens, prompt_sha, token_sha = prompt_tokens(origin, key, body)
    started = now()
    elapsed_from = monotonic()
    save(attempt / "started.json", {"started_at_utc": started, "input_sha256": entry["file_sha256"],
                                   "method_version": method_version, "prompt_tokens": tokens,
                                   "formatted_prompt_sha256": prompt_sha, "token_ids_sha256": token_sha})
    save(args.output / "progress.json", {"state": "running", "started_at_utc": started,
                                         "event": entry["file"], "event_date_et": entry["event_date_et"],
                                         "expected_prompt_tokens": tokens,
                                         "completed_event_files": len(list((args.output / "events").glob("*/event_output.json")))})
    print(f'{entry["file"]} started with {tokens} input tokens', flush=True)
    values, response_sha, timings, response_id, error = None, None, None, None, None
    try:
        response_bytes = completion(origin, key, body)
        (attempt / "raw_response.json").write_bytes(response_bytes)
        response_sha = digest(response_bytes)
        response = strict_json(response_bytes)
        timings, response_id = response.get("timings"), response.get("id")
        values = parse_answer(response, tokens, cases)
    except HTTPError as exc:
        (attempt / "http_error.txt").write_bytes(exc.read())
        error = {"code": "local_http_failure", "detail": str(exc)}
    except (OSError, URLError) as exc:
        error = {"code": "local_transport_failure", "detail": str(exc)}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        error = {"code": "invalid_model_response", "detail": str(exc)}
    finished = now()
    rows = []
    for case_id, condition in entry["case_to_condition"].items():
        status, reason, probability = "failed", error["code"] if error else None, None
        if values is not None:
            value = values[case_id]
            status, reason = ("abstained", "no_pre_cutoff_fill") if value is None else ("valid", None)
            probability = None if value is None else value / 10000
        rows.append({"event_group": entry["event_group"], "condition_id": condition,
                     "decision_time_utc": entry["decision_time_utc"], "input_ledger_id": ledger,
                     "arm": "agent", "method_id": METHOD_ID, "method_version": method_version,
                     "issued_at_utc": finished, "status": status, "reason_code": reason,
                     "probability": probability, "action": None})
    exported = {"event_group": entry["event_group"], "input_sha256": entry["file_sha256"], "rows": rows}
    receipt = {
        "started_at_utc": started, "finished_at_utc": finished, "elapsed_seconds": monotonic() - elapsed_from,
        "attempt": str(attempt.relative_to(args.output)), "method_version": method_version, "event": entry["file"],
        "input_sha256": entry["file_sha256"], "request_body_sha256": digest(canonical(body)),
        "raw_response_sha256": response_sha, "server_response_id": response_id, "prompt_tokens": tokens,
        "timings": timings, "status_counts": dict(Counter(row["status"] for row in rows)), "error": error,
        "event_output_sha256": digest(canonical(exported) + b"\n"),
    }
    save(event / "receipt.json", receipt)
    save(event_file, exported)
    print(f'{entry["file"]} finished {receipt["status_counts"]} in {receipt["elapsed_seconds"]:.1f}s', flush=True)
    return exported, receipt


def runtime_arguments(backend):
    device = ["--device", "MTL0", "--n-gpu-layers", "all"] if backend == "metal" else ["--n-gpu-layers", "0"]
    return [
        "--parallel", "1", "--ctx-size", str(CONTEXT), *device, "--jinja", "--offline", "--no-webui",
        "--no-warmup", "--fit", "off", "--flash-attn", "on", "--batch-size", "512", "--ubatch-size", "256",
        "--cache-type-k", "q4_0", "--cache-type-v", "q4_0", "--no-context-shift", "--cache-ram", "0",
    ]


def run(args):
    manifest, token_audit, input_receipt = native["read_inputs"](args.shared_inputs)
    ledger, expected = pairing["load_roster"](args.shared_inputs, args.bridge)
    source = strict_json(args.runtime_receipt.read_bytes())
    executable_hash, weights_hash = (native["file_sha"](path) for path in (args.server, args.model))
    if executable_hash != source["executable_sha256"] or weights_hash != token_audit["model"]["sha256"]:
        raise ValueError("Local runtime and model must match their pinned files")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    key = secrets.token_urlsafe(24)
    origin = f"http://127.0.0.1:{port}"
    config = runtime_arguments(args.backend)
    launch = ["--model", str(args.model), "--host", "127.0.0.1", "--port", str(port), "--alias", MODEL_ALIAS, *config]
    with (args.output / "runtime.log").open("ab") as log:
        server = subprocess.Popen([str(args.server), *launch, "--api-key", key], stdout=log, stderr=subprocess.STDOUT)
        try:
            native["wait_ready"](origin, key, server)
            props = native["api"](origin, key, "/props")
            if props["default_generation_settings"]["n_ctx"] != CONTEXT:
                raise ValueError("Runtime context differs from the configured capacity")
            settings = {"method_id": METHOD_ID, "model": token_audit["model"], "server_sha256": executable_hash,
                        "input_ledger_id": ledger, "runner_sha256": native["file_sha"](Path(__file__)),
                        "chat_template_sha256": digest(props["chat_template"].encode("utf-8")),
                        "system_prompt": INSTRUCTION, "engine_flags": config, "seed": SEED,
                        "temperature": 0, "max_tokens": MAX_TOKENS, "reasoning_enabled": False,
                        "output": "JSON basis points or null; development output format only", "backend": args.backend}
            version = digest(canonical(settings))
            method_receipt = {"method_version": version, **settings}
            method_path = args.output / "method_receipt.json"
            if method_path.exists() and strict_json(method_path.read_bytes()) != method_receipt:
                raise ValueError("Method inputs differ from the existing development run")
            save(method_path, method_receipt)
            save(args.output / "runtime_session.json", {"ready_at_utc": now(), "pid": server.pid,
                                                       "runtime_flags_without_secret": launch})
            result, receipts = [], []
            for entry in manifest["events"]:
                name = "inputs/" + entry["file"]
                document = (args.shared_inputs / name).read_bytes()
                if digest(document) != entry["file_sha256"] or entry["file_sha256"] != input_receipt["files_sha256"][name]:
                    raise ValueError("Event packet bytes differ from the common input ledger")
                cases = native["common"]["unpack_cases"](strict_json(document))
                if [case["case_id"] for case in cases] != list(entry["case_to_condition"]):
                    raise ValueError("Packet cases differ from the verified local mapping")
                exported, event_receipt = run_event(entry, document, cases, version, ledger, args, origin, key)
                result.append(exported)
                receipts.append(event_receipt)
            bundle = {"schema": "polymarket_offline_development_arm_v1", "input_ledger_id": ledger,
                      "arm": "agent", "evidence_class": "declared_development_output", "events": result}
            statuses, _ = pairing["validate_bundle"](bundle, "agent", ledger, expected, "probability", set())
            save(args.output / "arm_bundle.json", bundle)
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
    summary = {"state": "complete", "at_utc": now(), "method_version": version, "input_ledger_id": ledger,
               "event_groups": len(result), "status_counts": dict(Counter(statuses.values())),
               "event_receipts": receipts, "bundle_sha256": native["file_sha"](args.output / "arm_bundle.json"),
               "response_bodies_received": sum(bool(item["raw_response_sha256"]) for item in receipts),
               "settlement_outcomes_read": False, "scoring_performed": False, "formal_primary_endpoint": None,
               "runtime_exit_code": server.returncode}
    save(args.output / "completion.json", summary)
    save(args.output / "progress.json", summary)


def main():
    parser = argparse.ArgumentParser()
    for flag in ("shared-inputs", "bridge", "runtime-receipt", "server", "model", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--backend", choices=("cpu", "metal"), required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args)


if __name__ == "__main__":
    main()
