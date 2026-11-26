"""Build labeled-free V2 input for the first two post-cutover development weeks."""

import argparse
import importlib.util
import json
import math
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path


START = date(2026, 4, 29)
DAYS = tuple(str(START + timedelta(days=i)) for i in range(14))
COMMON_RUNNER = Path(__file__).with_name("12_build_polymarket_common_input.py")
spec = importlib.util.spec_from_file_location("common_input", COMMON_RUNNER)
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


def write_json(path, data):
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2, allow_nan=False)
        f.write("\n")


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def development_inputs(inventory, counts):
    metadata = common.read_json(inventory / "completion.json")
    source = inventory / "v2-resolved/event_inventory.jsonl"
    if sha(source) != metadata["files_sha256"]["v2-resolved/event_inventory.jsonl"]:
        raise ValueError("Event inventory differs from its receipt")
    day_map = {d["event_date_et"]: d for line in source.read_bytes().splitlines()
               if (d := json.loads(line))["event_date_et"] in DAYS}
    if set(day_map) != set(DAYS) or any(not d["metadata_ready"] for d in day_map.values()):
        raise ValueError("Predeclared dates are missing or fail the metadata audit")
    binding_path = counts / "input_binding.json"
    binding = common.read_json(binding_path)
    v2 = metadata["observed"]["v2"]
    if (binding["inventory_sha256"] != sha(source) or binding["archive_body_columns"] != ["condition_id", "block_timestamp"]
            or binding["revision"] != v2["archive_revision"] or binding["dataset"] != v2["archive_dataset"]):
        raise ValueError("Independent raw count job uses different source or calendar")
    raw_files = {d: counts / "days" / f"{d}.json" for d in DAYS}
    if any(not p.is_file() for p in raw_files.values()):
        raise ValueError("Expected completed independent raw count checkpoints for all development dates")
    return day_map, raw_files, {"metadata_receipt_sha256":sha(inventory / "completion.json"),
                                "inventory_sha256":sha(source), "raw_count_binding_sha256":sha(binding_path),
                                "dataset":v2["archive_dataset"], "revision":v2["archive_revision"]}


