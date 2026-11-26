"""Count source-tokenizer input lengths for the complete V2 development packets."""

import argparse
from collections import defaultdict
from datetime import UTC, date, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
from statistics import median
import struct

import tokenizers
import transformers
from transformers import AutoTokenizer


HERE = Path(__file__).parent
contract = runpy.run_path(str(HERE / "30_prepare_polymarket_agent_contract.py"))
fixtures = runpy.run_path(str(HERE / "31_check_polymarket_agent_contract.py"))
bridge_api = contract["bridge_tools"]
canonical_json = contract["canonical_json"]
FIXTURE_CREATION = "2026-11-25T09:00:00+00:00"
FIXTURE_DATE = date(2000, 1, 1)
CONTEXT_SCENARIOS = (8192, 16384, 32768, 65536, 131072)
ILLUSTRATIVE_OUTPUT_RESERVE = 1024
PACKED_COLUMNS = ("seconds_from_cutoff", *contract["OBSERVATION_VALUES"])


def digest(payload):
    return sha256(payload).hexdigest()


def development_envelopes(panel, bridge):
    manifest, roster = bridge_api["read_prepared"](bridge / "prediction")
    binding = manifest["binding"]
    observations_bytes, _, observations_hash = bridge_api["read_bound"](panel, "observations.jsonl")
    if observations_hash != binding["source_hashes"]["observations.jsonl"]:
        raise ValueError("Source observations differ from the sealed prediction roster")
    by_group, history = defaultdict(list), defaultdict(list)
    for row in roster:
        by_group[row["event_group"]].append(row)
    for row in bridge_api["read_rows"](observations_bytes):
        if row["event_group"] not in by_group:
            raise ValueError("Observation file contains an unbound event group")
        history[row["event_group"]].append(row)
    result = []
    for group, rows in by_group.items():
        observations = sorted(history[group], key=lambda row: (row["onchain_second"], row["condition_id"]))
        packet = {"input_ledger_id": manifest["ledger_id"], "schema": bridge_api["V2_SCHEMA"],
                  "event_group": group, "decision_time_utc": rows[0]["decision_time_utc"],
                  "decisions": rows, "observations": observations}
        result.append({"packet": packet, "packet_sha256": digest(canonical_json(packet))})
    seed = contract["load_packet"](bridge)
    if seed not in result or len(result) != binding["counts"]["event_groups"]:
        raise ValueError("Rebuilt packets differ from the previously sealed packet or event counts")
    return result, manifest["ledger_id"]


def pack_observation_rows(request):
    """Build a sizing candidate that declares the observation columns once."""
    native = request["input"]
    packed = {**native, "observation_columns": list(PACKED_COLUMNS), "cases": []}
    for case in native["cases"]:
        series = case["observations"]
        if any(set(row) != set(PACKED_COLUMNS) for row in series):
            raise ValueError("Compact transcript cannot safely represent these observation fields")
        packed["cases"].append({**case, "observations": [[row[key] for key in PACKED_COLUMNS] for row in series]})

    # Verify each value and its JSON representation after a serialize/parse round trip.
    recovered = contract["strict_json"](canonical_json(packed))
    columns = recovered.pop("observation_columns")
    for case in recovered["cases"]:
        case["observations"] = [dict(zip(columns, row, strict=True)) for row in case["observations"]]
    if canonical_json(recovered) != canonical_json(native):
        raise ValueError("Compact transcript failed the exact round trip")

    probe_seed = {"source_request_id": request["request_id"], "layout": "columnar_sizing_fixture_v1", "input": packed}
    return {"request_id": digest(canonical_json(probe_seed)), "input": packed}


def build_fixture_messages(envelope, layout):
    """Use the same full request serialization and an artificial prompt in both modes."""
    requests = {}
    for kind in ("probability", "action"):
        method = fixtures["fixture_method"](kind)
        request, _ = contract["build_request"](envelope, method, fixtures["INSTRUCTIONS"], FIXTURE_CREATION)
        if layout == "columnar":
            request = pack_observation_rows(request)
        text = canonical_json(request).decode("utf-8")
        requests[kind] = ([{"role": "user", "content": text}], text)
    return requests


def load_profile(artifact_root, entry):
    folder = artifact_root / entry["local_name"]
    for asset in entry["original_model"]["assets"]:
        if digest((folder / asset["file"]).read_bytes()) != asset["sha256"]:
            raise ValueError(f"Original tokenizer artifact drift: {asset['file']}")
    repository_template = (folder / "gguf_reported_template.jinja").read_bytes()
    if digest(repository_template) != entry["gguf_repository_summary"]["reported_template_sha256"]:
        raise ValueError("Repository-reported GGUF template drift")
    config = json.loads((folder / "config.json").read_bytes())
    tokenizer = AutoTokenizer.from_pretrained(folder, local_files_only=True, use_fast=True,
                                              trust_remote_code=False)
    if not tokenizer.is_fast or not isinstance(tokenizer.chat_template, str):
        raise ValueError("A pinned fast tokenizer and explicit native chat template are required")
    return tokenizer, config, {"original_publisher": tokenizer.chat_template,
                               "gguf_repository_reported": repository_template.decode("utf-8")}


