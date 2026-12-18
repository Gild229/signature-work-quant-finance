# Reconstruct DeepSeek request lineage and receipt timing from archived records.
import argparse
from base64 import b64decode
from collections import Counter
from contextlib import redirect_stdout
from datetime import UTC, datetime
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
import math
from pathlib import Path
from statistics import fmean
import sys
from types import SimpleNamespace

sys.dont_write_bytecode = True

MODEL = "deepseek_r1_distill_qwen_1_5b"
CONTROL_REQUEST_CHANGES = {
    "untouched": [],
    "untouched_repeat": [],
    "query_sign_inversion": ["messages[0].content.current_features_to_forecast"],
    "early_examples_reversed": ["messages[0].content.training_examples[0:7]"],
    "final_label_sign_inversion": ["messages[0].content.training_examples[7].return_bps"],
}
CONTROL_SESSIONS = {
    "untouched": ("C-BASE", "Unmodified"),
    "untouched_repeat": ("C-REPEAT", "Unmodified repeat"),
    "query_sign_inversion": ("C-QUERY", "Query sign inversion"),
    "early_examples_reversed": ("C-ORDER", "First-seven reorder"),
    "final_label_sign_inversion": ("C-LABEL", "Final-label inversion"),
}
RUNS = (
    ("D-ARCH", "Original benchmark", f"development/original/{MODEL}", "predictions.json"),
    ("D-FRESH", "Earlier fresh inference", f"development/fresh/{MODEL}", "predictions.json"),
    ("C-BASE", "Control reference", "controls/untouched", "positions.json"),
    ("C-REPEAT", "Matched control repeat", "controls/untouched_repeat", "positions.json"),
)


def read_json(path):
    return json.loads(path.read_bytes())


