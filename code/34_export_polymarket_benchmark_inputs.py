import argparse
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import runpy


HERE = Path(__file__).parent
agent = runpy.run_path(str(HERE / "30_prepare_polymarket_agent_contract.py"))
bridge_api = agent["bridge_tools"]
canonical = bridge_api["canonical_json"]
strict_json = agent["strict_json"]
OBSERVATION_COLUMNS = ("seconds_from_cutoff", *agent["OBSERVATION_VALUES"])


def digest(payload):
    return sha256(payload).hexdigest()


def pack_cases(cases):
    packed = []
    for case in cases:
        rows = case["observations"]
        if any(set(row) != set(OBSERVATION_COLUMNS) for row in rows):
            raise ValueError("The compact packet must preserve all observation fields")
        packed.append({**case, "observations": [[row[name] for name in OBSERVATION_COLUMNS] for row in rows]})
    return {"schema": "polymarket_v2_common_inputs_v1", "observation_columns": list(OBSERVATION_COLUMNS),
            "cases": packed}


def unpack_cases(packet):
    if (packet["schema"] != "polymarket_v2_common_inputs_v1"
            or tuple(packet["observation_columns"]) != OBSERVATION_COLUMNS):
        raise ValueError("Unknown common input layout")
    return [{**case, "observations": [dict(zip(OBSERVATION_COLUMNS, row, strict=True))
                                      for row in case["observations"]]} for case in packet["cases"]]


def build_exports(panel, bridge):
    for name in ("prediction/decision_roster.jsonl", "prediction/prediction_input_binding.json"):
        bridge_api["read_bound"](bridge, name)
    manifest, roster = bridge_api["read_prepared"](bridge / "prediction")
    binding = manifest["binding"]
    ledger_id = manifest["ledger_id"]
    observed_bytes, panel_receipt, observed_sha = bridge_api["read_bound"](panel, "observations.jsonl")
    if observed_sha != binding["source_hashes"]["observations.jsonl"]:
        raise ValueError("Archive observations do not match the shared input ledger")

    decisions_by_event, rows_by_event = defaultdict(list), defaultdict(list)
    for row in roster:
        decisions_by_event[row["event_group"]].append(row)
    for row in bridge_api["read_rows"](observed_bytes):
        group = row["event_group"]
        if group not in decisions_by_event:
            raise ValueError("An observation does not match any registered decision group")
        rows_by_event[group].append(row)

    ordered_groups = sorted(decisions_by_event, key=lambda key: decisions_by_event[key][0]["decision_time_utc"])
    source_dates = [decisions_by_event[group][0]["event_date_et"] for group in ordered_groups]
    if source_dates != panel_receipt["predeclared_dates_et"]:
        raise ValueError("Export dates must match the existing development receipt")
    reference = agent["load_packet"](bridge)
    if reference["packet"]["event_group"] not in decisions_by_event:
        raise ValueError("The earlier audited event is missing from the export roster")
    exports, entries = {}, []
    for index, group in enumerate(ordered_groups, start=1):
        decisions = decisions_by_event[group]
        rows = sorted(rows_by_event[group], key=lambda row: (row["onchain_second"], row["condition_id"]))
        source = {"input_ledger_id": ledger_id, "schema": bridge_api["V2_SCHEMA"], "event_group": group,
                  "decision_time_utc": decisions[0]["decision_time_utc"], "decisions": decisions,
                  "observations": rows}
        source_sha = digest(canonical(source))
        if group == reference["packet"]["event_group"] and source_sha != reference["packet_sha256"]:
            raise ValueError("Rebuilt event differs from the earlier audited packet")
        cases, crosswalk = agent["project_one_event"](source)
        packed = canonical(pack_cases(cases))
        if canonical(unpack_cases(strict_json(packed))) != canonical(cases):
            raise ValueError("Encoded common input does not round-trip exactly")
        filename = f"event_{index:03d}.json"
        exports[filename] = packed
        entries.append({"file": filename, "file_sha256": digest(packed), "bytes": len(packed),
                        "original_packet_sha256": source_sha, "event_group": group,
                        "event_date_et": source_dates[index-1], "decision_time_utc": source["decision_time_utc"],
                        "case_to_condition": crosswalk, "cases": len(cases), "observations": len(rows),
                        "zero_observation_cases": sum(not case["observations"] for case in cases),
                        "archived_fills": sum(row["trade_count"] for row in rows)})

    counts = {"event_groups": len(entries), **{key: sum(r[key] for r in entries) for key in (
        "cases", "observations", "zero_observation_cases", "archived_fills",
    )}}
    expected = binding["counts"]
    if counts != {"event_groups": expected["event_groups"], "cases": expected["decisions"],
                  "observations": expected["observation_rows"], "archived_fills": expected["valid_fills"],
                  "zero_observation_cases": expected["decisions"]-expected["contracts_with_observations"]}:
        raise ValueError("Export totals differ from approved development data")
    return exports, {"role": "Polymarket V2 development common inputs and local case mapping",
                     "input_ledger_id": ledger_id, "original_observations_sha256": observed_sha,
                     "counts": counts, "events": entries, "evaluation_split_selected": False,
                     "outcome_files_read": False, "predictions_generated": False}


def main():
    parser = argparse.ArgumentParser()
    for option in ("panel", "bridge", "output"):
        parser.add_argument(f"--{option}", required=True, type=Path)
    args = parser.parse_args()
    exports, manifest = build_exports(args.panel, args.bridge)
    args.output.mkdir(parents=True, exist_ok=False)
    input_dir = args.output / "inputs"
    input_dir.mkdir()
    for filename, content in exports.items():
        with (input_dir / filename).open("xb") as handle:
            handle.write(content)
    with (args.output / "local_pairing_manifest.json").open("xb") as handle:
        handle.write(canonical(manifest) + b"\n")
    print(canonical(manifest["counts"]).decode("utf-8"))


if __name__ == "__main__":
    main()