def render_and_count(tokenizer, template, thinking, messages, text, check_token_parity):
    options = {"chat_template": template, "add_generation_prompt": True,
               "enable_thinking": thinking, "strftime_now": FIXTURE_DATE.strftime}
    rendered = tokenizer.apply_chat_template(messages, tokenize=False, **options)
    if text not in rendered:
        raise ValueError("Template dropped or modified the full request")
    ids = tokenizer.encode(rendered, add_special_tokens=False, truncation=False, verbose=False)
    if check_token_parity:
        native = tokenizer.apply_chat_template(messages, tokenize=True, truncation=False,
                                               tokenizer_kwargs={"verbose": False}, **options)
        if ids != native:
            raise ValueError("Rendered-token sequence differs from the direct chat tokenizer")
    return {"message_array_sha256": digest(canonical_json(messages)),
            "rendered_text_sha256": digest(rendered.encode("utf-8")),
            "token_ids_little_endian_u32_sha256": digest(struct.pack(f"<{len(ids)}I", *ids)),
            "payload_bytes_without_terminal_newline": len(text.encode("utf-8")), "input_tokens": len(ids)}


def profile_model(assets, entry, events):
    tokenizer, config, templates = load_profile(assets, entry)
    rows = []
    for template_name, template in templates.items():
        for thinking in ((False, True) if "enable_thinking" in template else (False,)):
            profile = {"template": template_name, "thinking_flag": thinking,
                       "template_sha256": digest(template.encode("utf-8")), "measurements": []}
            for index, (event, requests) in enumerate(events):
                for kind, (messages, full_payload) in requests.items():
                    result = render_and_count(tokenizer, template, thinking, messages, full_payload, index == 0)
                    profile["measurements"].append({**event, "fixture_kind": kind, **result})
            by_kind = {}
            for kind in ("probability", "action"):
                values = [r["input_tokens"] for r in profile["measurements"] if r["fixture_kind"] == kind]
                by_kind[kind] = {"event_groups": len(values), "min_input_tokens": min(values),
                                 "median_input_tokens": median(values), "max_input_tokens": max(values),
                                 "fits_with_illustrative_reserve_by_total_context": {
                                     str(cap): sum(v + ILLUSTRATIVE_OUTPUT_RESERVE <= cap for v in values)
                                     for cap in CONTEXT_SCENARIOS},
                                 "fits_input_only_by_total_context": {
                                     str(cap): sum(v <= cap for v in values) for cap in CONTEXT_SCENARIOS}}
            profile["summary_by_fixture_kind"] = by_kind
            rows.append(profile)
    return {**entry, "original_model_max_position_embeddings": config.get("max_position_embeddings"),
            "original_tokenizer_model_max_length": tokenizer.model_max_length,
            "original_model_rope_scaling": config.get("rope_scaling"), "profiles": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("panel", "bridge", "assets", "output"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--observation-layout", choices=("verbose", "columnar"), default="verbose")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output file")
    envelopes, input_id = development_envelopes(args.panel, args.bridge)
    events = []
    for item in envelopes:
        source = item["packet"]
        evidence = {
            "event_date_et": source["decisions"][0]["event_date_et"], "event_group": source["event_group"],
            "input_packet_sha256": item["packet_sha256"], "contracts": len(source["decisions"]),
            "archive_observations": len(source["observations"]),
            "zero_observation_contracts": sum(row["occupied_seconds"] == 0 for row in source["decisions"]),
            "valid_fills": sum(row["valid_fills"] for row in source["decisions"]),
        }
        events.append((evidence, build_fixture_messages(item, args.observation_layout)))
    registry = json.loads((args.assets / "models.json").read_bytes())
    result = {
        "recorded_at_utc": datetime.now(UTC).isoformat(), "role": "offline tokenizer sizing on development only",
        "input_ledger_id": input_id, "input_event_groups": len(events),
        "input_contracts": sum(e["contracts"] for e, _ in events),
        "input_zero_observation_contracts": sum(e["zero_observation_contracts"] for e, _ in events),
        "input_archive_observations": sum(e["archive_observations"] for e, _ in events),
        "archive_fills": sum(e["valid_fills"] for e, _ in events),
        "measurement_environment": {"transformers": transformers.__version__, "tokenizers": tokenizers.__version__,
                                    "fixture_date_for_template": str(FIXTURE_DATE), "generation_prefix_added": True,
                                    "extra_special_tokens_after_template": False, "truncation": False,
                                    "tools_added": False,
                                    "observation_layout": args.observation_layout,
                                    "exact_columnar_projection_round_trips": 2 * len(events)
                                    if args.observation_layout == "columnar" else 0,
                                    "serialization": "full agent payload as one user message, compact sorted JSON without final LF",
                                    "direct_chat_tokenizer_parity_checked_on_first_event_in_each_profile_and_mode": True},
        "illustrative_reserved_output_tokens": ILLUSTRATIVE_OUTPUT_RESERVE,
        "models": [profile_model(args.assets, item, events) for item in registry],
        "limits": ["These are exact counts for the source tokenizer and named rendering recipe only.",
                   "The repository-reported templates are from Hub metadata and do not verify tokenization of the particular Q4 artifact.",
                   "Capacity and output reserve are sizing scenarios; runtime context, memory, latency and final prompt are not established.",
                   "All 14 development groups remain in the sizing denominator. No later evaluation data or settlement labels read.",
                   "Columnar fixture IDs are sizing-only. A future dispatcher must explicitly bind that representation."],
        "weight_downloads": 0, "inference_calls": 0, "paid_api_calls": 0,
        "model_selected": False, "formal_endpoint_selected": False, "formal_protocol_frozen": False,
    }
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
        handle.write("\n")
    print(f"Tokenized {len(events)} complete development events using {len(registry)} source tokenizers.")


if __name__ == "__main__":
    main()
