"""Materialize the shared pre-cutoff input for the completed development cohort."""

import argparse
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path


runner = Path(__file__).with_name("12_build_polymarket_common_input.py")
spec = importlib.util.spec_from_file_location("common_input", runner)
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


def read_jsonl(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def check_receipt(directory, receipt):
    for name, expected in receipt["files_sha256"].items():
        if common.audit.sha256((directory / name).read_bytes()) != expected:
            raise ValueError(f"Hash mismatch for {directory / name}")


def save_day(folder, day, result):
    sequences, universe, source = result
    with (folder / f"{day}.json").open("x", encoding="utf-8") as file:
        json.dump({"observations": sequences, "contracts": universe, "source": source}, file, allow_nan=False)
        file.write("\n")


def counts(observations, universe):
    return {
        "event_groups": len({r["event_group"] for r in universe}),
        "contracts": len(universe),
        "contracts_with_trades": sum(r["occupied_seconds"] > 0 for r in universe),
        "contracts_with_multiple_trade_seconds": sum(r["occupied_seconds"] > 1 for r in universe),
        "valid_fills": sum(r["trade_count"] for r in observations),
        "contract_second_rows": len(observations),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--coverage", required=True, type=Path)
    cli.add_argument("--prior-common-input", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--httpfs-extension", type=Path)
    args = cli.parse_args()

    coverage_receipt = args.coverage / "completion.json"
    coverage = common.read_json(coverage_receipt)
    check_receipt(args.coverage, coverage)
    upstream = common.read_json(args.prior_common_input / "completion.json")
    check_receipt(args.prior_common_input, upstream)
    pilot = common.read_json(args.prior_common_input / "reconciliation.json")
    if common.audit.sha256(coverage_receipt.read_bytes()) != pilot["upstream_receipt_sha256"]:
        raise ValueError("One-day inputs use a different coverage receipt")
    pilot_receipt = common.read_json(Path(coverage["reused_pilot_completion"]))
    if common.audit.sha256(common.AUDIT_PATH.read_bytes()) != pilot_receipt["student_runner_sha256"]:
        raise ValueError("Time and normalization checks differ from the previous audit")
    if common.audit.sha256(runner.read_bytes()) != upstream["runner_sha256"]:
        raise ValueError("Common-input runner differs from checked version")
    days = [date.fromisoformat(p.stem) for p in sorted((args.coverage / "days").glob("*.json"))]
    if len(days) != coverage["observed"]["completed_event_days"] or coverage["failures"]:
        raise ValueError("The referenced development cohort is incomplete")
    source, = pilot["source_days"]
    reused = date.fromisoformat(source["date"])
    universe = read_jsonl(args.prior_common_input / "contracts.jsonl")
    series = read_jsonl(args.prior_common_input / "observations.jsonl")
    if reused not in days or any(counts(series, universe)[key] != pilot[key] for key in (
        "contracts", "contract_second_rows", "valid_fills", "contracts_with_trades"
    )):
        raise ValueError("The existing one-day sample does not reconcile")

    folder = args.output / "days"
    folder.mkdir(parents=True)
    results = {reused: (series, universe, {**source, "origin": "verified_one_day_sample"})}
    save_day(folder, reused, results[reused])
    failures = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {pool.submit(common.read_day, day, args.coverage, coverage, args.httpfs_extension): day
                   for day in days if day != reused}
        for future in as_completed(pending):
            day = pending[future]
            try:
                seq, roster, binding = future.result()
            except Exception as error:
                failures[str(day)] = f"{type(error).__name__}: {error}"
                print(f"{day}: incomplete: {failures[str(day)]}", flush=True)
            else:
                result = (seq, roster, {**binding, "origin": "new_archive_projection"})
                save_day(folder, day, result)
                results[day] = result
                print(f"{day}: {len(roster)} contracts, {len(seq)} occupied contract-seconds", flush=True)

    observations = [r for d in sorted(results) for r in results[d][0]]
    contracts = [r for d in sorted(results) for r in results[d][1]]
    if len(contracts) != len({r["condition_id"] for r in contracts}):
        raise ValueError("Duplicate contract roster keys")
    actual = counts(observations, contracts)
    if not failures:
        expected = coverage["observed"]
        expected_counts = {"event_groups": expected["completed_event_days"], "contracts": expected["contracts"],
            "contracts_with_trades": expected["contracts_with_valid_trade"],
            "contracts_with_multiple_trade_seconds": expected["contracts_with_two_trade_seconds"],
            "valid_fills": expected["valid_window_fills"]}
        if any(actual[k] != v for k, v in expected_counts.items()):
            raise ValueError("The assembled panel differs from the coverage audit")
    common.write_jsonl(args.output / "observations.jsonl", observations)
    common.write_jsonl(args.output / "contracts.jsonl", contracts)
    report = {
        "created_utc": datetime.now(UTC).isoformat(), "role": "historical development-only observation panel",
        "archive_revision": coverage["dataset_revision"],
        "upstream_coverage_receipt_sha256": common.audit.sha256(coverage_receipt.read_bytes()),
        "expected_event_dates_et": [str(d) for d in days],
        "metadata_by_day": [results[d][2] for d in sorted(results)],
        "counts": actual, "failures": failures,
        "limits": ["Rows contain pre-cutoff on-chain time, price and volume only, with no outcome fields.",
                   "The roster preserves contracts without fills; it does not make a freshness eligibility decision.",
                   "The selected dates were inspected and are development-only. No held-out split is defined.",
                   "On-chain time is an event-time proxy; arrival time and attainable prices are unverified."],
    }
    (args.output / "reconciliation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"counts": actual, "failures": failures}, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
