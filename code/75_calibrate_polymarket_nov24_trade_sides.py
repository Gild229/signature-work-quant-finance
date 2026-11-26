import argparse
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryFile

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq


HERE = Path(__file__).resolve().parent
WITNESS_PATH = HERE / "63_audit_polymarket_nov20_book_witnesses.py"
TRADE_PATH = HERE / "27_audit_polymarket_trade_receipt_timing.py"
WITNESS, TRADE = (runpy.run_path(str(path)) for path in (WITNESS_PATH, TRADE_PATH))
SOURCE, ROOT = WITNESS["SOURCE"], WITNESS["ROOT"]
OUTPUT = ROOT / "polymarket_nov24_trade_side_calibration_20261126"
FEE_ROOT = ROOT / "polymarket_post_fee_taker_sample_20261126"
WITNESS_ROOT = ROOT / "polymarket_nov24_fee_book_witness_20261126"
IDENTITY_FIELDS = (*WITNESS["LEAN"], "transaction_hash")
SIDE = "side"
DAY = "2026-11-24"
BYTE_CAP = 4 * 1024 * 1024
RANGE_CAP = 28


def digest(data):
    return sha256(data).hexdigest()


def bound(directory, names, bindings):
    receipt_path = directory / "completion.json"
    raw = receipt_path.read_bytes()
    receipt = json.loads(raw)
    bindings[str(receipt_path)] = digest(raw)
    results = []
    for name in names:
        path = directory / name
        data = path.read_bytes()
        if digest(data) != receipt["files_sha256"][name]:
            raise ValueError(f"Bound artifact changed: {name}")
        bindings[str(path)] = digest(data)
        results.append(json.loads(data))
    return receipt, results


def chain_side(point, proof):
    tx, index = point["transaction_hash"], point["taker_fill_log_index"]
    receipt = proof["receipt_exchange_and_collateral_logs"][tx]
    header = proof["headers"][str(point["block_number"])]
    if (receipt["status"] != "0x1" or receipt["transactionHash"].lower() != tx
            or receipt["blockHash"].lower() != point["block_hash"] or header["hash"].lower() != point["block_hash"]
            or int(receipt["blockNumber"], 16) != point["block_number"] or int(header["number"], 16) != point["block_number"]):
        raise ValueError("Stored Polygon receipt and header disagree with the exact trade")
    matches = [(key, log_index) for key, log_index in TRADE["find_taker_logs"](receipt)
               if str(key[3]) == point["asset_id"]]
    if len(matches) != 1 or matches[0][1] != index or matches[0][0][0] != point["order_hash"]:
        raise ValueError("The stored receipt does not independently identify one exact taker fill")
    side = "BUY" if matches[0][0][2] == 0 else "SELL"
    if side != point["taker_side"]:
        raise ValueError("The independently decoded side differs from the established fee row")
    return side


def read_inputs():
    bindings = {}
    fee_receipt, (fees, selections, proof) = bound(
        FEE_ROOT, ("observed_taker_fees.json", "selected_transactions.json", "polygon_fee_proof.json"), bindings)
    witness_receipt, (witness,) = bound(WITNESS_ROOT, ("fee_book_witness_pair.json",), bindings)
    prior_binding = witness_receipt["input_files_sha256"]
    if any(prior_binding.get(str(FEE_ROOT / name)) != bindings[str(FEE_ROOT / name)]
           for name in ("completion.json", "observed_taker_fees.json", "selected_transactions.json")):
        raise ValueError("The stronger witness sample does not bind to the same fee evidence")
    sample, = [row for row in selections if row["target"]["event_date_et"] == DAY]
    if (sample["status"] != "complete_projected_archive_window" or len(sample["sample"]) != 3 or len(fees) != 3
            or fee_receipt["canonical_taker_fee_logs"] != 3 or witness_receipt["status"] != "completed"
            or not witness_receipt["same_retained_witness"] or not witness_receipt["shared_primary_sequence_order"]
            or witness_receipt["manifest_sha256"] != sample["manifest_sha256"]
            or not all(attempt["polygon_chain_confirmed"] for attempt in proof["attempts"])):
        raise ValueError("Use the three already observed and verified November 24 trades only")
    stronger = witness["point"]["transaction_hash"]
    selected = {point["transaction_hash"]: point for point in sample["sample"]}
    fields = ("transaction_hash", "condition_id", "asset_id", "venue_at_utc", "collector_received_at_utc")
    targets = {}
    for row in fees:
        tx = row["transaction_hash"]
        if (tx in targets or row["event_date_et"] != DAY or row["status"] != "verified_taker_fee_log"
                or row["archive_rows_for_transaction"] != 1 or row["conflicting_archive_token_identity"]
                or any(selected[tx][name] != row[name] for name in fields)):
            raise ValueError("Fee row differs from the one already selected archive print")
        targets[tx] = {name: row[name] for name in fields} | {
            "polygon_taker_side": chain_side(row, proof),
            "taker_fill_log_index": row["taker_fill_log_index"],
            "block_number": row["block_number"],
            "earlier_book_same_primary_witness": tx == stronger,
        }
    if stronger not in targets or sum(r["fee_charged_and_collateral_transfers_verified"] for r in fees) != 1:
        raise ValueError("The stronger book-adjacent target is missing or the sample scope changed")
    trade_witness = witness["records"]["last_trade_price"]
    if (not trade_witness["is_primary_copy"] or trade_witness["source_witness"] != witness_receipt["primary_witness"]
            or any(datetime.fromisoformat(trade_witness[name]) != datetime.fromisoformat(targets[stronger][name])
                   for name in ("venue_at_utc", "collector_received_at_utc"))):
        raise ValueError("The stronger trade coordinates differ from the recorded witness")
    return sample, targets, stronger, trade_witness, witness_receipt, bindings


