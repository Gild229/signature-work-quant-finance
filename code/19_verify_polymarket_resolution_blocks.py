"""Verify Polygon settlement inclusion timestamps without extracting payout values."""

import argparse
import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path


RPC = "https://polygon.drpc.org"
CTF = "0x4d97dcd97ec945f40cf65f87097ace5ea0476045"
TOPIC = "0xb44d84d3289691f71497564b85d4233648d9dbae8cbdbb4329f301c3a0185894"


def fetch_json(url, request=None):
    command = ["curl", "-fsSL", "--max-time", "18", "--max-filesize", "2000000"]
    if request is not None:
        command.extend(("-H", "Content-Type: application/json", "--data-binary", json.dumps(request)))
    return json.loads(subprocess.check_output([*command, url]))


def rpc(method, params):
    result = fetch_json(RPC, {"jsonrpc":"2.0", "id":1, "method":method, "params":params})
    if result.get("result") is None or "error" in result:
        raise RuntimeError(f"Public RPC failed {method}: {result.get('error', 'no result')}")
    return result["result"]


def block_span(value):
    try:
        first, last = map(int, value.split(":"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use FIRST:LAST block numbers") from exc
    if not 0 <= first <= last < first + 100:
        raise argparse.ArgumentTypeError("Use a positive span of at most 100 blocks")
    return first, last


def verify_logs(conditions, spans):
    if int(rpc("eth_chainId", []), 16) != 137:
        raise ValueError("The RPC is not on Polygon mainnet")
    rows = {}
    heads = {}
    for first, last in spans:
        event_filter = {"address":CTF, "fromBlock":hex(first), "toBlock":hex(last), "topics":[TOPIC, sorted(conditions)]}
        for log in rpc("eth_getLogs", [event_filter]):
            topic, condition, *_ = log["topics"]
            condition = condition.lower()
            n = int(log["blockNumber"], 16)
            if (topic.lower() != TOPIC or log["address"].lower() != CTF or condition not in conditions
                    or condition in rows or log.get("removed") or not first <= n <= last):
                raise ValueError("Unexpected, noncanonical or duplicate resolution log")
            if n not in heads:
                head = rpc("eth_getBlockByNumber", [hex(n), False])
                if int(head["number"], 16) != n:
                    raise ValueError(f"Unexpected canonical block number: {n}")
                heads[n] = head
            header = heads[n]
            if header["hash"].lower() != log["blockHash"].lower():
                raise ValueError(f"Resolution log and canonical header disagree: {n}")
            rows[condition] = {"condition_id":condition, "block_number":n, "block_hash":header["hash"],
                               "log_index":int(log["logIndex"],16), "transaction_hash":log["transactionHash"],
                               "block_timestamp_utc":datetime.fromtimestamp(int(header["timestamp"],16),UTC).isoformat()}
    if rows.keys() != conditions:
        raise ValueError(f"Missing resolution logs for {len(conditions-rows.keys())} condition IDs")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--block-range", type=block_span, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    receipt = json.loads((args.inventory/"completion.json").read_bytes())
    relative = "v2-resolved/event_inventory.jsonl"
    roster = args.inventory/relative
    body = roster.read_bytes()
    digest = sha256(body).hexdigest()
    if digest != receipt["files_sha256"][relative]:
        raise ValueError("The event inventory no longer matches its receipt")
    if str(args.date) != receipt["v2_development_fill_probe"]["source_date_et"]:
        raise ValueError("This development probe is confined to the previously inspected V2 date")
    matches = [item for line in body.splitlines() if (item := json.loads(line))["event_date_et"] == str(args.date)]
    if len(matches) != 1 or not matches[0]["metadata_ready"]:
        raise ValueError("No unique eligible development roster for this date")
    row, = matches
    conditions = {c["condition_id"] for c in row["contracts"]}
    if len(conditions) != len(row["contracts"]) or not conditions:
        raise ValueError("The approved development roster has duplicate or missing conditions")
    resolved = verify_logs(conditions, args.block_range)

    snapshot = fetch_json(row["gamma_url"])
    metadata = {r["conditionId"].lower():datetime.fromisoformat(r["closedTime"]).astimezone(UTC)
                for r in snapshot["markets"]}
    if metadata.keys() != conditions:
        raise ValueError("Gamma contract roster has changed")
    for condition, record in sorted(resolved.items()):
        record["current_gamma_closed_time_utc"] = metadata[condition].isoformat()
        record["archived_closure_equal_to_block_time"] = record["block_timestamp_utc"] == metadata[condition].isoformat()
    ref_end = datetime.fromisoformat(row["expected_reference_open_utc"]) + timedelta(minutes=1)
    times = sorted(datetime.fromisoformat(x["block_timestamp_utc"]) for x in resolved.values())
    if times[0] < ref_end:
        raise ValueError("Resolution appeared before the reference candle could finish")
    report = {"recorded_utc":datetime.now(UTC).isoformat(), "role":"historical public-chain timing probe on a development event",
              "event_date_et":str(args.date),"inventory_sha256":digest,"rpc_url":RPC,"ctf_address":CTF,
              "event_topic":TOPIC,"block_ranges":args.block_range,"gamma_metadata_url":row["gamma_url"],
              "matched_contracts":len(resolved),"unique_blocks":len({x["block_number"] for x in resolved.values()}),
              "first_resolution_block_time_utc":times[0].isoformat(),"last_resolution_block_time_utc":times[-1].isoformat(),
              "reference_end_utc":ref_end.isoformat(),"last_resolution_delay_seconds":int((times[-1]-ref_end).total_seconds()),
              "gamma_closed_time_equal_rows":sum(x["archived_closure_equal_to_block_time"] for x in resolved.values()),
              "records":list(resolved.values()),
              "limits":["Block time establishes historical inclusion, not knowledge, first publication, confirmation delay or observed receipt.",
                        "The RPC returns log data but the probe never selects a payout field, decodes log data or emits binary outcomes.",
                        "A maturity rule for use by a model remains a separate review decision."]}
    with args.output.open("x",encoding="utf-8") as out:
        json.dump(report,out,indent=2)
        out.write("\n")
    print(json.dumps({k:v for k,v in report.items() if k not in {"records","limits"}},indent=2))


if __name__ == "__main__":
    main()
