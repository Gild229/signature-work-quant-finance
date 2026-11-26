import argparse
from collections import Counter
import csv
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import runpy


HERE = Path(__file__).parent
agent = runpy.run_path(str(HERE / "38_run_polymarket_agent_development.py"))
pairing = agent["pairing"]
common = pairing["common"]
canonical = agent["canonical"]
strict_json = agent["strict_json"]


def digest(data):
    return sha256(data).hexdigest()


def read(path):
    return strict_json(path.read_bytes())


def verify_method(run, ledger):
    method = read(run / "agent/method_receipt.json")
    version = method["method_version"]
    if (digest(canonical({key: value for key, value in method.items() if key != "method_version"})) != version
            or method["input_ledger_id"] != ledger
            or method["runner_sha256"] != digest((HERE / "38_run_polymarket_agent_development.py").read_bytes())):
        raise ValueError("Agent implementation and method record disagree")
    kalman = read(run / "kalman/method_receipt.json")
    if (kalman["input_ledger_id"] != ledger
            or kalman["code_sha256"] != digest((HERE / "39_run_polymarket_kalman_development.py").read_bytes())
            or kalman["archived_kernel_sha256"] != digest(Path(kalman["archived_kernel_path"]).read_bytes())):
        raise ValueError("Kalman implementation and method record disagree")
    for name, expected in kalman["files_sha256"].items():
        if digest((run / "kalman" / name).read_bytes()) != expected:
            raise ValueError("Kalman method output is inconsistent with its hash")
    return method


def validate_agent_event(run, event, entry, document, cases, method):
    receipt = read(event / "receipt.json")
    data = (event / "event_output.json").read_bytes()
    result = strict_json(data)
    attempt = run / "agent" / receipt["attempt"]
    request = read(attempt / "request.json")
    start = read(attempt / "started.json")
    if (receipt["event_output_sha256"] != digest(data) or receipt["method_version"] != method["method_version"]
            or receipt["input_sha256"] != entry["file_sha256"] or start["input_sha256"] != entry["file_sha256"]
            or start["method_version"] != method["method_version"] or start["prompt_tokens"] != receipt["prompt_tokens"]
            or receipt["request_body_sha256"] != digest(canonical(request))
            or request != agent["event_request"](document, cases)
            or result["event_group"] != entry["event_group"] or result["input_sha256"] != entry["file_sha256"]):
        raise ValueError("Stored request and output do not match the shared packet or declared Agent method")

    actual = None
    if receipt["raw_response_sha256"] is not None:
        response = (attempt / "raw_response.json").read_bytes()
        if digest(response) != receipt["raw_response_sha256"]:
            raise ValueError("Stored raw response differs from receipt")
        if receipt["error"] is None:
            actual = agent["parse_answer"](strict_json(response), receipt["prompt_tokens"], cases)
    elif receipt["error"] is None:
        raise ValueError("A successful request needs the original response")
    if len(result["rows"]) != len(cases):
        raise ValueError("Incomplete event output")
    for row, case in zip(result["rows"], cases, strict=True):
        case_id = case["case_id"]
        value = None if actual is None else actual[case_id]
        if actual is None:
            status, reason = "failed", receipt["error"]["code"]
        else:
            status, reason = ("abstained", "no_pre_cutoff_fill") if value is None else ("valid", None)
        if (row["condition_id"] != entry["case_to_condition"][case_id] or row["status"] != status
                or row["reason_code"] != reason or row["method_version"] != method["method_version"]
                or row["issued_at_utc"] != receipt["finished_at_utc"]
                or row["probability"] != (None if value is None else value / 10000)):
            raise ValueError("Saved Agent case does not reproduce its raw response and receipt")
    return result, receipt


def export_output(shared, bridge, run, output, limit):
    manifest = read(shared / "local_pairing_manifest.json")
    ledger, expected = pairing["load_roster"](shared, bridge)
    method = verify_method(run, ledger)
    quant_bytes = (run / "kalman/arm_bundle.json").read_bytes()
    quant = strict_json(quant_bytes)
    pairing["validate_bundle"](quant, "quant", ledger, expected, "probability", set())
    quant_events = {event["event_group"]: event for event in quant["events"]}
    rows, observed_events = [], []
    output.mkdir(parents=True, exist_ok=False)
    for entry in manifest["events"][:limit]:
        name = entry["file"]
        document = (shared / "inputs" / name).read_bytes()
        if digest(document) != entry["file_sha256"]:
            raise ValueError("Packet contents changed")
        cases = common["unpack_cases"](strict_json(document))
        event = run / "agent/events" / Path(name).stem
        agent_event, receipt = validate_agent_event(run, event, entry, document, cases, method)
        observed_events.append(agent_event)
        group = entry["event_group"]
        quant_rows = {row["condition_id"]: row for row in quant_events[group]["rows"]}
        for case, forecast in zip(cases, agent_event["rows"], strict=True):
            benchmark = quant_rows[forecast["condition_id"]]
            rows.append({
                "event_date_et": entry["event_date_et"], "cutoff_utc": entry["decision_time_utc"],
                "case_id": case["case_id"], "strike_usdt": case["strike_usdt"],
                "condition_id": forecast["condition_id"], "observed_contract_seconds": len(case["observations"]),
                "agent_p_yes": forecast["probability"], "agent_status": forecast["status"],
                "kalman_yes_trade_price_proxy": benchmark["probability"], "kalman_status": benchmark["status"],
                "agent_generated_at_utc": receipt["finished_at_utc"], "kalman_generated_at_utc": benchmark["issued_at_utc"],
                "input_packet_sha256": entry["file_sha256"],
            })
    structural_check = None
    if limit == len(manifest["events"]):
        agent_bytes = (run / "agent/arm_bundle.json").read_bytes()
        bundle = strict_json(agent_bytes)
        if bundle["events"] != observed_events:
            raise ValueError("Agent bundle does not match all saved native responses")
        structural_check = pairing["reconcile"](shared, bridge, agent_bytes, quant_bytes, "probability")
    with (output / "paired_outputs.csv").open("x", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = {
        "recorded_at_utc": datetime.now(UTC).isoformat(), "input_ledger_id": ledger, "agent_backend": method["backend"],
        "event_groups_exported": len(observed_events), "cases_exported": len(rows),
        "agent_status_counts": dict(Counter(row["agent_status"] for row in rows)),
        "kalman_status_counts": dict(Counter(row["kalman_status"] for row in rows)),
        "full_roster_structural_check": structural_check,
        "output_sha256": digest((output / "paired_outputs.csv").read_bytes()),
        "agent_output": "SmolLM3 estimate of Yes settlement probability, using archived development input",
        "kalman_output": "Uncalibrated Yes-side trade price proxy from the next observed-second prediction",
        "primary_endpoint": None, "settlement_labels_read": False, "scoring_performed": False,
    }
    with (output / "completion.json").open("xb") as handle:
        handle.write(canonical(summary) + b"\n")
    print(f'{summary["event_groups_exported"]} groups, {summary["cases_exported"]} rows')


def main():
    parser = argparse.ArgumentParser()
    for option in ("shared-inputs", "bridge", "run", "output"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--limit", type=int, choices=range(1, 15), default=14)
    args = parser.parse_args()
    export_output(args.shared_inputs, args.bridge, args.run, args.output, args.limit)


if __name__ == "__main__":
    main()