def group_can_match(group, points):
    columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
    kind = columns["event_type"].statistics
    if kind is None or not kind.has_min_max or (kind.min, kind.max) != ("last_trade_price", "last_trade_price"):
        raise ValueError("The retained Parquet group is no longer exclusively trade prints")
    for point in points:
        venue = datetime.fromisoformat(point["venue_at_utc"])
        received = datetime.fromisoformat(point["collector_received_at_utc"])
        needles = {
            "market": bytes.fromhex(point["condition_id"][2:]),
            "asset_id": int(point["asset_id"]).to_bytes(32, "big"),
            "timestamp": venue,
            "recv_lag_ms": (received - venue) // timedelta(milliseconds=1),
            "transaction_hash": bytes.fromhex(point["transaction_hash"][2:]),
        }
        if all(columns[name].statistics is None or not columns[name].statistics.has_min_max
               or columns[name].statistics.min <= value <= columns[name].statistics.max
               for name, value in needles.items()):
            return True
    return False


def exact_positions(table, targets):
    hashes = pa.array([bytes.fromhex(tx[2:]) for tx in targets], type=pa.binary())
    positions = pc.indices_nonzero(pc.is_in(table["transaction_hash"].cast(pa.binary()), value_set=hashes))
    matched = []
    for index, row in zip(positions.to_pylist(), table.take(positions).to_pylist(), strict=True):
        tx = "0x" + row["transaction_hash"].hex()
        target = targets[tx]
        venue, lag = row["timestamp"], row["recv_lag_ms"]
        condition, asset = row["market"], row["asset_id"]
        if (row["event_type"] != "last_trade_price" or venue is None or lag is None or venue != datetime.fromisoformat(target["venue_at_utc"])
                or venue + timedelta(milliseconds=lag) != datetime.fromisoformat(target["collector_received_at_utc"])
                or condition is None or "0x" + condition.hex() != target["condition_id"]
                or asset is None or str(int.from_bytes(asset, "big")) != target["asset_id"]):
            continue
        ordinal = row["row_ordinal"]
        if type(ordinal) is not int or ordinal < 0:
            raise ValueError("An exact observed trade is missing its physical archive ordinal")
        matched.append((index, tx, ordinal))
    return matched


def read_group_points(reader, part, identity, groups, targets):
    url = part["url"]
    filename = url.rsplit("/", 1)[-1]
    size = int(identity["content-length"])

    def read(offset, length, purpose):
        if reader.bytes_requested + length > BYTE_CAP or len(reader.reads) >= RANGE_CAP:
            raise ValueError("The next range exceeds the narrow trade-side audit budget")
        return reader.read(filename, url, identity, offset, length, purpose)

    trailer = read(size - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    footer_at = size - 8 - footer_size
    if trailer[4:] != b"PAR1" or not 0 < footer_size <= 1024 * 1024 or footer_at < 4:
        raise ValueError("The pinned part has an unsupported Parquet footer")
    rows = []
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_at)
        handle.write(read(footer_at, footer_size, "Parquet footer") + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)

        def fetch(group, names):
            chunks = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
            for name in names:
                chunk = chunks[name]
                offset = chunk.dictionary_page_offset if chunk.has_dictionary_page else chunk.data_page_offset
                length = chunk.total_compressed_size
                if not 4 <= offset < offset + length <= footer_at:
                    raise ValueError("Projected Parquet chunk lies outside the source data")
                handle.seek(offset)
                handle.write(read(offset, length, f"group {group_id} {name}"))
            handle.flush()

        for group_id in groups:
            group = parquet.metadata.row_group(group_id)
            if not group_can_match(group, targets.values()):
                continue
            fetch(group, IDENTITY_FIELDS)
            exact = exact_positions(parquet.read_row_group(group_id, columns=IDENTITY_FIELDS, use_threads=False), targets)
            if not exact:
                continue
            fetch(group, (SIDE,))
            side = parquet.read_row_group(group_id, columns=(SIDE,), use_threads=False)
            indices = pa.array([index for index, _, _ in exact], type=pa.int64())
            values = side.take(indices)[SIDE].to_pylist()
            for (_, tx, ordinal), archive_side in zip(exact, values, strict=True):
                rows.append({"transaction_hash": tx, "row_ordinal": ordinal, "archive_part": filename,
                             "row_group": group_id, "archive_reported_side": archive_side})
    return rows