def materialize(day, raw_path, binding, extension):
    raw_expected = common.read_json(raw_path)
    expected = {r["condition_id"]:r for r in raw_expected["contracts"]}
    day_name = day["event_date_et"]
    group = day["event_slug"]
    window = [day["candidate_window_start_utc"], day["candidate_cutoff_utc"]]
    start, cutoff = (int(datetime.fromisoformat(x).timestamp()) for x in window)
    roster = sorted(r["condition_id"] for r in day["contracts"])
    url = f"https://huggingface.co/datasets/{binding['dataset']}/resolve/{binding['revision']}/{day['archive_file']}"
    if (len(roster)!=len(expected) or set(roster)!=expected.keys() or raw_expected["archive_url"]!=url
            or raw_expected["event_date_et"]!=day_name or raw_expected["event_group"]!=group
            or raw_expected["candidate_window_utc"]!=window):
        raise ValueError(f"Independent count roster or timing differs on {day_name}")
    fills = common.query_window(url, roster, start, cutoff, extension)
    raw_times = defaultdict(Counter)
    eligible = defaultdict(lambda: defaultdict(list))
    invalid = Counter()
    for condition, second, amount, prob, side, price, seq, token_direction, taker in fills:
        if condition not in expected or not start<=second<cutoff:
            raise ValueError(f"Read a row outside the declared scope: {day_name}")
        raw_times[condition][second] += 1
        if common.audit.valid_fill(amount,prob,side,price,seq,token_direction,taker):
            eligible[condition][second].append((amount,prob,side))
        else:
            invalid[condition] += 1

    observation_rows, contract_rows = [], []
    for condition in roster:
        times = raw_times[condition]
        old = expected[condition]
        count = sum(times.values())
        actual = (count, len(times), min(times,default=None), max(times,default=None))
        keys = ("archived_fills_in_window","distinct_trade_seconds","first_trade_second","latest_trade_second")
        if actual != tuple(old[k] for k in keys):
            raise ValueError(f"Independent raw-count reconciliation failed: {day_name} {condition}")
        series = []
        for second, bucket in sorted(eligible[condition].items()):
            total = math.fsum(amount for amount,_,_ in bucket)
            series.append({"event_group":group,"condition_id":condition,"onchain_second":second,
                           "trade_count":len(bucket),"total_reported_notional":total,
                           "signed_reported_notional":math.fsum(a*d for a,_,d in bucket),
                           "event_price_reported_notional_weighted":math.fsum(a*p for a,p,_ in bucket)/total})
        valid_count = sum(x["trade_count"] for x in series)
        if valid_count + invalid[condition] != count:
            raise ValueError(f"Raw and valid fill totals do not reconcile: {condition}")
        contract_rows.append({"event_group":group,"condition_id":condition,"window_start_utc":window[0],
                              "cutoff_utc":window[1],"occupied_seconds":len(series),"valid_fills":valid_count})
        observation_rows.extend(series)
    return observation_rows, contract_rows, {"event_date_et":day_name,"archive_url":url,
          "independent_raw_count_sha256":sha(raw_path),"raw_fills":len(fills),"invalid_fills":sum(invalid.values()),
          "invalid_fills_by_condition":dict(invalid)}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--inventory", type=Path, required=True)
    ap.add_argument("--raw-counts", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--httpfs-extension", type=Path)
    args = ap.parse_args()
    calendar, raw_files, binding = development_inputs(args.inventory,args.raw_counts)
    days_folder = args.output/"days"
    days_folder.mkdir(parents=True)
    results, failures = {}, {}
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = {workers.submit(materialize,calendar[d],raw_files[d],binding,args.httpfs_extension):d for d in DAYS}
        for work in as_completed(pending):
            day = pending[work]
            try:
                obs, roster, summary = work.result()
            except Exception as error:
                failures[day] = f"{type(error).__name__}: {error}"
                print(f"{day}: incomplete: {failures[day]}",flush=True)
            else:
                results[day] = (obs,roster,summary)
                write_json(days_folder/f"{day}.json",{"observations":obs,"contracts":roster,"summary":summary})
                print(f"{day}: {len(roster)} contracts, {len(obs)} occupied seconds",flush=True)
    obs = [r for d in sorted(results) for r in results[d][0]]
    roster = [r for d in sorted(results) for r in results[d][1]]
    summaries = [results[d][2] for d in sorted(results)]
    if len({r["condition_id"] for r in roster}) != len(roster):
        raise ValueError("Duplicate contract identifiers across development dates")
    common.write_jsonl(args.output/"observations.jsonl",obs)
    common.write_jsonl(args.output/"contracts.jsonl",roster)
    counts={"event_groups":len(results),"contracts":len(roster),
            "contracts_with_trades":sum(r["occupied_seconds"]>0 for r in roster),
            "raw_fills":sum(r["raw_fills"] for r in summaries),
            "invalid_fills":sum(r["invalid_fills"] for r in summaries),
            "valid_fills":sum(r["trade_count"] for r in obs),"contract_second_rows":len(obs)}
    if counts["raw_fills"] != counts["valid_fills"] + counts["invalid_fills"]:
        raise ValueError("Total raw and normalized fill counts disagree")
    report={**binding,"created_utc":datetime.now(UTC).isoformat(),"role":"V2 engineering development only",
            "predeclared_dates_et":DAYS,"counts":counts,"summaries":summaries,"failures":failures,
            "source_notional_column":"usdc_amount",
            "limits":["Reported V2 notional is kept separate from V1 and is not validated as equivalent across versions.",
                      "Market outcomes and realized payouts were not queried or emitted.",
                      "Pre-cutoff uses on-chain event time, not proof of when observations became available.",
                      "All materialized dates are inspected development data; no held-out split or score is established."]}
    write_json(args.output/"reconciliation.json",report)
    print(json.dumps({"counts":counts,"failures":failures},indent=2),flush=True)
    return 1 if failures else 0


if __name__=="__main__":
    raise SystemExit(main())
