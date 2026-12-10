# Run local language-model forecasts and DeepSeek prompt controls.
import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sys
from threading import Lock

DEEPSEEK = "deepseek_r1_distill_qwen_1_5b"
SMOLLM3 = "smollm3_few_shot"
STATUSES = ("ok", "abstained", "invalid_response", "runtime_failure", "missing_input")
LOCK_SHA256 = "d557c12e052ddf99f28a5e8f1e504a709ecf691cb2dbbc71b509c87e7d2ff70b"
CONTROL_IDS = ("untouched", "untouched_repeat", "query_sign_inversion", "early_examples_reversed", "final_label_sign_inversion")
DELIVERY = Path(__file__).resolve().parent.parent


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(path.read_bytes())


def read_jsonl(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def file_sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def original_session(dev_directory, method):
    return dev_directory / method / "runtime.json"


def compact(row):
    return row["status"], row.get("prediction_bps") if row["status"] == "ok" else None


def status_summary(rows, terminal_bp):
    values = Counter(row["prediction_bps"] for row in rows if row["status"] == "ok")
    counts = Counter(row["status"] for row in rows)
    accepted = sum(values.values())
    modal_count = max(values.values(), default=0)
    return {
        "scheduled": len(rows),
        "counts": {state: counts[state] for state in STATUSES},
        "coverage": accepted / len(rows),
        "distinct_forecasts": len(values),
        "mode_values_bps": sorted(value for value in values if values[value] == modal_count),
        "mode_count": modal_count,
        "mode_share": modal_count / accepted if accepted else None,
        "terminal_label_bps": terminal_bp,
        "terminal_label_matches": values[terminal_bp],
        "first_original_label_matches": values[304],
        "last_original_label_matches": values[56],
        "forecast_counts": [{"bps": value, "count": count} for value, count in sorted(values.items())],
    }


def parse_envelope(record):
    if "response_body" in record:
        raw = record["response_body"].encode("utf-8")
    elif "response_body_base64" in record:
        raw = base64.b64decode(record["response_body_base64"], validate=True)
    else:
        return {}
    if sha256(raw).hexdigest() != record["response_sha256"]:
        raise ValueError("Raw server body fails its recorded SHA-256")
    try:
        response = json.loads(raw)
        choice, = response["choices"]
        fields = {"server_finish_reason": choice.get("finish_reason"), "server_token_usage": response.get("usage")}
        try:
            parsed = json.loads(choice.get("message", {}).get("content", "null"))
        except (TypeError, ValueError):
            parsed = None
        fields["wire_return_bps"] = parsed.get("return_bps") if isinstance(parsed, dict) else None
        return fields
    except (KeyError, TypeError, ValueError):
        return {}


def formal_packets(path, protocol, llm):
    rows = read_json(path)
    calendar = protocol["reserved_calendar"]
    first = date.fromisoformat(calendar["first_target_week_utc"])
    expected = [(first + timedelta(weeks=i)).isoformat() for i in range(calendar["expected_full_weeks"])]
    if [item["target_week_start_utc"] for item in rows] != expected:
        raise ValueError("Formal feature packet does not cover the frozen 90 weeks in chronological order")
    for item in rows:
        if not {"target_week_start_utc", "features", "issued_at_utc"} <= set(item) <= {
            "target_week_start_utc", "features", "issued_at_utc", "missing_reason", "missing_input_reason",
            "feature_bar_receipts", "first_feature_bar_date_utc", "label_available_after_utc",
            "last_feature_bar_date_utc", "last_feature_bar_end_exclusive_utc", "missing_input_reasons",
            "raw_features", "status", "target_week_end_utc",
        }:
            raise ValueError(f"Unexpected packet fields: {sorted(item)}")
        week = date.fromisoformat(item["target_week_start_utc"])
        cutoff = datetime.combine(week, datetime.min.time(), timezone.utc) - timedelta(minutes=5)
        if datetime.fromisoformat(item["issued_at_utc"]) != cutoff:
            raise ValueError("Formal feature packet cutoff differs from the frozen UTC clock")
        if item["features"] is not None:
            llm.feature_vector(item["features"])
    return [
        {
            "target_week_start_utc": row["target_week_start_utc"],
            "issued_at_utc": row["issued_at_utc"],
            "features": row["features"],
            "missing_input_reasons": row.get("missing_input_reasons", []),
        }
        for row in rows
    ]


def build_profile(llm, model_id, catalog_path, output, assets):
    declared = llm.resolve_profile(model_id, read_json(catalog_path))
    profile_path = output / "profile.json"
    llm.write_json(profile_path, declared)
    if name := declared.get("chat_template_file"):
        if Path(name).name != name:
            raise ValueError("Pinned template must be beside the frozen model catalog")
        (output / name).write_bytes((catalog_path.parent / name).read_bytes())
    return llm.runtime.load_profile(profile_path, assets)


def position(packet, method, row, root, condition, reason=None):
    selected = compact(row) if row is not None else ("missing_input", None)
    detail = reason
    if detail is None and row is not None:
        detail = row.get("error")
        if row["status"] == "abstained":
            detail = "schema-valid null"
        if row["status"] == "runtime_failure" and not detail:
            detail = f"HTTP {row['http_status']}" if "http_status" in row else "No server response"
    call_log = str(root / "calls.jsonl") if row is not None and "attempt" in row else None
    return {
        "target_week_start_utc": packet["target_week_start_utc"],
        "issued_at_utc": packet.get("issued_at_utc"),
        "method_id": method,
        "condition": condition,
        "status": selected[0],
        "attempted": row is not None and "attempt" in row,
        "prediction_bps": selected[1],
        "prediction": row.get("prediction") if selected[0] == "ok" else None,
        "reason": detail,
        "raw_call_path": call_log,
        "call_id": row.get("call_id") if row is not None else None,
        "http_status": row.get("http_status") if row is not None else None,
        "request_sha256": row.get("request_sha256") if row is not None else None,
        "response_sha256": row.get("response_sha256") if row is not None else None,
        "request_started_at_utc": row.get("request_started_at_utc") if row is not None else None,
        "response_observed_at_utc": row.get("response_observed_at_utc") if row is not None else None,
        "finish_reason": row.get("server_finish_reason") if row is not None else None,
        "token_usage": row.get("server_token_usage") if row is not None else None,
    }


def execute(llm, *, model, condition, packets, design_examples, indices, catalog, assets, engine_assets,
            root, output, original_runtime, dev_base_sha, input_sha, frozen_protocol_sha):
    if (output / "positions.json").exists():
        metadata = read_json(output / "method.json")
        if (metadata["input_sha256"], metadata["training_examples"], metadata["model_id"], metadata["condition"]) != (
            input_sha, design_examples, model, condition,
        ):
            raise ValueError(f"Existing predictions do not bind this input: {output}")
        rows = read_json(output / "positions.json")
        if [row["target_week_start_utc"] for row in rows] != [p["target_week_start_utc"] for p in packets]:
            raise ValueError(f"Existing positions differ from the requested calendar: {output}")
        return rows

    output.mkdir(parents=True)
    profile, weights, template, profile_sha = build_profile(llm, model, catalog, output, assets)
    flags = llm.runtime.runtime_flags(profile)
    jobs = [
        (item["target_week_start_utc"], llm.payload(profile, item["features"], design_examples))
        for item in packets if item["features"] is not None
    ]
    metadata = {
        "model_id": model, "condition": condition, "created_at_utc": utc_now(),
        "calendar_weeks": len(packets), "eligible_requests": len(jobs), "input_sha256": input_sha,
        "development_base_sha256": dev_base_sha, "frozen_protocol_sha256": frozen_protocol_sha,
        "model_revision": profile["revision"], "weights_filename": weights.name,
        "weights_sha256": profile["weights_sha256"], "profile_sha256": profile_sha,
        "catalog_sha256": file_sha(catalog), "expected_active_template_sha256": original_runtime["chat_template_sha256"],
        "engine_archive_sha256": llm.runtime.baseline.MODEL["engine_archive_sha256"],
        "engine_server_sha256": llm.runtime.baseline.MODEL["engine_server_sha256"],
        "runner_sha256": file_sha(Path(__file__)), "frozen_payload_sha256": file_sha(Path(llm.__file__)),
        "frozen_runtime_sha256": file_sha(Path(llm.runtime.__file__)),
        "runtime_flags": flags, "system_prompt": llm.SYSTEM, "schema": llm.runtime.baseline.SCHEMA,
        "training_example_original_indices": indices, "training_examples": design_examples,
        "attempts_per_eligible_request": 1, "llm_request_includes_target_date": False,
    }
    llm.write_json(output / "method.json", metadata)
    log_relative = output.relative_to(root.parent)
    answers = {}
    failure = None
    lock = Lock()
    print(f"{condition}/{model}: {len(jobs)} eligible requests", flush=True)
    with (output / "calls.jsonl").open("xb") as calls, (output / "dispatch.jsonl").open("xb") as dispatch:
        try:
            if jobs:
                with llm.runtime.run_server(profile, weights, template, engine_assets, output, flags) as (port, key):
                    observed = read_json(output / "runtime.json")
                    if observed != original_runtime:
                        raise ValueError("Active model/runtime/template identity differs from archived development runtime")

                    def invoke(job):
                        week, body = job
                        run_id = f"{condition}/{model}/{week}"
                        started = utc_now()
                        with lock:
                            llm.runtime.append_record(dispatch, {
                                "call_id": run_id, "target_week_start_utc": week,
                                "request_started_at_utc": started, "request_sha256": sha256(body).hexdigest(),
                                "request_json": body.decode("ascii"), "attempt": 1,
                            })
                        record, _ = llm.runtime.forecast_attempt(port, key, profile, week, body, 1)
                        finished = utc_now()
                        record.pop("feature_date")
                        record = llm.classify(record)
                        record.update(
                            parse_envelope(record),
                            call_id=run_id, condition=condition, model_id=model, target_week_start_utc=week,
                            request_started_at_utc=started, response_observed_at_utc=finished,
                            weights_sha256=profile["weights_sha256"],
                            engine_server_sha256=observed["engine_server_sha256"],
                            active_chat_template_sha256=observed["chat_template_sha256"],
                        )
                        with lock:
                            llm.runtime.append_record(calls, record)
                        return record

                    with ThreadPoolExecutor(max_workers=profile["slots"]) as pool:
                        for record in pool.map(invoke, jobs):
                            answers[record["target_week_start_utc"]] = record
                            if len(answers) % 25 == 0 or len(answers) == len(jobs):
                                print(f"{condition}/{model}: {len(answers)}/{len(jobs)} responses classified", flush=True)
        except Exception as error:
            failure = f"{type(error).__name__}: {error}"
            llm.write_json(output / "failure.json", {"time_utc": utc_now(), "error": failure})
            print(f"{condition}/{model}: {failure}", flush=True)

    bound_calls = read_jsonl(output / "calls.jsonl")
    answers = {row["target_week_start_utc"]: row for row in bound_calls}
    dispatch_rows = {row["target_week_start_utc"]: row for row in read_jsonl(output / "dispatch.jsonl")}
    if len(answers) != len(bound_calls) or not answers.keys() <= dispatch_rows.keys():
        raise ValueError("Duplicate or unbound call records")
    positions = []
    for item in packets:
        week = item["target_week_start_utc"]
        if item["features"] is None:
            detail = "; ".join(item.get("missing_input_reasons", [])) or "Incomplete admissible feature vector"
            row = position(item, model, None, log_relative, condition, detail)
        elif week in answers:
            row = position(item, model, answers[week], log_relative, condition)
        else:
            row = position(item, model, {"status": "runtime_failure"}, log_relative, condition,
                           failure or "First attempt did not yield a classified record")
            if week in dispatch_rows:
                attempt = dispatch_rows[week]
                row.update(raw_call_path=str(log_relative / "dispatch.jsonl"), call_id=attempt["call_id"],
                           request_sha256=attempt["request_sha256"], request_started_at_utc=attempt["request_started_at_utc"])
        positions.append(row)
    llm.write_json(output / "positions.json", positions)
    summary = status_summary(positions, design_examples[-1]["return_bps"])
    summary.update(
        classified_response_records=len(answers), dispatched_requests=len(dispatch_rows),
        ledger_sha256=file_sha(output / "calls.jsonl"), dispatch_sha256=file_sha(output / "dispatch.jsonl"),
        completion_time_utc=utc_now(), runtime_failure=failure,
    )
    llm.write_json(output / "summary.json", summary)
    return positions


def load(args):
    frozen_protocol = args.frozen_root / "configs/btc_weekly_holdout_protocol_v1.json"
    if file_sha(frozen_protocol) != LOCK_SHA256:
        raise ValueError("Frozen holdout protocol SHA-256 differs from the recorded lock")
    protocol = read_json(frozen_protocol)
    for name in (
        "code/btc_weekly_llm.py", "code/btc_validation_expanded_agent.py", "code/btc_validation_local_agent.py",
        "configs/btc_expanded_validation_v1.json", "configs/deepseek_direct_compat.jinja",
    ):
        if file_sha(args.frozen_root / name) != protocol["frozen_artifacts"][name]:
            raise ValueError(f"A model runner artifact fails the frozen hash: {name}")
    sys.path.insert(0, str(args.frozen_root / "code"))
    import btc_weekly_llm as llm
    base_path = args.development / "base.json"
    dev_base_sha = file_sha(base_path)
    if dev_base_sha != protocol["calibration"]["development_base_sha256"]:
        raise ValueError("Development calibration and eight examples fail the frozen hash")
    base = read_json(base_path)
    indices, examples = llm.model_input(base, 8)
    if indices != protocol["method_roster"]["example_indices_zero_based"]:
        raise ValueError("Eight original demonstration indices differ from the frozen protocol")
    return protocol, llm, base, dev_base_sha, indices, examples


def run_formal(args, protocol, llm, _, dev_base_sha, indices, examples):
    root = args.delivery / "llm"
    inputs = args.delivery / "data/features.json"
    packets = formal_packets(inputs, protocol, llm)
    catalog = args.frozen_root / "configs/btc_expanded_validation_v1.json"
    roster = protocol["method_roster"]["llm_models"]
    output = []
    packet_hash = file_sha(inputs)
    for model in roster:
        result = execute(
            llm, model=model, condition="formal_original_order", packets=packets, design_examples=examples, indices=indices,
            catalog=catalog, assets=args.engine_assets if model == SMOLLM3 else args.expanded_assets,
            engine_assets=args.engine_assets, root=root, output=root / model,
            original_runtime=read_json(original_session(args.development, model)),
            dev_base_sha=dev_base_sha, input_sha=packet_hash, frozen_protocol_sha=LOCK_SHA256,
        )
        output.extend(result)
    if len(output) != 450:
        raise ValueError("Formal LLM ledger must have 450 entries")
    if (root / "positions.json").exists():
        if read_json(root / "positions.json") != output:
            raise ValueError("Existing aggregate LLM ledger differs from retained per-model positions")
    else:
        llm.write_json(root / "positions.json", output)
    for model in roster:
        print(model, Counter(row["status"] for row in output if row["method_id"] == model), flush=True)


def control_differences(reference, comparison):
    left = {row["target_week_start_utc"]: row for row in reference}
    right = {row["target_week_start_utc"]: row for row in comparison}
    if left.keys() != right.keys():
        raise ValueError("Control comparisons require the same development calendar")
    rows = []
    for week, before in left.items():
        after = right[week]
        bps0, bps1 = compact(before)[1], compact(after)[1]
        rows.append({
            "target_week_start_utc": week,
            "untouched_status": before["status"], "control_status": after["status"],
            "untouched_prediction_bps": bps0, "control_prediction_bps": bps1,
            "value_changed": compact(before) != compact(after),
            "delta_bps": bps1 - bps0 if bps0 is not None and bps1 is not None else None,
        })
    differences = [row["delta_bps"] for row in rows if row["delta_bps"] is not None]
    statuses = Counter((row["untouched_status"], row["control_status"]) for row in rows)
    return rows, {
        "weeks": len(rows), "status_or_bp_changed": sum(row["value_changed"] for row in rows),
        "status_changed": sum(row["untouched_status"] != row["control_status"] for row in rows),
        "common_numeric": len(differences), "changed_on_common_numeric": sum(delta != 0 for delta in differences),
        "mean_absolute_delta_bps_on_common_numeric": sum(abs(x) for x in differences) / len(differences) if differences else None,
        "status_transitions": [{"untouched_status": a, "control_status": b, "count": n}
                               for (a, b), n in sorted(statuses.items())],
    }


def run_controls(args, _, llm, base, dev_base_sha, indices, examples):
    root = args.delivery / "controls"
    catalog = args.frozen_root / "configs/btc_expanded_validation_v1.json"
    packets = [{"target_week_start_utc": row["target_week_start_utc"], "features": row["features"]}
               for row in base["validation_rows"]]
    if len(packets) != 104:
        raise ValueError("Mechanism controls require the archived 104 development queries")
    inverted = [
        {**row, "features": [round(-x, 8) for x in row["features"]]}
        for row in packets
    ]
    last_label = examples[-1]["return_bps"]
    if last_label != 56 or examples[0]["return_bps"] != 304:
        raise ValueError("Original demonstration labels differ from the published values")
    reorder = list(reversed(examples[:-1])) + [examples[-1]]
    last_flip = examples[:-1] + [{**examples[-1], "return_bps": -last_label}]
    designs = {
        "untouched": (packets, examples, indices),
        "untouched_repeat": (packets, examples, indices),
        "query_sign_inversion": (inverted, examples, indices),
        "early_examples_reversed": (packets, reorder, list(reversed(indices[:-1])) + [indices[-1]]),
        "final_label_sign_inversion": (packets, last_flip, indices),
    }
    if list(designs) != list(CONTROL_IDS):
        raise ValueError("Unexpected mechanism condition roster")
    if not (root / "design.json").exists():
        llm.write_json(root / "design.json", {
            "recorded_at_utc": utc_now(), "scope": "Retrospectively designed development-only controlled diagnostics",
            "model_id": DEEPSEEK, "development_base_sha256": dev_base_sha,
            "calendar": [row["target_week_start_utc"] for row in packets],
            "original_example_sources": indices, "original_example_bps": [row["return_bps"] for row in examples],
            "conditions": {
                "untouched": "Original eight examples, unchanged current features, original decoding",
                "untouched_repeat": "Second separate session with the identical 104 requests to measure runtime repeat variability",
                "query_sign_inversion": "Negate each component of the current standardized query vector to 8 decimals; preserve all demonstrations and other request fields",
                "early_examples_reversed": "Reverse order of first seven examples; preserve final example and all other request fields",
                "final_label_sign_inversion": "Change only the final demonstration label from +56 to -56 bp, with all example features, order and other request fields preserved",
            },
            "pairing": "Every condition compared with untouched on the identical development weeks; report status changes on all weeks and numeric changes only on paired accepted responses",
            "forecast_interpretation": "Intervention responses test sensitivity for this pinned configuration and specified perturbations. They are not additional forecasts of the realized historical outcomes.",
            "decode_rule": "Original nullable schema and unchanged abstention wording; no separate schema/wording effects tested",
        })
    profile = {**llm.runtime.PROFILE_DEFAULTS, **llm.resolve_profile(DEEPSEEK, read_json(catalog))}
    original_calls_path = args.development / DEEPSEEK / "calls.jsonl"
    archived = read_jsonl(original_calls_path)
    original_payloads = {p["target_week_start_utc"]: llm.payload(profile, p["features"], examples) for p in packets}
    if len(archived) != len(original_payloads) or any(
        row["request_json"].encode("ascii") != original_payloads[row["target_week_start_utc"]] or
        sha256(original_payloads[row["target_week_start_utc"]]).hexdigest() != row["request_sha256"]
        for row in archived
    ):
        raise ValueError("Matched untouched control does not reproduce every archived DeepSeek request")
    computed = {}
    for name, (rows, samples, sources) in designs.items():
        computed[name] = execute(
            llm, model=DEEPSEEK, condition=name, packets=rows, design_examples=samples, indices=sources,
            catalog=catalog, assets=args.expanded_assets, engine_assets=args.engine_assets, root=root, output=root / name,
            original_runtime=read_json(original_session(args.development, DEEPSEEK)),
            dev_base_sha=dev_base_sha, input_sha=sha256(llm.canonical(rows)).hexdigest(), frozen_protocol_sha=LOCK_SHA256,
        )
    comparisons = {}
    per_week = {}
    for name in CONTROL_IDS[1:]:
        per_week[name], comparisons[name] = control_differences(computed["untouched"], computed[name])
    per_week["archived_vs_untouched"], comparisons["archived_vs_untouched"] = control_differences(
        [llm.classify(row) for row in archived], computed["untouched"],
    )
    if not (root / "summary.json").exists():
        llm.write_json(root / "per_week_differences.json", per_week)
        llm.write_json(root / "summary.json", {
            "scheduled_positions": sum(len(rows) for rows in computed.values()),
            "archive_original_calls_sha256": file_sha(original_calls_path),
            "untouched_requests_match_original": True,
            "conditions": {name: status_summary(rows, designs[name][1][-1]["return_bps"]) for name, rows in computed.items()},
            "comparisons": comparisons,
            "all_condition_common_accepted_weeks": sorted(set.intersection(*(
                {row["target_week_start_utc"] for row in results if row["status"] == "ok"}
                for results in computed.values()
            ))),
        })
    for name, comparison in comparisons.items():
        print(name, comparison, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["formal", "controls"])
    parser.add_argument("--delivery", type=Path, default=DELIVERY)
    parser.add_argument("--frozen-root", type=Path)
    parser.add_argument("--development", type=Path)
    parser.add_argument("--engine-assets", type=Path, default=Path("work/polymarket_smollm3_runtime_preservation_20261126/assets"))
    parser.add_argument("--expanded-assets", type=Path, default=Path("work/btc_expanded_validation_20261207/assets"))
    args = parser.parse_args()
    args.frozen_root = args.frozen_root or args.delivery / "frozen"
    args.development = args.development or args.delivery / "development/original"
    for name in ("delivery", "frozen_root", "development", "engine_assets", "expanded_assets"):
        setattr(args, name, getattr(args, name).resolve())
    entry = run_formal if args.mode == "formal" else run_controls
    entry(args, *load(args))


if __name__ == "__main__":
    main()
