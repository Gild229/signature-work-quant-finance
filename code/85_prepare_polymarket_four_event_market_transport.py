from datetime import UTC, datetime
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
TRANSPORT_CODE = HERE / "82_export_polymarket_shared_market_transport.py"
CAPACITY_CODE = HERE / "84_check_polymarket_shared_input_token_capacity.py"
TRANSPORT = runpy.run_path(str(TRANSPORT_CODE))
CAPACITY = runpy.run_path(str(CAPACITY_CODE))
ROOT = TRANSPORT["ROOT"]
INDEX = ROOT / "polymarket_nov21_24_shared_development_events_20261126"
OUTPUT = ROOT / "polymarket_nov21_24_shared_market_transport_20261126"
NOV24_CAPACITY = CAPACITY["OUTPUT"]
DAYS = tuple(f"2026-11-{day}" for day in range(21, 25))
SCHEMAS = {"polymarket_shared_market_input_v1", "polymarket_nov24_shared_market_input_v1"}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    bindings = {}
    source = json.loads(CAPACITY["load_bound"](INDEX / "event_index.json", INDEX / "completion.json", bindings))
    event_rows = source["events"]
    if not source["development_only"] or tuple(row["event_date_et"] for row in event_rows) != DAYS:
        raise ValueError("Require the four already inspected development events")
    prior_rows = json.loads(CAPACITY["load_bound"](NOV24_CAPACITY / "token_capacity_by_input.json",
                                                   NOV24_CAPACITY / "completion.json", bindings))
    prior = json.loads((NOV24_CAPACITY / "completion.json").read_bytes())
    digest = CAPACITY["digest_file"]
    model = Path(prior["tokenizer_model"]["path"])
    if (prior["status"] != "offline_tokenization_verified" or digest(model) != prior["tokenizer_model"]["sha256"]
            or digest(CAPACITY["TOKENIZER"]) != prior["native_tokenizer"]["sha256"]
            or prior["template_metadata_date"] != CAPACITY["TEMPLATE_DATE"]
            or prior["neutral_system_message"] != CAPACITY["SYSTEM"]):
        raise ValueError("Earlier native-token capacity settings do not match the local measurement")
    strict_limit = prior["strict_maximum_prompt_tokens"]
    results, new_files = [], {}
    for event in event_rows:
        day = event["event_date_et"]
        if event["precutoff_status"] != "complete_projection" or event["packet_path"] is None:
            results.append({"event_date_et": day, "status": "packet_unavailable"})
            continue
        source_path = Path(event["packet_path"])
        packet_raw = source_path.read_bytes()
        source_hash = CAPACITY["bytes_sha"](packet_raw)
        packet = json.loads(packet_raw)
        if (source_hash != event["packet_sha256"] or packet["schema"] not in SCHEMAS
                or packet["schema"] != event["packet_schema"] or packet["event_date_et"] != day
                or packet["event_group"] != event["event_group"] or packet["decision_time_utc"] != event["decision_time_utc"]
                or len(packet["conditions"]) != event["condition_count"]
                or len(packet["observations"]) != event["observed_trade_rows"]):
            raise ValueError(f"Indexed event packet does not match its receipt: {day}")
        bindings[str(source_path)] = source_hash
        layout = TRANSPORT["make_transport"]({**packet, "schema": "polymarket_nov24_shared_market_input_v1"})
        compact = TRANSPORT["compact_bytes"](layout)
        fields = TRANSPORT["SOURCE_FIELDS"]
        if (layout["conditions"] != packet["conditions"] or list(TRANSPORT["market_rows"](json.loads(compact))) !=
                [tuple(row[key] for key in fields) for row in packet["observations"]]):
            raise ValueError(f"Compact event encoding changed a model-visible field: {day}")
        compact_hash = CAPACITY["bytes_sha"](compact)
        if day == DAYS[-1]:
            target = TRANSPORT["OUTPUT"] / "shared_market_transport.json"
            measurement, = (row for row in prior_rows if row["input_file"] == str(target))
            if compact != target.read_bytes() or compact_hash != measurement["raw"]["sha256"]:
                raise ValueError("November 24 failed to reproduce its existing exact transport")
            bindings[str(target)] = compact_hash
            prompt = measurement["neutral_prompt"]
        else:
            target = OUTPUT / f"shared_market_transport_{day}.json"
            new_files[target] = compact
            prompt = CAPACITY["token_receipt"](CAPACITY["rendered"](compact, CAPACITY["SYSTEM"]), model)
        results.append({"event_date_et": day, "status": "roundtrip_and_token_capacity_verified",
                        "condition_count": len(layout["conditions"]), "trade_observations": len(layout["trade_rows"]),
                        "source_packet_sha256": source_hash, "transport_path": str(target),
                        "transport_sha256": compact_hash, "transport_bytes": len(compact), "neutral_prompt": prompt,
                        "fits_existing_context_budget": prompt["tokens"] <= strict_limit,
                        "remaining_tokens_relative_to_strict_cap": strict_limit - prompt["tokens"]})

    OUTPUT.mkdir()
    for path, payload in new_files.items():
        path.write_bytes(payload)
    event_index = OUTPUT / "transport_and_capacity_by_event.json"
    event_index.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
    complete_rows = [row for row in results if "neutral_prompt" in row]
    receipt = {"status": "recorded_development_transport_capacity", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "development_event_dates_et": list(DAYS), "events_with_verified_transport": len(complete_rows),
               "events_fitting_neutral_prompt_budget": sum(row["fits_existing_context_budget"] for row in complete_rows),
               "observations_roundtrip_verified": sum(row["trade_observations"] for row in complete_rows),
               "maximum_allowed_prompt_tokens": strict_limit, "new_offline_tokenizations": len(new_files),
               "runner_sha256": digest(Path(__file__)), "input_files_sha256": bindings,
               "dependency_sha256": {str(path): digest(path) for path in (TRANSPORT_CODE, CAPACITY_CODE)},
               "files_sha256": {path.name: digest(path) for path in (*new_files, event_index)},
               "inference_requests": 0, "strategy_returns_calculated": False, "settlement_outcomes_read": False,
               "formal_test_selected": False,
               "limits": "Neutral capacity check on shared raw-market inputs, without a selected prompt or strategy. No wall-clock model readiness or executable fill is established."}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
