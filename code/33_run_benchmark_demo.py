import argparse
from datetime import UTC, datetime
from hashlib import file_digest, sha256
import json
from pathlib import Path
import runpy
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request


HERE = Path(__file__).parent
MODEL_NAME = "sw-smollm3-demo"
MODEL_SHA256 = "8334b850b7bd46238c16b0c550df2138f0889bf433809008cc17a8b05761863e"
KERNEL_SHA256 = "0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf"
OLDER = {"group": "fixture_a", "cutoff": "2024-01-01T01:00:00+00:00",
         "cases": [{"id": "a_low", "signal": -1.0}, {"id": "a_high", "signal": 1.0}], "outcomes": [0, 1]}
CURRENT = {"group": "fixture_b", "cutoff": "2024-01-01T04:00:00+00:00",
           "cases": [{"id": "b_low", "signal": -0.5}, {"id": "b_high", "signal": 0.6}]}
FIXTURE_OUTCOMES = {"b_low": 0, "b_high": 1}


def now():
    return datetime.now(UTC).isoformat()


def digest(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def write_json(path, data):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, allow_nan=False)
        handle.write("\n")


def inspect_database(bridge):
    grader = runpy.run_path(str(HERE / "30_prepare_polymarket_agent_contract.py"))
    envelope = grader["load_packet"](bridge)
    packet = envelope["packet"]
    decisions = [(row["condition_id"], row["occupied_seconds"], row["valid_fills"]) for row in packet["decisions"]]
    observations = [(row["condition_id"], row["onchain_second"], row["trade_count"]) for row in packet["observations"]]
    sql = """
        SELECT d.condition_id, COUNT(o.observed_second), COALESCE(SUM(o.trade_count), 0)
        FROM decisions AS d
        LEFT JOIN observations AS o ON d.condition_id = o.condition_id
        GROUP BY d.condition_id
        ORDER BY d.condition_id
    """.strip()
    with sqlite3.connect(":memory:") as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("CREATE TABLE decisions (condition_id TEXT PRIMARY KEY, expected_seconds INT, expected_fills INT)")
        db.execute("""
            CREATE TABLE observations (condition_id TEXT REFERENCES decisions, observed_second INT,
                                       trade_count INT, PRIMARY KEY(condition_id, observed_second))
        """)
        db.executemany("INSERT INTO decisions VALUES (?, ?, ?)", decisions)
        db.executemany("INSERT INTO observations VALUES (?, ?, ?)", observations)
        totals = db.execute(sql).fetchall()
    if totals != sorted(decisions):
        raise ValueError("Database query does not reconcile to the approved development roster")
    return {
        "role": "historical database read and SQL reconciliation",
        "source_event_group": packet["event_group"], "packet_sha256": envelope["packet_sha256"],
        "query": sql, "contracts": len(totals), "contracts_without_observations": sum(row[1] == 0 for row in totals),
        "observation_rows": sum(row[1] for row in totals), "archived_fills": sum(row[2] for row in totals),
        "settlement_labels_read": False, "routed_to_model": False,
    }


def request(base, path, payload=None, timeout=10):
    data = None if payload is None else json.dumps(payload, allow_nan=False).encode()
    query = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(query, timeout=timeout) as response:
        return json.load(response)


def wait_for_server(base, process):
    limit = time.monotonic() + 150
    while time.monotonic() < limit:
        if process.poll() is not None:
            raise RuntimeError(f"Local runtime exited before health check: {process.returncode}")
        try:
            if request(base, "/health", timeout=2).get("status") == "ok":
                return
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(0.5)
    raise TimeoutError("Local model did not reach ready state")


