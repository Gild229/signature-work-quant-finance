import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import batched
import json
from pathlib import Path
import re
import runpy
import subprocess

import pyarrow as pa
import pyarrow.compute as pc


HERE = Path(__file__).resolve().parent
FILES = {number: next(HERE.glob(f"{number}_*.py")) for number in (27, 44, 48, 51, 63)}
TRADE, AMOUNTS, FEES, FLOW, PROJECT = (runpy.run_path(str(path)) for path in FILES.values())
SOURCE, ROOT = PROJECT["SOURCE"], PROJECT["ROOT"]
MANIFESTS = ROOT / "polymarket_nov21_25_v31_manifest_20261126"
ROSTER = ROOT / "polymarket_post_fee_threshold_identity_20261126"
OUTPUT = ROOT / "polymarket_post_fee_taker_sample_20261126"
RPC = "https://polygon.drpc.org"
DATES = ("2026-11-21", "2026-11-24")
CHANGE = datetime(2026, 11, 20, 23, 59, tzinfo=UTC)
LIMIT = 3
COLUMNS = ("event_type", "market", "asset_id", "timestamp", "recv_lag_ms", "transaction_hash")
RATES = {label: Fraction(label) for label in ("0.01", "0.05", "0.07", "0.072")}


def digest(data):
    return sha256(data).hexdigest()


def bound(directory, filename, bindings):
    receipt_path, path = directory / "completion.json", directory / filename
    receipt_bytes, payload = receipt_path.read_bytes(), path.read_bytes()
    receipt = json.loads(receipt_bytes)
    if receipt["files_sha256"][filename] != digest(payload):
        raise ValueError(f"The {filename} input differs from its completion receipt")
    bindings.update({str(receipt_path): digest(receipt_bytes), str(path): digest(payload)})
    return payload


def fixed_targets(bindings):
    manifest_rows = [json.loads(line) for line in bound(MANIFESTS, "date_coverage.jsonl", bindings).splitlines()]
    roster_rows = json.loads(bound(ROSTER, "event_rosters.json", bindings))
    if isinstance(roster_rows, dict):
        roster_rows = roster_rows["events"]
    manifests = {row["event_date_et"]: row for row in manifest_rows}
    roster = {row["event_date_et"]: row for row in roster_rows}
    if len(manifests) != len(manifest_rows) or len(roster) != len(roster_rows):
        raise ValueError("Duplicate post-change development dates in the bound inputs")
    targets = []
    for day in DATES:
        event, manifest = roster[day], manifests[day]
        start = datetime.fromisoformat(event["diagnostic_cutoff_utc"])
        if (event["rule_status"] != "exact_later_rule" or manifest["manifest_state"] != "published_crypto_pair"
                or event["diagnostic_cutoff_utc"] != manifest["diagnostic_cutoff_utc"]
                or start != datetime.fromisoformat(f"{day}T11:00:00+00:00") or start <= CHANGE):
            raise ValueError(f"Unverified rule, manifest or fixed time for {day}")
        contracts = sorted(event["contracts"], key=lambda row: Decimal(row["strike_usdt"]))
        if (len(contracts) != 11 or len({Decimal(row["strike_usdt"]) for row in contracts}) != 11
                or any(not re.fullmatch(r"0x[0-9a-f]{64}", row["condition_id"])
                       or not Decimal(row["strike_usdt"]).is_finite() or Decimal(row["strike_usdt"]) <= 0
                       for row in contracts)
                or len({row["condition_id"] for row in contracts}) != 11):
            raise ValueError("The fixed median strike requires 11 distinct valid conditions and strikes")
        token_ids = [row[key] for row in contracts for key in ("yes_asset_id", "no_asset_id")]
        if len(set(token_ids)) != 22 or any(not token.isdecimal() or not 0 < int(token) < 2**256 for token in token_ids):
            raise ValueError("Expected exact Yes and No identifiers for all threshold conditions")
        target = {**contracts[5], "event_date_et": day, "event_group": event["event_slug"], "start": start}
        targets.append((target, manifest))
    return targets


