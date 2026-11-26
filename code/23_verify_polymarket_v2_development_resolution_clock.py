"""Verify Polygon resolution identities and inclusion times for the fixed V2 development cohort."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import batched
import json
from pathlib import Path
import re
import runpy
import subprocess

import duckdb


DATES = tuple(str(date(2026, 4, 29) + timedelta(days=offset)) for offset in range(14))
V1_COMMIT = "62f49f613b7bacbdbea80768644db8a965c1de96"
ARCHIVE = f"https://huggingface.co/datasets/TimeSeventeen/Polymarket-v1/resolve/{V1_COMMIT}/CTF/resolutions.parquet"
ARCHIVE_ADVERTISED_SHA256 = "d7f8f6fd23ef15a02774f30fecb5b96b36023cba30f8d2fb48330a44fddb1cad"
EARLIER_CHECK = Path(__file__).with_name("19_verify_polymarket_resolution_blocks.py")
check = runpy.run_path(str(EARLIER_CHECK))
RPC_URLS = (check["RPC"], "https://polygon.gateway.tenderly.co")
CTF, TOPIC = check["CTF"], check["TOPIC"]
FIND_LOG = "eth_getLogs"
GET_HEADER = "eth_getBlockByNumber"


def read_attested_file(receipt_path, relative_path):
    receipt = json.loads(receipt_path.read_bytes())
    body = (receipt_path.parent / relative_path).read_bytes()
    digest = sha256(body).hexdigest()
    if digest != receipt["files_sha256"][relative_path]:
        raise ValueError(f"Input checksum differs from {receipt_path}: {relative_path}")
    return receipt, body, digest


def load_roster(panel):
    panel_receipt = panel / "completion.json"
    receipt, body, contracts_digest = read_attested_file(panel_receipt, "contracts.jsonl")
    if tuple(receipt["predeclared_dates_et"]) != DATES:
        raise ValueError("Use the fixed April 29–May 12, 2026, development receipt")
    contracts = [json.loads(line) for line in body.splitlines()]
    groups = {row["event_group"] for row in contracts}
    approved = {row["condition_id"]: row["event_group"] for row in contracts}
    if len(contracts) != 154 or len(approved) != 154 or len(groups) != 14:
        raise ValueError("The approved development contract roster is incomplete or duplicate")
    if any(not re.fullmatch(r"0x[0-9a-f]{64}", condition) for condition in approved):
        raise ValueError("Invalid development condition ID")

    inventory_receipt = Path(receipt["metadata_inventory_source"])
    _, inventory, inventory_digest = read_attested_file(
        inventory_receipt, "v2-resolved/event_inventory.jsonl"
    )
    approved_slug = re.compile(
        rb'"event_slug"\s*:\s*"(' + b"|".join(re.escape(name.encode()) for name in groups) + rb')"'
    )
    events = [json.loads(line) for line in inventory.splitlines() if approved_slug.search(line)]
    if sorted(event["event_date_et"] for event in events) != list(DATES):
        raise ValueError("The metadata roster does not cover the fixed development dates")
    event_conditions = [
        (contract["condition_id"], event["event_slug"])
        for event in events
        for contract in event["contracts"]
    ]
    if len(event_conditions) != len(approved) or dict(event_conditions) != approved:
        raise ValueError("Inventory and panel disagree on approved condition IDs")
    by_slug = {event["event_slug"]: event for event in events}
    bindings = {
        "panel_receipt": str(panel_receipt.resolve()),
        "panel_receipt_sha256": sha256(panel_receipt.read_bytes()).hexdigest(),
        "contracts_sha256": contracts_digest,
        "inventory_receipt": str(inventory_receipt),
        "inventory_sha256": inventory_digest,
    }
    return approved, by_slug, bindings


def project_archive(conditions, httpfs):
    with duckdb.connect() as connection:
        if httpfs:
            connection.execute("LOAD '" + str(httpfs.resolve()).replace("'", "''") + "'")
        else:
            connection.execute("LOAD httpfs")
        connection.execute("SET http_timeout=30")
        placeholders = ", ".join("?" for _ in conditions)
        records = connection.execute(
            f"SELECT id, condition_id FROM read_parquet(?) WHERE condition_id IN ({placeholders})",
            [ARCHIVE, *sorted(conditions)],
        ).fetchall()
    if Counter(condition for _, condition in records) != Counter(conditions.keys()):
        raise ValueError("Expected exactly one pinned-archive row per approved condition")
    coordinates = {}
    for archive_id, condition in records:
        if not re.fullmatch(r"137_[0-9]+_[0-9]+", archive_id):
            raise ValueError("Unexpected archive resolution ID")
        _, block, log_index = map(int, archive_id.split("_"))
        coordinates[condition] = (block, log_index)
    if len(set(coordinates.values())) != len(conditions):
        raise ValueError("Multiple approved conditions have the same archive log coordinate")
    return coordinates


def rpc_batch(url, requests):
    messages = [
        {"jsonrpc": "2.0", "id": item, "method": method, "params": params}
        for item, (method, params) in requests.items()
    ]
    try:
        response = check["fetch_json"](url, messages)
    except (subprocess.CalledProcessError, json.JSONDecodeError) as error:
        return {}, type(error).__name__
    if not isinstance(response, list):
        return {}, "RPC did not return a batch response"
    results = {}
    response_ids = set()
    for entry in response:
        item = entry.get("id")
        if item not in requests or item in response_ids:
            raise ValueError("Unexpected RPC response ID")
        response_ids.add(item)
        result = entry.get("result")
        method, _ = requests[item]
        if result is not None and (method != FIND_LOG or result):
            results[item] = result
    return results, None


def resolve_batch(blocks_and_conditions):
    pending = {}
    for block, conditions in blocks_and_conditions:
        event_filter = {
            "address": CTF,
            "fromBlock": hex(block),
            "toBlock": hex(block),
            "topics": [TOPIC, sorted(conditions)],
        }
        pending[f"header-{block}"] = (GET_HEADER, [hex(block), False])
        pending[f"logs-{block}"] = (FIND_LOG, [event_filter])
    results = {}
    diagnostics = {}
    for url in RPC_URLS:
        if not pending:
            break
        response, error = rpc_batch(url, {"chain": ("eth_chainId", []), **pending})
        chain = response.pop("chain", None)
        if chain is not None and int(chain, 16) != 137:
            raise ValueError(f"Not Polygon mainnet: {url}")
        if chain is not None:
            results.update({item: (result, url) for item, result in response.items()})
            pending = {item: request for item, request in pending.items() if item not in response}
        diagnostics[url] = {
            "remaining_queries": len(pending),
            "transport_error": error,
            "chain_verified": chain is not None,
        }
    return results, diagnostics


def verify_blocks(coordinates, approved, events, workers):
    blocks = defaultdict(dict)
    for condition, (block, log_index) in coordinates.items():
        blocks[block][condition] = log_index
    with ThreadPoolExecutor(max_workers=workers) as pool:
        batches = list(pool.map(resolve_batch, batched(sorted(blocks.items()), 4)))
    replies = {key: value for results, _ in batches for key, value in results.items()}
    diagnostics = [diagnostic for _, diagnostic in batches]

    rows = []
    for block, approved_indices in sorted(blocks.items()):
        header, header_url = replies.get(f"header-{block}", (None, None))
        logs, logs_url = replies.get(f"logs-{block}", ([], None))
        if header and int(header["number"], 16) != block:
            raise ValueError(f"RPC returned a header for a different block: {block}")
        matches = {}
        for log in logs:
            condition = log["topics"][1].lower()
            if (
                log["address"].lower() != CTF
                or log["topics"][0].lower() != TOPIC
                or int(log["blockNumber"], 16) != block
                or int(log["logIndex"], 16) != approved_indices.get(condition)
                or log.get("removed") is not False
                or condition in matches
            ):
                raise ValueError(f"Unexpected resolution identity at block {block}")
            if header and log["blockHash"].lower() != header["hash"].lower():
                raise ValueError(f"Resolution identity and canonical header disagree: {block}")
            matches[condition] = log["transactionHash"]

        for condition, log_index in sorted(approved_indices.items()):
            event = events[approved[condition]]
            reference_end = datetime.fromisoformat(event["expected_reference_open_utc"]) + timedelta(minutes=1)
            block_time = datetime.fromtimestamp(int(header["timestamp"], 16), UTC) if header else None
            verified = header is not None and condition in matches
            delay = int((block_time - reference_end).total_seconds()) if verified else None
            if delay is not None and delay < 0:
                raise ValueError(f"Resolution appears before the end of the source minute: {condition}")
            rows.append({
                "event_date_et": event["event_date_et"],
                "event_group": event["event_slug"],
                "condition_id": condition,
                "archive_block_number": block,
                "archive_log_index": log_index,
                "canonical_block_hash": header["hash"] if header else None,
                "canonical_block_timestamp_utc": block_time.isoformat() if block_time else None,
                "canonical_header_rpc": header_url,
                "matched_log_transaction_hash": matches.get(condition),
                "matched_log_rpc": logs_url if condition in matches else None,
                "reference_end_utc": reference_end.isoformat(),
                "verified_resolution_delay_seconds": delay,
                "status": (
                    "verified_resolution_inclusion" if verified else
                    "candidate_block_header_only" if header else
                    "archive_coordinate_only"
                ),
            })
    return rows, diagnostics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--httpfs", type=Path, help="Installed DuckDB httpfs extension, if needed")
    parser.add_argument("--workers", type=int, choices=range(2, 5), default=2)
    parser.add_argument("--output", type=Path, required=True, help="A new JSON file in a staging directory")
    args = parser.parse_args()
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("Provide a new file in an existing output directory")

    approved, events, bindings = load_roster(args.panel)
    coordinates = project_archive(approved, args.httpfs)
    print(f"Projected {len(coordinates)} approved archive IDs; checking exact Polygon blocks.", flush=True)
    rows, diagnostics = verify_blocks(coordinates, approved, events, args.workers)
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["event_date_et"]].append(row)

    summary = {}
    for day, group in sorted(by_day.items()):
        delays = [row["verified_resolution_delay_seconds"] for row in group
                  if row["verified_resolution_delay_seconds"] is not None]
        summary[day] = {
            "contracts": len(group),
            "unique_archive_blocks": len({row["archive_block_number"] for row in group}),
            "verified_resolution_logs": len(delays),
            "first_verified_delay_seconds": min(delays, default=None),
            "last_verified_delay_seconds": max(delays, default=None),
        }

    counts = Counter(row["status"] for row in rows)
    report = {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "role": "historical Polygon resolution timing check for the fixed V2 development cohort",
        "status": "complete" if counts["verified_resolution_inclusion"] == len(rows) else "partial",
        "contracts_by_status": dict(counts),
        "unique_archive_blocks": len({block for block, _ in coordinates.values()}),
        "chain_id": 137,
        "ctf_address": CTF,
        "resolution_topic": TOPIC,
        "archive_url": ARCHIVE,
        "archive_advertised_sha256": ARCHIVE_ADVERTISED_SHA256,
        "archive_projection": ["id", "condition_id"],
        "input_bindings": bindings,
        "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "earlier_check_sha256": sha256(EARLIER_CHECK.read_bytes()).hexdigest(),
        "by_day": summary,
        "rpc_batches": diagnostics,
        "limits": [
            "The RPC log response contains opaque event bytes. This check neither decodes nor stores those bytes.",
            "A canonical header without the matching log attests only a candidate block and its timestamp.",
            "Historical inclusion time alone does not establish first publication, consumer receipt, or a maturity rule.",
        ],
        "records": rows,
    }
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(report, out, indent=2)
        out.write("\n")
    print(json.dumps({key: report[key] for key in ("status", "contracts_by_status", "unique_archive_blocks", "by_day")}, indent=2))
    return 0 if report["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