def agent_call(base, role, instruction, values, schema, seed, strict_json):
    body = {
        "model": MODEL_NAME, "temperature": 0, "seed": seed, "max_tokens": 128,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "schema": schema},
        "messages": [{"role": "system", "content": instruction},
                     {"role": "user", "content": json.dumps(values, allow_nan=False)}],
    }
    began = now()
    response = request(base, "/v1/chat/completions", body, timeout=150)
    ended = now()
    choice = response["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError(f"{role} did not produce a completed response: {choice['finish_reason']}")
    result = strict_json(choice["message"]["content"])
    return result, {
        "role": role, "request_started_utc": began, "response_received_utc": ended,
        "request": body, "result": result, "server_model": response.get("model"),
        "server_response_id": response.get("id"), "usage": response.get("usage"),
        "finish_reason": choice["finish_reason"],
    }


def compare_fixture(predictions, issued, kernel, weights_digest):
    matched = runpy.run_path(str(HERE / "28_replay_matched_kalman.py"))
    score = runpy.run_path(str(HERE / "18_polymarket_paired_endpoint_metrics.py"))
    features = ("intercept", "fictional_signal")
    settings = matched["Settings"](features, [0.5, 0.15], [[0.12, 0.0], [0.0, 0.12]],
                                    0.4, False, 2.75, 0.2, "2024-01-01T00:00:00+00:00")
    replay = matched["Replay"](settings, kernel, KERNEL_SHA256)
    D, R = matched["Decision"], matched["Release"]
    old_ids, new_ids = (tuple(r["id"] for r in event["cases"]) for event in (OLDER, CURRENT))
    old_x, new_x = ([[1.0, r["signal"]] for r in event["cases"]] for event in (OLDER, CURRENT))
    fake_evidence = sha256(b"fictional published fixture A").hexdigest()
    replay.forecast(D(OLDER["group"], OLDER["group"], OLDER["cutoff"], "2024-01-01T02:00:00+00:00",
                      old_ids, old_x, features))
    result = replay.forecast(D(CURRENT["group"], CURRENT["group"], CURRENT["cutoff"], "2024-01-01T05:00:00+00:00",
                               new_ids, new_x, features), [R(OLDER["group"], "2024-01-01T02:30:00+00:00",
                                                            "synthetic_fixture", fake_evidence, old_ids,
                                                            OLDER["outcomes"], None, 0.0)])
    keys = [(CURRENT["group"], condition, CURRENT["cutoff"]) for condition in new_ids]
    ledger_id = sha256(json.dumps([OLDER, CURRENT], sort_keys=True).encode()).hexdigest()
    labels = [{"event_group": group, "condition_id": condition, "decision_time_utc": cutoff,
               "settlement_yes": FIXTURE_OUTCOMES[condition]} for group, condition, cutoff in keys]

    def arm(name, method_id, version, values):
        return [{"event_group": group, "condition_id": condition, "decision_time_utc": cutoff,
                 "input_ledger_id": ledger_id, "arm": name, "method_id": method_id,
                 "method_version": version, "issued_at_utc": issued, "status": "valid",
                 "reason_code": None, "probability": value, "action": None}
                for (group, condition, cutoff), value in zip(keys, values, strict=True)]

    agent = arm("agent", MODEL_NAME, weights_digest, [predictions[c] for c in new_ids])
    pairs = {}
    for name, field in (("fixed", "fixed_scores"), ("kalman", "online_scores")):
        quant = arm("quant", name + "_fixture", KERNEL_SHA256, result[field])
        pairs[name] = score["paired_brier"](keys, agent, quant, labels, ledger_id=ledger_id,
                                           missing_policy="require_complete")
    return {"role": "synthetic outcomes and caller-supplied toy calibration only",
            "compared_cases": len(keys), "result": pairs, "market_performance_measured": False}


def run_local_model(server, model, output, kernel):
    if model.stat().st_size != 1915305312 or digest(model) != MODEL_SHA256:
        raise ValueError("Local model weights failed exact provenance check")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as handle:
        handle.bind(("127.0.0.1", 0))
        port = handle.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    flags = [str(server), "--host", "127.0.0.1", "--port", str(port), "--model", str(model),
             "--alias", MODEL_NAME, "--ctx-size", "4096", "--parallel", "1", "--n-gpu-layers", "0", "--jinja"]
    with (output / "local_server.log").open("x", encoding="utf-8") as log:
        server_process = subprocess.Popen(flags, stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_for_server(base, server_process)
            inventory = request(base, "/v1/models")
            if not any(model["id"] == MODEL_NAME for model in inventory["data"]):
                raise ValueError("Local model identity differs from the requested alias")
            write_json(output / "local_runtime.json", {
                "ready_at_utc": now(), "api_origin": base, "executable_sha256": digest(server),
                "weights_sha256": MODEL_SHA256, "flags": flags, "model_listing": inventory,
            })
            strict = runpy.run_path(str(HERE / "30_prepare_polymarket_agent_contract.py"))["strict_json"]
            schema = {"type": "object", "properties": {case["id"]: {"type": "number", "minimum": 0, "maximum": 1}
                                                        for case in CURRENT["cases"]},
                      "required": list(FIXTURE_OUTCOMES), "additionalProperties": False}
            preds, proposal = agent_call(base, "forecast_agent",
                                         "Return one number from 0 to 1 for each current case in this fictional example.",
                                         {"completed_fixture": OLDER, "current_fixture": CURRENT}, schema, 11, strict)
            write_json(output / "forecast_call.json", proposal)
            if (set(preds) != set(FIXTURE_OUTCOMES)
                    or not all(type(prob) in (int, float) and 0 <= prob <= 1 for prob in preds.values())):
                raise ValueError("Local model forecast did not match the fixture roster and probability domain")
            audit_schema = {"type": "object", "properties": {"format_valid": {"type": "boolean"}},
                            "required": ["format_valid"], "additionalProperties": False}
            audit, review = agent_call(base, "format_review_agent",
                                       "Verify that the forecast contains each required key exactly once, with numbers from 0 to 1.",
                                       {"required_keys": list(FIXTURE_OUTCOMES), "forecast": preds},
                                       audit_schema, 12, strict)
            write_json(output / "review_call.json", review)
            if set(audit) != {"format_valid"} or type(audit["format_valid"]) is not bool:
                raise ValueError("Local model review did not return a boolean format assessment")
            compare = compare_fixture(preds, proposal["response_received_utc"], kernel, MODEL_SHA256)
            write_json(output / "synthetic_benchmark.json", compare)
            return {"successful_local_inference_calls": 2, "format_review": audit["format_valid"],
                    "synthetic_paired_cases": compare["compared_cases"]}
        finally:
            if server_process.poll() is None:
                server_process.terminate()
                try:
                    server_process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server_process.kill()
                    server_process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser()
    for item in ("bridge", "server", "model", "kernel", "output"):
        parser.add_argument(f"--{item}", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    database = inspect_database(args.bridge)
    write_json(args.output / "database_check.json", database)
    summary = {"role": "meeting benchmark demonstration", "recorded_utc": now(),
               "real_market_benchmark_run": False, "paid_api_calls": 0, "brokerage_orders": 0}
    try:
        summary.update(run_local_model(args.server, args.model, args.output, args.kernel))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        write_json(args.output / "run.json", {**summary, "status": "failed", "error": str(error)})
        raise
    write_json(args.output / "run.json", {**summary, "status": "completed"})
    print(json.dumps({"database_contracts": database["contracts"], "inference_calls": 2,
                      "synthetic_paired_cases": summary["synthetic_paired_cases"], "output": str(args.output)}))


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    main()
