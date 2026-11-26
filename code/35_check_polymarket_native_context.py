import argparse
from hashlib import file_digest, sha256
import json
from pathlib import Path
import runpy
import secrets
import socket
import subprocess
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener


HERE = Path(__file__).parent
common = runpy.run_path(str(HERE / "34_export_polymarket_benchmark_inputs.py"))
strict_json = common["strict_json"]
canonical = common["canonical"]
PROBE_SYSTEM = "This request checks formatting and token capacity for a JSON archive packet."


def file_sha(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def api(base, key, route, payload=None):
    content = None if payload is None else canonical(payload)
    request = Request(base + route, data=content, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + key,
    })
    with build_opener(ProxyHandler({})).open(request, timeout=15) as response:
        return strict_json(response.read())


def wait_ready(base, key, process):
    deadline = monotonic() + 100
    while monotonic() < deadline and process.poll() is None:
        try:
            if api(base, key, "/health").get("status") == "ok":
                return
        except (URLError, TimeoutError):
            sleep(0.25)
    raise RuntimeError(f"Local model server did not become ready: exit={process.poll()}")


def read_inputs(root):
    receipt = strict_json((root / "completion.json").read_bytes())
    for name in ("local_pairing_manifest.json", "native_packet_tokens.json"):
        if file_sha(root / name) != receipt["files_sha256"][name]:
            raise ValueError("Input manifest or tokenizer measurements differ from the receipt")
    manifest = strict_json((root / "local_pairing_manifest.json").read_bytes())
    raw = strict_json((root / "native_packet_tokens.json").read_bytes())
    if (manifest["input_ledger_id"] != receipt["input_ledger_id"]
            or manifest["input_ledger_id"] != raw["input_manifest"]["input_ledger_id"]
            or manifest["counts"] != receipt["counts"]):
        raise ValueError("Input ledgers or counts do not match")
    return manifest, raw, receipt


def probe_packets(root, base, key, context, reserve, manifest, raw, receipt):
    rows = []
    for entry, token_audit in zip(manifest["events"], raw["events"], strict=True):
        name = entry["file"]
        document = (root / "inputs" / name).read_bytes()
        document_sha = sha256(document).hexdigest()
        if (entry["file_sha256"] != document_sha or token_audit["input_sha256"] != document_sha
                or receipt["files_sha256"]["inputs/" + name] != document_sha or name != token_audit["file"]):
            raise ValueError("Loaded packet differs from the pre-cutoff input receipt")
        cases = common["unpack_cases"](strict_json(document))
        if [case["case_id"] for case in cases] != list(entry["case_to_condition"]):
            raise ValueError("Packet case order differs from its local manifest")
        messages = [{"role": "system", "content": PROBE_SYSTEM},
                    {"role": "user", "content": document.decode("utf-8")}]
        prompt = api(base, key, "/apply-template", {"messages": messages})["prompt"]
        if document.decode("utf-8") not in prompt:
            raise ValueError("Chat formatting changed the event packet")
        tokens = api(base, key, "/tokenize", {"content": prompt, "add_special": True, "parse_special": True})["tokens"]
        if not tokens or not all(type(token) is int for token in tokens):
            raise ValueError("Local runtime returned an invalid token sequence")
        required = len(tokens) + reserve
        rows.append({
            "file": name, "input_sha256": document_sha,
            "chat_prompt_sha256": sha256(prompt.encode("utf-8")).hexdigest(),
            "token_ids_sha256": sha256(canonical(tokens)).hexdigest(),
            "raw_packet_tokens": token_audit["native_token_count"], "probe_prompt_tokens": len(tokens),
            "remaining_after_output_reserve": context - required,
        })
    return rows


def run_probe(args):
    manifest, raw, receipt = read_inputs(args.shared_inputs)
    demo = strict_json(args.runtime_receipt.read_bytes())
    if file_sha(args.server) != demo["executable_sha256"] or file_sha(args.model) != raw["model"]["sha256"]:
        raise ValueError("Runtime or weights differ from their recorded identity")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    flags = ["--model", str(args.model), "--host", "127.0.0.1", "--port", str(port), "--parallel", "1",
             "--ctx-size", str(args.context), "--n-gpu-layers", "0", "--jinja", "--offline", "--no-webui",
             "--no-warmup", "--fit", "off", "--flash-attn", "on", "--batch-size", "256", "--ubatch-size", "128",
             "--cache-type-k", "q4_0", "--cache-type-v", "q4_0"]
    base = f"http://127.0.0.1:{port}"
    key = secrets.token_urlsafe(24)
    args.output.mkdir(parents=True, exist_ok=False)
    with (args.output / "runtime.log").open("x") as log:
        process = subprocess.Popen([str(args.server), *flags, "--api-key", key], stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_ready(base, key, process)
            properties = api(base, key, "/props")
            context = properties["default_generation_settings"]["n_ctx"]
            if context != args.context:
                raise ValueError(f"Expected {args.context} tokens, got {context}")
            rows = probe_packets(args.shared_inputs, base, key, context, args.reserve, manifest, raw, receipt)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    result = {
        "input_ledger_id": manifest["input_ledger_id"], "events": rows, "context_tokens": context,
        "probe_system_message": PROBE_SYSTEM, "probe_output_reserve_tokens": args.reserve,
        "maximum_probe_prompt_tokens": max(row["probe_prompt_tokens"] for row in rows),
        "minimum_probe_prompt_tokens": min(row["probe_prompt_tokens"] for row in rows),
        "events_fitting_probe_context_with_reserve": sum(row["remaining_after_output_reserve"] >= 0 for row in rows),
        "weights_sha256": raw["model"]["sha256"], "server_sha256": demo["executable_sha256"],
        "server_flags_excluding_ephemeral_api_key": flags, "runtime_exit_code": process.returncode,
        "generation_calls": 0, "market_predictions": 0, "formal_scoring_runs": 0,
    }
    with (args.output / "context_probe.json").open("xb") as handle:
        handle.write(canonical(result) + b"\n")
    print(result["events_fitting_probe_context_with_reserve"], len(rows), result["maximum_probe_prompt_tokens"])


def main():
    parser = argparse.ArgumentParser()
    for option in ("shared-inputs", "runtime-receipt", "model", "server", "output"):
        parser.add_argument(f"--{option}", required=True, type=Path)
    parser.add_argument("--context", required=True, type=int)
    parser.add_argument("--reserve", required=True, type=int)
    args = parser.parse_args()
    if not 0 < args.reserve < args.context:
        parser.error("Reserve must be positive and smaller than the configured context")
    run_probe(args)


if __name__ == "__main__":
    main()
