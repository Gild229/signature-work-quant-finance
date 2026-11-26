from datetime import UTC, datetime
from hashlib import file_digest, sha256
import json
from pathlib import Path
import subprocess


PROJECT = Path("/Users/lyc1z/Documents/ChatGPT/SW")
ROOT = PROJECT / "evidence/restart_20261009"
OUTPUT = ROOT / "polymarket_nov24_shared_input_token_capacity_20261126"
TOKENIZER = Path("/tmp/sw-meeting-demo.Vx6bGg4a/llama_cpp/llama-b12721/llama-tokenize")
TOKENIZER_SHA = "00596d0831d8a83557013acad7426a9b1308537422a526c0716dc36fd342e16d"
TEMPLATE_SHA = "b9b66f04c64fbb8695cf5b35c37780efd0b8e0829fbfe3e30fafb9f469b7d30e"
AGENT = PROJECT / "work/polymarket_observed_development_20261126/agent"
METHOD_SHA = "79d27c8918f5fb92efb6a5d4ed75e4641837e6581f9662f36bae3a071287cae2"
SYSTEM = "This request checks formatting and token capacity for a JSON archive packet."
TEMPLATE_DATE = "26 November 2026"


def bytes_sha(payload):
    return sha256(payload).hexdigest()


def digest_file(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def load_bound(path, receipt_path, bindings):
    data, receipt_data = path.read_bytes(), receipt_path.read_bytes()
    key = str(path.relative_to(receipt_path.parent))
    digest = bytes_sha(data)
    if json.loads(receipt_data)["files_sha256"][key] != digest:
        raise ValueError(f"Input file differs from receipt: {path}")
    bindings.update({str(path): digest, str(receipt_path): bytes_sha(receipt_data)})
    return data


def rendered(content, system):
    prefix = ("<|im_start|>system\n## Metadata\n\nKnowledge Cutoff Date: June 2025\n"
              f"Today Date: {TEMPLATE_DATE}\nReasoning Mode: /no_think\n\n## Custom Instructions\n\n"
              f"{system}\n\n<|im_start|>user\n")
    suffix = b"<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n"
    return prefix.encode() + content + suffix


def token_receipt(content, model):
    result = subprocess.run([str(TOKENIZER), "--offline", "-m", str(model), "--stdin", "--ids", "--no-escape"],
                            input=content, capture_output=True, check=True, timeout=45)
    tokens = json.loads(result.stdout)
    if not isinstance(tokens, list) or not all(type(token) is int and token >= 0 for token in tokens):
        raise ValueError("Unexpected native tokenizer output")
    return {"bytes": len(content), "sha256": bytes_sha(content), "tokens": len(tokens),
            "token_ids_sha256": bytes_sha(json.dumps(tokens, separators=(",", ":")).encode("ascii"))}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    bindings = {}
    method_path = AGENT / "method_receipt.json"
    method_raw = method_path.read_bytes()
    method = json.loads(method_raw)
    model = Path(method["model"]["path"])
    if (bytes_sha(method_raw) != METHOD_SHA or method["chat_template_sha256"] != TEMPLATE_SHA
            or method["reasoning_enabled"] or digest_file(TOKENIZER) != TOKENIZER_SHA
            or digest_file(model) != method["model"]["sha256"]):
        raise ValueError("Native tokenizer, model or prior method differs from the pinned assets")
    flags = method["engine_flags"]
    context, reserve = int(flags[flags.index("--ctx-size") + 1]), method["max_tokens"]
    strict_limit = context - reserve - 1
    if (context, reserve) != (57344, 384):
        raise ValueError("Unexpected earlier development runtime context configuration")
    bindings[str(method_path)] = bytes_sha(method_raw)

    reference = ROOT / "polymarket_shared_benchmark_inputs_20261125"
    prior = load_bound(reference / "inputs/event_001.json", reference / "completion.json", bindings)
    started_path = AGENT / "events/event_001/attempts/001/started.json"
    started_bytes = started_path.read_bytes()
    started = json.loads(started_bytes)
    bindings[str(started_path)] = bytes_sha(started_bytes)
    anchor = token_receipt(rendered(prior, method["system_prompt"]), model)
    if (started["method_version"] != method["method_version"] or bytes_sha(prior) != started["input_sha256"]
            or (anchor["sha256"], anchor["tokens"], anchor["token_ids_sha256"]) != (
                started["formatted_prompt_sha256"], started["prompt_tokens"], started["token_ids_sha256"])):
        raise ValueError("Offline wrapper/tokenization did not reproduce the previous native event receipt")

    rows = []
    for directory, filename in (("polymarket_nov24_shared_input_20261126", "common_market_input.json"),
                                ("polymarket_nov24_shared_market_transport_20261126", "shared_market_transport.json")):
        folder = ROOT / directory
        input_path = folder / filename
        source = load_bound(input_path, folder / "completion.json", bindings)
        raw = token_receipt(source, model)
        prompt = token_receipt(rendered(source, SYSTEM), model)
        rows.append({"input_file": str(input_path), "raw": raw, "neutral_prompt": prompt,
                     "fits_existing_context_budget": prompt["tokens"] <= strict_limit,
                     "remaining_tokens_relative_to_strict_cap": strict_limit - prompt["tokens"]})
    OUTPUT.mkdir()
    result = OUTPUT / "token_capacity_by_input.json"
    result.write_text(json.dumps(rows, indent=2, sort_keys=True) + "\n")
    completion = {"status": "offline_tokenization_verified", "recorded_at_utc": datetime.now(UTC).isoformat(),
                  "context_tokens": context, "retained_output_reserve_tokens": reserve,
                  "strict_maximum_prompt_tokens": strict_limit, "template_metadata_date": TEMPLATE_DATE,
                  "neutral_system_message": SYSTEM, "parity_anchor": anchor,
                  "native_tokenizer": {"path": str(TOKENIZER), "sha256": TOKENIZER_SHA, "build": 12721,
                                       "args": ["--offline", "-m", str(model), "--stdin", "--ids", "--no-escape"]},
                  "tokenizer_model": method["model"], "chat_template_sha256": TEMPLATE_SHA,
                  "runner_sha256": bytes_sha(Path(__file__).read_bytes()), "input_files_sha256": bindings,
                  "files_sha256": {result.name: digest_file(result)}, "tokenizer_invocations": 5,
                  "network_requests": 0, "inference_requests": 0, "settlement_outcomes_read": False,
                  "strategy_returns_calculated": False,
                  "limits": "This checks the exact development tokenizer and a neutral wrapper. No strategy prompt, generation latency or execution-readiness claim is established."}
    (OUTPUT / "completion.json").write_text(json.dumps(completion, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