class EmptyProjection(ValueError):
    pass


def trade_groups(metadata, condition):
    keep = []
    for index in range(metadata.num_row_groups):
        group = metadata.row_group(index)
        columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        market, kind = (columns[name].statistics for name in ("market", "event_type"))
        if market is None or not market.has_min_max or kind is None or not kind.has_min_max:
            raise ValueError("Parquet statistics cannot certify an exact trade-type and condition projection")
        if not market.min <= condition <= market.max or not kind.min <= "last_trade_price" <= kind.max:
            continue
        if kind.min != "last_trade_price" or kind.max != "last_trade_price":
            raise ValueError("A potentially matching group mixes trade prints with other event types")
        keep.append(index)
    if not keep:
        raise EmptyProjection("No relevant trade-only row group")
    return keep


def extract_candidates(rows, target):
    start, end = target["start"], target["start"] + timedelta(minutes=15)
    tokens = {target["yes_asset_id"], target["no_asset_id"]}
    chosen, counts = defaultdict(list), Counter()
    for row in rows:
        if row["event_type"] != "last_trade_price" or row["market"] != bytes.fromhex(target["condition_id"][2:]):
            raise ValueError("An unbound archive row passed the trade-only condition projection")
        asset, venue, lag, tx = (row[name] for name in ("asset_id", "timestamp", "recv_lag_ms", "transaction_hash"))
        token = str(int.from_bytes(asset, "big")) if isinstance(asset, bytes) and len(asset) == 32 else None
        if token not in tokens:
            counts["other_or_unbound_token"] += 1
            continue
        if venue is None or lag is None:
            counts["missing_clocks"] += 1
            continue
        collector = venue + timedelta(milliseconds=lag)
        if not start <= collector < end:
            continue
        if not start <= venue <= collector:
            counts["venue_clock_outside_or_inverted"] += 1
            continue
        if not isinstance(tx, bytes) or len(tx) != 32 or not any(tx):
            counts["missing_transaction_id"] += 1
            continue
        clock_row = (collector, venue, token)
        chosen["0x" + tx.hex()].append(clock_row)
    first = sorted((min(prints), tx) for tx, prints in chosen.items())[:LIMIT]
    records = [{key: target[key] for key in ("event_date_et", "event_group", "condition_id", "strike_usdt")}
               | {"transaction_hash": tx, "asset_id": token, "venue_at_utc": venue.isoformat(),
                  "collector_received_at_utc": collector.isoformat(), "archive_rows_for_transaction": len(chosen[tx]),
                  "conflicting_archive_token_identity": len({print_[2] for print_ in chosen[tx]}) != 1}
               for (collector, venue, token), tx in first]
    return records, {**counts, "eligible_distinct_transactions": len(chosen)}


def scan_target(reader, target, expected):
    url = expected["manifest_url"]
    manifest_bytes, header = SOURCE["get"](url, 1_000_000)
    manifest = json.loads(manifest_bytes)
    if (header.get("status") != 200 or manifest["generation"] != expected["manifest_generation"]
            or digest(manifest_bytes) != expected["manifest_sha256"]):
        raise ValueError("Archive generation differs from the bound 64 manifest")
    entries = {entry["file"]: entry for entry in manifest["files"]
               if entry["role"] == "lean" and entry.get("category") == "crypto"}
    wanted = {item["file"]: (item["bytes"], item["sha256"]) for item in expected["crypto_files"] if item["role"] == "lean"}
    if {name: (entry["size"], entry["sha256"]) for name, entry in entries.items()} != wanted:
        raise ValueError("Manifest crypto lean parts do not match the bound file set")
    parts, rows = [], []
    condition = bytes.fromhex(target["condition_id"][2:])
    for filename, entry in sorted(entries.items()):
        object_url = url.rsplit("/", 1)[0] + "/" + filename
        identity = SOURCE["archive_head"](object_url, entry)
        try:
            table, group_ids = PROJECT["projection"](reader, filename, object_url, identity, COLUMNS,
                                                     lambda metadata: trade_groups(metadata, condition))
        except EmptyProjection:
            group_ids = []
        else:
            table = table.filter(pc.equal(table["market"].cast(pa.binary()), pa.scalar(condition, type=pa.binary())))
            rows.extend(table.to_pylist())
        if SOURCE["archive_head"](object_url, entry) != identity:
            raise ValueError("A crypto part changed while reading it")
        parts.append({"url": object_url, "object_identity": identity, "trade_row_groups": group_ids})
    if digest(SOURCE["get"](url, 1_000_000)[0]) != digest(manifest_bytes):
        raise ValueError("Manifest changed during the bounded multi-part scan")
    selected, counts = extract_candidates(rows, target)
    return selected, {"parts": parts, "manifest_sha256": digest(manifest_bytes), "counts": counts}