def read_calls(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def fingerprint(path):
    return sha256(path.read_bytes()).hexdigest()


def sha_json(value):
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return sha256(serialized.encode("ascii")).hexdigest()


def read_module(name, path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_run(root, spec, library, outcomes, reference_ledger, requests, examples):
    run_id, purpose, relative, ledger_name = spec
    folder = root / relative
    method = read_json(folder / "method.json")
    runtime = read_json(folder / "runtime.json")
    profile = {**library.runtime.PROFILE_DEFAULTS, **read_json(folder / "profile.json")}
    raw = read_calls(folder / "calls.jsonl")
    target_field = "target_week_start_utc"
    ledger = read_json(folder / ledger_name)
    if isinstance(ledger, list):
        ledger = {row[target_field]: row for row in ledger}
    if len(raw) != len(ledger) or len(raw) != 104 or set(ledger) != set(outcomes):
        raise ValueError(f"Wrong ledger coverage for {run_id}")
    expected_examples = [row["return_bps"] for row in examples]
    method_examples = method.get("training_examples")
    recorded_labels = [row["return_bps"] for row in method_examples] if method_examples else method.get("training_example_bps")
    if recorded_labels != expected_examples or (method_examples is not None and method_examples != examples):
        raise ValueError(f"Training demonstrations do not match {run_id}")
    if method["model_id"] != MODEL or runtime["weights_sha256"] != method["weights_sha256"]:
        raise ValueError(f"Model identity mismatch for {run_id}")
    template_path = folder / profile["chat_template_file"]
    if fingerprint(template_path) != runtime["chat_template_sha256"]:
        raise ValueError(f"Template identity mismatch for {run_id}")
    statuses, parsed = Counter(), {}
    sends, receipts, server_times, system_fingerprints = [], [], [], set()
    for call in raw:
        week = call[target_field]
        request = call["request_json"].encode("utf-8")
        response = call["response_body"].encode("utf-8") if "response_body" in call else b64decode(
            call["response_body_base64"], validate=True
        )
        if (week in parsed or call["attempt"] != 1 or call["http_status"] != 200
                or request != requests[week] or sha256(request).hexdigest() != call["request_sha256"]
                or sha256(response).hexdigest() != call["response_sha256"]):
            raise ValueError(f"Raw call identity mismatch for {run_id} at {week}")
        normalized = library.classify(library.runtime.decode_response(response, profile))
        status, prediction = normalized["status"], normalized.get("prediction_bps")
        if (status, prediction) != (call["status"], call.get("prediction_bps")) or (
            status, prediction
        ) != (ledger[week]["status"], ledger[week].get("prediction_bps")):
            raise ValueError(f"Response and prediction ledger disagree in {run_id} at {week}")
        parsed[week] = (status, prediction)
        statuses[status] += 1
        envelope = json.loads(response)
        server_times.append(datetime.fromtimestamp(envelope["created"], tz=UTC))
        system_fingerprints.add(envelope["system_fingerprint"])
        if "request_started_at_utc" in call:
            sent = datetime.fromisoformat(call["request_started_at_utc"])
            observed = datetime.fromisoformat(call["response_observed_at_utc"])
            if sent > observed:
                raise ValueError(f"Invalid request chronology in {run_id} at {week}")
            sends.append(sent)
            receipts.append(observed)
    if len(parsed) != 104 or (sends and len(sends) != 104) or len(system_fingerprints) != 1:
        raise ValueError(f"Inconsistent timestamps or paths in {run_id}")
    if not reference_ledger:
        reference_ledger.update(parsed)
    changes = [week for week in outcomes if parsed[week] != reference_ledger[week]]
    accepted = [week for week in outcomes if parsed[week][0] == "ok"]
    predictions = [parsed[week][1] for week in accepted]
    errors = [value - outcomes[week] for value, week in zip(predictions, accepted)]
    server_range = [min(server_times).isoformat(), max(server_times).isoformat()]
    actual_range = [min(sends).isoformat(), max(receipts).isoformat()] if sends else None
    return {
        "run_id": run_id, "purpose": purpose,
        "calendar_utc": {"first": min(outcomes), "last": max(outcomes), "weeks": len(outcomes)},
        "pinned_model_revision": method["model_revision"], "model_id": MODEL,
        "weights_sha256": runtime["weights_sha256"], "active_template_sha256": runtime["chat_template_sha256"],
        "engine_server_sha256": runtime["engine_server_sha256"], "source_recorded_engine_fingerprint": next(iter(system_fingerprints)),
        "method_receipt": f"{relative}/method.json", "method_receipt_sha256": fingerprint(folder / "method.json"),
        "prediction_ledger": f"{relative}/{ledger_name}", "prediction_ledger_sha256": fingerprint(folder / ledger_name),
        "raw_calls": f"{relative}/calls.jsonl", "raw_calls_sha256": fingerprint(folder / "calls.jsonl"),
        "verified_first_attempts": len(raw), "verified_http_replies": len(raw),
        "status_counts": dict(statuses), "rmse_bp": math.sqrt(fmean(error ** 2 for error in errors)),
        "mae_bp": fmean(abs(error) for error in errors),
        "changed_weeks_vs_original": len(changes), "changed_target_weeks_vs_original": changes,
        "raw_server_created_range_utc": server_range,
        "recorded_client_first_dispatch_to_last_reply_utc": actual_range,
    }


def verify_original_control_construction(bundle, archive_verifier, archived_runner, args, loaded):
    seen = {}

    def inspect_calls(library, *, model, condition, packets, design_examples, indices, output, **_unused):
        rows, result = archive_verifier.audit_method(
            library, output, model, packets, design_examples, args.development, condition
        )
        actual = read_json(output / "method.json")
        summary = read_json(output / "summary.json")
        if (actual["condition"] != condition or actual["training_example_original_indices"] != indices
                or result["raw_first_call_records"] != 104):
            raise ValueError(f"Control dispatch or original-example identities disagree for {condition}")
        dispatch = read_calls(output / "dispatch.jsonl")
        calls = read_calls(output / "calls.jsonl")
        dispatch_by_id = {row["call_id"]: row for row in dispatch}
        if (len(dispatch_by_id) != 104
                or set(dispatch_by_id) != {row["call_id"] for row in calls}
                or any(
                    row["request_started_at_utc"] != dispatch_by_id[row["call_id"]]["request_started_at_utc"]
                    or datetime.fromisoformat(row["request_started_at_utc"])
                    > datetime.fromisoformat(row["response_observed_at_utc"])
                    for row in calls
                )):
            raise ValueError(f"Dispatch and response timestamps disagree for {condition}")
        first_dispatch = min(row["request_started_at_utc"] for row in dispatch)
        last_response = max(row["response_observed_at_utc"] for row in calls)
        chronology = [datetime.fromisoformat(timestamp) for timestamp in (
            actual["created_at_utc"], first_dispatch, last_response, summary["completion_time_utc"],
        )]
        if chronology != sorted(chronology):
            raise ValueError(f"The recorded metadata, HTTP, and summary times are unordered for {condition}")
        if (summary["ledger_sha256"] != result["call_ledger_sha256"]
                or summary["dispatch_sha256"] != result["dispatch_ledger_sha256"]):
            raise ValueError(f"Summary ledger hashes disagree for {condition}")
        run_id, display_condition = CONTROL_SESSIONS[condition]
        seen[condition] = {
            "manuscript_run_id": run_id,
            "condition": actual["condition"],
            "display_condition": display_condition,
            "method_receipt": f"controls/{condition}/method.json",
            "method_receipt_sha256": fingerprint(output / "method.json"),
            "receipt_created_at_utc": actual["created_at_utc"],
            "recorded_runner_path_sha256": actual["runner_sha256"],
            "exact_runner_path_hash_sampled_at_utc": None,
            "first_dispatch_utc": first_dispatch,
            "last_response_observed_utc": last_response,
            "summary": f"controls/{condition}/summary.json",
            "summary_sha256": fingerprint(output / "summary.json"),
            "summary_completion_time_utc": summary["completion_time_utc"],
            "dispatch_log": f"controls/{condition}/dispatch.jsonl",
            "call_log": f"controls/{condition}/calls.jsonl",
            "request_fields_changed_by_verified_intervention": CONTROL_REQUEST_CHANGES[condition],
            **result,
        }
        return rows

    archived_runner.execute = inspect_calls
    if not all((bundle / "controls" / filename).exists() for filename in ("summary.json", "design.json", "per_week_differences.json")):
        raise FileNotFoundError("Control verification requires the retained design and complete result artifacts")
    with redirect_stdout(io.StringIO()):
        archived_runner.run_controls(args, *loaded)
    sessions = list(seen.values())
    if any(datetime.fromisoformat(previous["summary_completion_time_utc"])
           > datetime.fromisoformat(following["receipt_created_at_utc"])
           for previous, following in zip(sessions, sessions[1:])):
        raise ValueError("A control session summary is timestamped after the next method metadata record")
    return seen


def latex(rows):
    lines = [
        r"\begingroup\small\setlength{\tabcolsep}{3pt}",
        r"\begin{tabularx}{\linewidth}{@{}lYlrrl@{}}",
        r"\toprule",
        r"Run ID & Role & UTC span & RMSE (bp) & Changed & Ledger SHA-256 \\",
        r"\midrule",
    ]
    for run in rows:
        observed = run["recorded_client_first_dispatch_to_last_reply_utc"] or run["raw_server_created_range_utc"]
        start, end = map(datetime.fromisoformat, observed)
        if start.date() != end.date():
            raise ValueError("Expected a same-day call span in the four-run comparison")
        time = f"{start.day}~{start:%b} {start:%H:%M:%S}--{end:%H:%M:%S}"
        lines.append(
            f"{run['run_id']} & {run['purpose']} & {time} & {run['rmse_bp']:.2f} & "
            + str(run["changed_weeks_vs_original"])
            + r" & \texttt{"
            + run["prediction_ledger_sha256"][:8]
            + r"} \\"
        )
    lines.extend((r"\bottomrule", r"\end{tabularx}", r"\endgroup"))
    return "\n".join(lines) + "\n"


def control_timing_latex(snapshots):
    lines = [
        r"\begingroup\small\setlength{\tabcolsep}{3pt}",
        r"\begin{tabularx}{\linewidth}{@{}lYrrrl@{}}",
        r"\toprule",
        r"Run & Condition & Metadata created & First dispatch & Last response & Path SHA-256 \\",
        r"\midrule",
    ]
    for result in snapshots.values():
        timestamps = (
            result["receipt_created_at_utc"], result["first_dispatch_utc"], result["last_response_observed_utc"],
        )
        clock = [datetime.fromisoformat(value).isoformat(timespec="milliseconds")[11:23] for value in timestamps]
        lines.append(" & ".join((result["manuscript_run_id"], result["display_condition"],
                                 *clock, result["recorded_runner_path_sha256"][:8])) + r" \\")
    lines.extend((r"\bottomrule", r"\end{tabularx}", r"\endgroup"))
    return "\n".join(lines) + "\n"


def build(bundle):
    archived_runner = read_module("sw_archived_control_runner", bundle / "controls/executed_runner.py")
    archive_verifier = read_module("sw_control_run_verifier", bundle / "controls/verify_llm.py")
    args = SimpleNamespace(
        delivery=bundle, frozen_root=bundle / "frozen", development=bundle / "development/original",
        expanded_assets=None, engine_assets=None,
    )
    loaded = archived_runner.load(args)
    _, library, base, base_sha, example_indices, examples = loaded
    profile = {**library.runtime.PROFILE_DEFAULTS, **read_json(
        bundle / "development/original" / MODEL / "profile.json"
    )}
    requests = {row["target_week_start_utc"]: library.payload(profile, row["features"], examples)
                for row in base["validation_rows"]}
    outcomes = {row["target_week_start_utc"]: row["realized_return"] * 10000
                for row in base["validation_rows"]}
    original = {}
    baselines = [verify_run(bundle, spec, library, outcomes, original, requests, examples) for spec in RUNS]
    if len({(r["pinned_model_revision"], r["weights_sha256"], r["active_template_sha256"], r["engine_server_sha256"])
            for r in baselines}) != 1:
        raise ValueError("Four matched runs must share one checkpoint, template, and engine file")
    common_config = json.loads(next(iter(requests.values())))
    common_config = {key: value for key, value in common_config.items() if key != "messages"}
    lineage = {
        "scope": "Four matched 104-week development DeepSeek runs with identical reconstructed requests",
        "development_base_sha256": base_sha,
        "template_config_sha256": sha_json(common_config),
        "common_wire_options": common_config,
        "common_training_example_indices": example_indices,
        "common_training_example_labels_bp": [ex["return_bps"] for ex in examples],
        "ordered_target_week_request_sha256_manifest_sha256": sha_json(
            [{"target_week_start_utc": week, "request_sha256": sha256(raw).hexdigest()} for week, raw in requests.items()]
        ),
        "comparison_reference_for_changed_weeks": "D-ARCH",
        "mechanism_table_reference_session": "C-BASE",
        "legacy_timestamp_scope": "The original and earlier fresh logs retain second-resolution server response-created times. Neither captured comparable client-side dispatch and receipt bounds.",
        "control_timestamp_scope": "The recent control logs capture client-side first dispatch and last response receipt in UTC.",
        "runs": baselines,
    }
    snapshots = verify_original_control_construction(bundle, archive_verifier, archived_runner, args, loaded)
    digest_old = fingerprint(bundle / "controls/executed_runner.py")
    digest_new = fingerprint(bundle / "code/run_llm.py")
    prior, affected = [], []
    for name, result in snapshots.items():
        recorded = result["recorded_runner_path_sha256"]
        if recorded == digest_old:
            prior.append(name)
        elif recorded == digest_new:
            affected.append(name)
        else:
            raise ValueError(f"Unrecognized runner-path digest captured by {name}")
    if prior != ["untouched", "untouched_repeat"] or affected != [
        "query_sign_inversion", "early_examples_reversed", "final_label_sign_inversion"
    ]:
        raise ValueError("Runner path digest transition differs from the archived evidence")
    last_old = snapshots[prior[-1]]["receipt_created_at_utc"]
    first_new = snapshots[affected[0]]["receipt_created_at_utc"]
    if datetime.fromisoformat(last_old) >= datetime.fromisoformat(first_new):
        raise ValueError("Unordered runner-path digest observations")
    source = {
        "scope": "Preserved source identity and request/response-level audit for five development control sessions",
        "runner_path_sampled_in_predecessor": {
            "rule_in_source": "file_sha(Path(__file__))",
            "path": read_json(bundle / "revision/original_runner_file_observation.json")["source_path_in_predecessor"],
            "meaning": "A read of bytes at the launcher pathname on disk during subrun metadata preparation.",
        },
        "timestamp_and_digest_field_semantics": {
            "method_receipt": "controls/<condition>/method.json is the identity of the method metadata record.",
            "receipt_created_at_utc": (
                "method.json.created_at_utc is captured when metadata construction starts, before runner_sha256 "
                "is evaluated and before the metadata is written or requests are dispatched. The precise hash "
                "read and metadata file write times were not logged."
            ),
            "recorded_runner_path_sha256": (
                "method.json.runner_sha256 is the sampled digest of Path(__file__) on disk. It does not measure "
                "the process's loaded source bytes."
            ),
            "first_dispatch_utc": (
                "Minimum dispatch.jsonl.request_started_at_utc, cross-checked by call ID against calls.jsonl."
            ),
            "last_response_observed_utc": (
                "Maximum calls.jsonl.response_observed_at_utc, recorded by the HTTP client."
            ),
            "summary_completion_time_utc": (
                "summary.json.completion_time_utc is captured during summary preparation after the HTTP calls. "
                "It precedes writing the summary file. It is verified against the associated logs and the next "
                "method metadata time, when there is a next condition."
            ),
            "manuscript_run_id": "Short report identifier for the archived condition directory.",
            "display_precision": "Appendix timestamps are truncated to milliseconds. This JSON retains log precision.",
        },
        "retained_control_source": {"path": "controls/executed_runner.py", "sha256": digest_old},
        "updated_formal_source": {"path": "code/run_llm.py", "sha256": digest_new},
        "old_path_digest_receipts": prior,
        "new_path_digest_receipts": affected,
        "source_path_digest_change_observation_utc": {
            "last_old_receipt_created_at_utc": last_old, "first_new_receipt_created_at_utc": first_new,
            "last_old_summary_completion_time_utc": snapshots[prior[-1]]["summary_completion_time_utc"],
            "first_dispatch_in_first_new_digest_subrun_utc": snapshots[affected[0]]["first_dispatch_utc"],
            "exact_source_edit_time_utc": None,
            "qualification": (
                "The last old and first new values are method metadata creation timestamps associated with "
                "the sampled path digests. Neither records a response, a precisely timed file hash read, "
                "or a source edit. The old-digest repeat method metadata is created before its own first dispatch."
            ),
        },
        "earliest_retained_control_design_timestamp_utc": read_json(bundle / "controls/design.json")["recorded_at_utc"],
        "process_launch_timestamp_utc": None,
        "calls_rebuilt_from_retained_control_design_code": sum(row["raw_first_call_records"] for row in snapshots.values()),
        "new_inference_calls": 0,
        "process_identity_limit": (
            "The design timestamp, subrun receipts and captured HTTP calls time the recorded execution events. "
            "No independent OS process-launch or source-modification telemetry was retained. The operator provenance note "
            "records the preloaded control runner; this replay verifies the archived request bytes, pinned runtime identities "
            "and corresponding decoded responses without certifying every action of the historical process."
        ),
        "per_condition": snapshots,
    }
    return lineage, source


def main():
    parser = argparse.ArgumentParser(description="Rebuild the final manuscript's run lineage from retained HTTP evidence")
    parser.add_argument("--bundle", type=Path, default=Path(__file__).resolve().parent.parent)
    root = parser.parse_args().bundle.resolve()
    lineage, source = build(root)
    (root / "revision").mkdir(exist_ok=True)
    for name, value in (("run_lineage.json", lineage), ("control_source_identity.json", source)):
        (root / "revision" / name).write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    (root / "exhibits/deepseek_run_lineage.tex").write_text(latex(lineage["runs"]))
    (root / "exhibits/control_receipt_timing.tex").write_text(control_timing_latex(source["per_condition"]))
    print(f"Verified {sum(r['verified_first_attempts'] for r in lineage['runs'])} matched-run calls "
          f"and rebuilt {source['calls_rebuilt_from_retained_control_design_code']} control requests from the retained control design code.")


if __name__ == "__main__":
    main()