def summarize(targets, rows, stronger, witness):
    by_tx = {}
    for row in rows:
        tx = row["transaction_hash"]
        if tx in by_tx or tx not in targets:
            raise ValueError("One bound trade matched more than one physical archive row")
        by_tx[tx] = row
    result = []
    for tx, target in targets.items():
        row = by_tx.get(tx)
        if row is None:
            result.append({**target, "status": "archive_side_unresolved", "archive_reported_side": None})
            continue
        if tx == stronger and any(row[key] != witness[key] for key in ("row_ordinal", "archive_part")):
            raise ValueError("The exact book-adjacent trade no longer matches its recorder-bound ordinal")
        observed = row["archive_reported_side"]
        status = ("archive_side_unresolved" if observed not in {"BUY", "SELL"}
                  else "side_agrees" if observed == target["polygon_taker_side"] else "side_disagrees")
        stronger_fields = {"source_witness": witness["source_witness"], "source_sequence": witness["sequence"]} if tx == stronger else {}
        result.append({**target, **row, **stronger_fields, "status": status})
    return result


def run(output):
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}")
    sample, targets, stronger, witness, receipt, inputs = read_inputs()
    reader = WITNESS["BoundedRanges"]()
    manifest_url = receipt["manifest_url"]
    metadata, results, status = [], [], "blocked"
    blocker = None
    try:
        raw, _ = SOURCE["get"](manifest_url, 1_000_000)
        manifest = json.loads(raw)
        if digest(raw) != receipt["manifest_sha256"] or manifest["generation"] != receipt["manifest_generation"]:
            raise ValueError("The published archive hour differs from the pinned generation")
        entries = {row["file"]: row for row in manifest["files"] if row["role"] == "lean" and row.get("category") == "crypto"}
        parts = {part["url"].rsplit("/", 1)[-1]: part for part in sample["parts"]}
        if entries.keys() != parts.keys():
            raise ValueError("The set of crypto lean parts differs from the retained trade scan")
        records = []
        for filename, part in sorted(parts.items()):
            entry = entries[filename]
            head = SOURCE["archive_head"](part["url"], entry)
            if head != part["object_identity"]:
                raise ValueError("The object no longer matches the retained fee trade scan")
            records.extend(read_group_points(reader, part, head, part["trade_row_groups"], targets))
            if SOURCE["archive_head"](part["url"], entry) != head:
                raise ValueError("A lean object changed while reading its bound point records")
            metadata.append({"url": part["url"], "source_object_identity": head, "trade_groups": part["trade_row_groups"]})
        if digest(SOURCE["get"](manifest_url, 1_000_000)[0]) != digest(raw):
            raise ValueError("The archive generation changed during the bounded read")
        results = summarize(targets, records, stronger, witness)
        status = "completed"
    except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError, pa.ArrowException) as error:
        blocker = f"{type(error).__name__}: {error}"
        results = summarize(targets, [], stronger, witness)

    output.mkdir(parents=True, exist_ok=False)
    rows_path = output / "observed_trade_side_comparison.json"
    SOURCE["write_json"](rows_path, results)
    report = {"status": status, "recorded_at_utc": datetime.now(UTC).isoformat(), "development_only": True,
              "scope": "The three observed November 24 trades already matched to taker fills",
              "expected_records": len(targets), "side_agreements": sum(row["status"] == "side_agrees" for row in results),
              "side_disagreements": sum(row["status"] == "side_disagrees" for row in results),
              "side_unknown": sum(row["status"] == "archive_side_unresolved" for row in results),
              "book_adjacent_side_agrees": any(row["transaction_hash"] == stronger and row["status"] == "side_agrees" for row in results),
              "manifest_url": manifest_url, "manifest_sha256": receipt["manifest_sha256"],
              "manifest_generation": receipt["manifest_generation"], "archive_parts": metadata,
              "identity_projection": IDENTITY_FIELDS, "extra_archive_field": SIDE, "projected_ranges": reader.reads,
              "parquet_bytes_received": sum(row.get("bytes_received", 0) for row in reader.reads),
              "runner_sha256": digest(Path(__file__).read_bytes()), "input_files_sha256": inputs,
              "dependency_sha256": {str(path): digest(path.read_bytes()) for path in (WITNESS_PATH, WITNESS["SOURCE_PATH"], TRADE_PATH)},
              "files_sha256": {rows_path.name: digest(rows_path.read_bytes())}, "blocker": blocker,
              "archive_prices_or_sizes_read": False, "new_rpc_requests": 0, "outcomes_read": False, "orders_simulated": 0,
              "historical_execution_verified": False, "formal_rule_inference": False,
              "limits": ["Only three pre-bound point identities were decoded to rows for comparison.",
                         "Compressed projected groups can contain other rows. Archive side attribution is checked only in this sample.",
                         "Sides agreeing does not establish archive-wide reliability or execution feasibility."]}
    SOURCE["write_json"](output / "completion.json", report)
    print(json.dumps({name: report[name] for name in ("status", "side_agreements", "side_disagreements", "side_unknown",
                                                      "parquet_bytes_received", "blocker")}))
    return 0 if status == "completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    raise SystemExit(run(parser.parse_args().output))