def rpc_batch(method, calls, attempts):
    output = {}
    for part in batched(calls, 4):
        request = dict(part)
        found, failure = TRADE["chain_audit"]["rpc_batch"](RPC, {"chain": ("eth_chainId", []), **request})
        chain = found.pop("chain", None)
        if chain is not None and int(chain, 16) != 137:
            raise ValueError("The public RPC returned another chain")
        accepted = found if chain is not None else {}
        attempts.append({"method": method, "requested_keys": sorted(request), "returned_keys": sorted(accepted),
                         "failure": failure, "polygon_chain_confirmed": chain is not None})
        output.update(accepted)
        if not accepted:
            break
    return output


def collateral_flow(receipt, selected, maker, fee, gross, side):
    exchange, collateral = FLOW["EXCHANGE"], FLOW["COLLATERAL"]
    charges = [log for log in receipt["logs"] if log["address"].lower() == exchange
               and log["topics"] and log["topics"][0].lower() == FLOW["FEE_CHARGED"]]
    if len(charges) != 1 or fee <= 0:
        raise ValueError("There is no unique nonzero fee charge event")
    charge, = charges
    if FLOW["event_amount"](charge, exchange, FLOW["FEE_CHARGED"], 2) != fee:
        raise ValueError("FeeCharged amount differs from the unique taker fee log")
    receiver = FLOW["address_topic"](charge["topics"][1])
    transfer_logs = [log for log in receipt["logs"] if log["address"].lower() == collateral
                     and log["topics"] and log["topics"][0].lower() == FLOW["TRANSFER"]]
    transfers = [{"from": FLOW["address_topic"](log["topics"][1]), "to": FLOW["address_topic"](log["topics"][2]),
                  "amount_units": FLOW["event_amount"](log, collateral, FLOW["TRANSFER"], 3)}
                 for log in transfer_logs]
    roles = {"taker_owner": selected["maker"], "maker_owner": maker["maker"], "exchange": exchange,
             "fee_receiver": receiver}
    net = FLOW["reconcile"](side, roles, gross, fee, transfers)
    return {"fee_charged_log_index": int(charge["logIndex"], 16), "fee_receiver": receiver,
            "net_collateral_changes_units": net, "fee_charged_and_collateral_transfers_verified": True}


