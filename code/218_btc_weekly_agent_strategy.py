import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import btc_weekly_agent_strategy as strategy
import btc_weekly_llm as llm


MODELS = ("smollm3_few_shot", "deepseek_r1_distill_qwen_1_5b")
DEFINITIONS = dict(zip(strategy.FEATURE_NAMES, llm.FEATURE_DEFINITIONS.values(), strict=True))


def propose(args):
    catalog = json.loads(args.catalog.read_bytes())
    declared = llm.resolve_profile(args.model, catalog)
    args.output.mkdir()
    profile_path = args.output / "profile.json"
    llm.write_json(profile_path, declared)
    if "chat_template_file" in declared:
        name = declared["chat_template_file"]
        if Path(name).name != name:
            raise ValueError("Only a pinned local template may be used")
        (args.output / name).write_bytes((args.catalog.parent / name).read_bytes())
    profile, model_path, template, profile_hash = llm.runtime.load_profile(profile_path, args.assets_dir)
    prompt = strategy.proposal_prompt(DEFINITIONS)
    messages = [{"role": "user", "content": prompt}]
    request = llm.canonical({
        "model": args.model, "temperature": 0, "seed": 17, "max_tokens": 64,
        "messages": messages, "chat_template_kwargs": profile["chat_template_kwargs"],
        "response_format": {"type": "json_schema", "schema": strategy.PROPOSAL_SCHEMA},
    })
    (args.output / "request.json").write_bytes(request)
    llm.write_json(args.output / "method.json", {
        "strategy_version": strategy.STRATEGY_VERSION,
        "model_id": args.model,
        "model_revision": profile["revision"],
        "weights_sha256": profile["weights_sha256"],
        "profile_sha256": profile_hash,
        "request_sha256": sha256(request).hexdigest(),
        "strategy_code_sha256": llm.runtime.baseline.digest_path(Path(strategy.__file__)),
        "runner_code_sha256": llm.runtime.baseline.digest_path(Path(__file__)),
        "market_rows_in_prompt": 0,
        "role": "Offline factor-weight proposal for a research prototype",
    })
    flags = llm.runtime.runtime_flags(profile)
    try:
        with llm.runtime.run_server(profile, model_path, template, args.engine_assets_dir, args.output, flags) as (port, key):
            status, raw = llm.runtime.baseline.request(port, key, "/v1/chat/completions", request)
            (args.output / "response.json").write_bytes(raw)
        if status != 200:
            raise RuntimeError(f"Local inference returned HTTP {status}")
        reply = json.loads(raw, object_pairs_hook=llm.runtime.baseline.unique_fields)
        choice, = reply["choices"]
        if reply["model"] != args.model or choice["finish_reason"] != "stop":
            raise ValueError("Unverified model alias or unexpected stop reason")
        message = choice["message"]
        if message.get("tool_calls") or message.get("reasoning_content"):
            raise ValueError("The proposal response must contain a single JSON signal policy")
        proposal = strategy.parse_proposal(message["content"])
        llm.write_json(args.output / "result.json", {
            "proposal": proposal, "status": "ok", "response_sha256": sha256(raw).hexdigest(),
            "usage": reply["usage"],
        })
        print(f"{args.model}: {proposal['weights']}", flush=True)
    except Exception as error:
        llm.write_json(args.output / "result.json", {"status": "failure", "error": f"{type(error).__name__}: {error}"})
        raise


def replay(args):
    base_bytes = args.base.read_bytes()
    base = json.loads(base_bytes)
    if base["protocol"]["run_family"] != "btc_weekly_development_v1":
        raise ValueError("Replay is limited to the weekly development benchmark")
    proposal_result = json.loads((args.proposal_dir / "result.json").read_bytes())
    method = json.loads((args.proposal_dir / "method.json").read_bytes())
    reply_bytes = (args.proposal_dir / "response.json").read_bytes()
    if proposal_result["status"] != "ok" or sha256(reply_bytes).hexdigest() != proposal_result["response_sha256"]:
        raise ValueError("No verified Agent proposal is available")
    reply = json.loads(reply_bytes, object_pairs_hook=llm.runtime.baseline.unique_fields)
    response, = reply["choices"]
    if reply["model"] != method["model_id"] or method["strategy_version"] != strategy.STRATEGY_VERSION:
        raise ValueError("Unexpected model or strategy version")
    proposal = strategy.parse_proposal(response["message"]["content"])
    if proposal_result["proposal"] != proposal:
        raise ValueError("Stored policy differs from the original model response")
    rows = []
    previous = 0
    for row in base["validation_rows"]:
        inputs = dict(zip(strategy.FEATURE_NAMES, llm.feature_vector(row["features"]), strict=True))
        action = strategy.evaluate_strategy(proposal, inputs)
        target = action["target_position"]
        rows.append({
            "target_week_start_utc": row["target_week_start_utc"], **action,
            "transition": "ENTER_LONG" if target > previous else "EXIT_LONG" if target < previous else "UNCHANGED",
        })
        previous = target
    args.output.mkdir()
    with (args.output / "positions.csv").open("x", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    summary = {
        "strategy_version": strategy.STRATEGY_VERSION,
        "model_id": method["model_id"],
        "weights": proposal["weights"],
        "base_sha256": sha256(base_bytes).hexdigest(),
        "proposal_response_sha256": proposal_result["response_sha256"],
        "weekly_targets": len(rows),
        "long_targets": sum(row["target_position"] for row in rows),
        "flat_targets": sum(1 - row["target_position"] for row in rows),
        "entries": sum(row["transition"] == "ENTER_LONG" for row in rows),
        "exits": sum(row["transition"] == "EXIT_LONG" for row in rows),
        "fills_processed": 0,
        "strategy_returns_computed": False,
    }
    llm.write_json(args.output / "replay.json", summary)
    print(json.dumps(summary), flush=True)


def main():
    parser = argparse.ArgumentParser(description="Local weekly Agent policy proposal and signal replay")
    sub = parser.add_subparsers(dest="command", required=True)
    draft = sub.add_parser("propose")
    draft.add_argument("--catalog", type=Path, default=ROOT / "configs/btc_expanded_validation_v1.json")
    draft.add_argument("--model", choices=MODELS, required=True)
    draft.add_argument("--assets-dir", type=Path, required=True)
    draft.add_argument("--engine-assets-dir", type=Path, required=True)
    history = sub.add_parser("replay")
    history.add_argument("--base", type=Path, required=True)
    history.add_argument("--proposal-dir", type=Path, required=True)
    for action, subcommand in ((propose, draft), (replay, history)):
        subcommand.add_argument("--output", type=Path, required=True)
        subcommand.set_defaults(action=action)
    args = parser.parse_args()
    args.action(args)


if __name__ == "__main__":
    main()