def verify_candidate(target, receipt, header, decimals):
    if target["conflicting_archive_token_identity"]:
        return {**target, "status": "transaction_has_conflicting_archive_tokens"}
    if receipt is None or header is None:
        return {**target, "status": "receipt_or_header_unavailable"}
    tx = target["transaction_hash"]
    block, block_hash = int(receipt["blockNumber"], 16), receipt["blockHash"].lower()
    block_time = datetime.fromtimestamp(int(header["timestamp"], 16), UTC)
    if (receipt["status"] != "0x1" or receipt["transactionHash"].lower() != tx or int(header["number"], 16) != block
            or header["hash"].lower() != block_hash or block_time <= CHANGE):
        return {**target, "status": "receipt_or_header_identity_or_epoch_unverified"}
    logs = receipt["logs"]
    if (len({int(log["logIndex"], 16) for log in logs}) != len(logs)
            or any(log.get("removed", False) or log["transactionHash"].lower() != tx
                   or log["blockHash"].lower() != block_hash or int(log["blockNumber"], 16) != block
                   or int(log["transactionIndex"], 16) != int(receipt["transactionIndex"], 16) for log in logs)):
        raise ValueError("The exact transaction contains mismatched or duplicate log identities")
    matches = [(key, index) for key, index in TRADE["find_taker_logs"](receipt) if str(key[3]) == target["asset_id"]]
    if len(matches) != 1:
        return {**target, "status": "taker_match_missing_or_ambiguous", "matching_taker_logs": len(matches)}
    key, index = matches[0]
    standard, filled_topic = TRADE["STANDARD_EXCHANGE"], TRADE["ORDER_FILLED"]
    filled = [FEES["decode_fill"](log) for log in logs if log["address"].lower() == standard and log["topics"]
              and log["topics"][0].lower() == filled_topic]
    selected = next(fill for fill in filled if fill["log_index"] == index)
    shares, gross = ((selected["taker_amount"], selected["maker_amount"]) if selected["side"] == 0
                     else (selected["maker_amount"], selected["taker_amount"]))
    side = "BUY" if selected["side"] == 0 else "SELL"
    fee = selected["fee"]
    result = {**target, "status": "verified_taker_fee_log", "block_number": block, "block_hash": block_hash,
              "block_time_utc": block_time.isoformat(), "taker_fill_log_index": index, "exchange": standard,
              "taker_side": side, "shares_units": str(shares), "gross_collateral_units": str(gross),
              "fee_collateral_units": str(fee), "order_hash": key[0],
              "collateral_decimals": decimals, "fee_collateral_decimal": str(Decimal(fee).scaleb(-6)) if decimals == 6 else None,
              "fee_charged_and_collateral_transfers_verified": False,
              "fee_rate_arithmetic": None, "receipt_sha256": digest(AMOUNTS["canonical"](receipt)),
              "header_sha256": digest(AMOUNTS["canonical"](header))}
    matches_in_receipt = [log for log in logs if log["address"].lower() == standard and log["topics"]
                          and log["topics"][0].lower() == TRADE["ORDERS_MATCHED"]]
    makers = [fill for fill in filled if fill["log_index"] < index and fill["taker"] == selected["maker"]]
    strict = (len(filled) == 2 and len(matches_in_receipt) == 1 and int(matches_in_receipt[0]["logIndex"], 16) > index
              and FEES["classify"](selected, makers) == "single_same_token_opposite_side_exact_amounts"
              and makers[0]["fee"] == 0 and not selected["builder"] and not selected["metadata"])
    result["strict_single_maker_group"] = strict
    if strict:
        if decimals == 6:
            result["fee_rate_arithmetic"] = {label: FEES["compare_fee"](shares, gross, fee, rate)
                                              for label, rate in RATES.items()}
        try:
            result.update(collateral_flow(receipt, selected, makers[0], fee, gross, side))
        except ValueError as error:
            result["collateral_flow_unverified_reason"] = str(error)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(f"Refusing to overwrite {args.output}")
    inputs = {}
    targets = fixed_targets(inputs)
    reader = PROJECT["BoundedRanges"]()
    selections, windows, stop = [], [], False
    for target, manifest in targets:
        public_target = {key: value for key, value in target.items() if key != "start"}
        observed = {"target": public_target, "status": "archive_window_unknown", "sample": []}
        if not stop:
            try:
                picked, source = scan_target(reader, target, manifest)
                observed.update(source, status="complete_projected_archive_window", sample=picked)
                selections.extend(picked)
            except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, pa.ArrowException) as error:
                observed["blocker"] = type(error).__name__ + ": " + str(error)
                stderr = getattr(error, "stderr", b"") or b""
                stop = bool(re.search(rb"\b(401|403|429)\b", stderr))
        else:
            observed["blocker"] = "Stopped after public archive access limit"
        windows.append(observed)
        print(public_target["event_date_et"], observed["status"], len(observed["sample"]), flush=True)

    attempts = []
    transactions = sorted({row["transaction_hash"] for row in selections if not row["conflicting_archive_token_identity"]})
    receipts = rpc_batch("eth_getTransactionReceipt", [(tx, ("eth_getTransactionReceipt", [tx])) for tx in transactions], attempts)
    blocks = sorted({int(receipt["blockNumber"], 16) for receipt in receipts.values()})
    headers = rpc_batch("eth_getBlockByNumber", [(str(block), ("eth_getBlockByNumber", [hex(block), False]))
                                                for block in blocks], attempts)
    scales = rpc_batch("eth_call", [(str(block), ("eth_call", [{"to": AMOUNTS["PUSD"], "data": "0x313ce567"}, hex(block)]))
                                   for block in blocks if str(block) in headers], attempts)
    records = []
    for target in selections:
        receipt = receipts.get(target["transaction_hash"])
        block = str(int(receipt["blockNumber"], 16)) if receipt else None
        try:
            decimals = int(scales[block], 16) if block in scales else None
            records.append(verify_candidate(target, receipt, headers.get(block), decimals))
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            records.append({**target, "status": "fee_evidence_unverified", "reason": str(error)})
    proof = {
        "rpc_url": RPC,
        "attempts": attempts,
        "headers": {block: {key: header[key] for key in ("number", "hash", "timestamp", "parentHash")}
                    for block, header in headers.items()},
        "collateral_decimals_raw": scales,
        "receipt_exchange_and_collateral_logs": {
            tx: {**{key: receipt[key] for key in ("blockNumber", "blockHash", "transactionHash", "transactionIndex", "status")},
                 "logs": [log for log in receipt["logs"] if log["topics"] and log["topics"][0].lower() in
                          {TRADE["ORDER_FILLED"], TRADE["ORDERS_MATCHED"], FLOW["FEE_CHARGED"], FLOW["TRANSFER"]}
                          and log["address"].lower() in {TRADE["STANDARD_EXCHANGE"], FLOW["COLLATERAL"]}]}
            for tx, receipt in receipts.items()},
    }

    args.output.mkdir(parents=True, exist_ok=False)
    artifacts = {}
    for name, value in (("selected_transactions.json", windows), ("observed_taker_fees.json", records),
                        ("polygon_fee_proof.json", proof)):
        path = args.output / name
        SOURCE["write_json"](path, value)
        artifacts[name] = digest(path.read_bytes())
    matched = [row for row in records if row["status"] == "verified_taker_fee_log"]
    confirmed = sum(row["fee_charged_and_collateral_transfers_verified"] for row in matched)
    summary = {"state": "post_change_selected_taker_fee_sample_audited", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "development_only": True, "date_et": list(DATES), "selected_transactions": len(selections),
               "canonical_taker_fee_logs": len(matched), "fee_charge_and_transfers_verified": confirmed,
               "verification_status_counts": dict(Counter(row["status"] for row in records)),
               "closed_or_live_fee_quotes_used": False, "rule_and_archives": list(windows_row["status"] for windows_row in windows),
               "archive_columns": COLUMNS, "archive_ranges": reader.reads, "archive_bytes_requested": reader.bytes_requested,
               "rpc_attempts": attempts, "runner_sha256": digest(Path(__file__).read_bytes()),
               "source_files_sha256": inputs, "files_sha256": artifacts,
               "dependency_sha256": {str(path): digest(path.read_bytes()) for path in FILES.values()},
               "full_market_tariff_authenticated": False, "outcome_labels_read": False, "formal_protocol_frozen": False,
               "strategy_returns_computed": False, "orders_submitted": 0, "paid_api_calls": 0,
               "limits": ["Fixed development sample first by valid collector clock, at most three observed transactions per date.",
                          "An observed taker fee applies to that selected match. It is not a complete historical tariff, rounding model, or hypothetical strategy cost.",
                          "FeeCharged and exact collateral transfer evidence are a stronger separately identified subset of independently matched taker logs.",
                          "Projected range identity is checked against object headers. No whole archive file is downloaded."]}
    SOURCE["write_json"](args.output / "completion.json", summary)
    print({key: summary[key] for key in ("selected_transactions", "canonical_taker_fee_logs", "fee_charge_and_transfers_verified")})


if __name__ == "__main__":
    main()
