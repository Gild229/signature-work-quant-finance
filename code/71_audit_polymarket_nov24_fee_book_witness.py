import argparse
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess

import pyarrow as pa
import pyarrow.compute as pc


HERE = Path(__file__).resolve().parent
WITNESS_PATH = HERE / "63_audit_polymarket_nov20_book_witnesses.py"
WITNESS = runpy.run_path(str(WITNESS_PATH))
SOURCE, ROOT = WITNESS["SOURCE"], WITNESS["ROOT"]
OUTPUT = ROOT / "polymarket_nov24_fee_book_witness_20261126"
DAY = "2026-11-24"
LEAN = (*WITNESS["LEAN"], "transaction_hash")


def digest(body):
    return sha256(body).hexdigest()


def bound(directory, fields, hashes):
    path = ROOT / directory
    receipt = (path / "completion.json").read_bytes()
    hashes[str(path / "completion.json")] = digest(receipt)
    claimed = json.loads(receipt)
    payloads = []
    for field in fields:
        source = path / field
        data = source.read_bytes()
        if digest(data) != claimed["files_sha256"][field]:
            raise ValueError(f"Input differs from the retained receipt: {field}")
        hashes[str(source)] = digest(data)
        payloads.append(data)
    return claimed, payloads


def prior_pair():
    hashes = {}
    join, (joins,) = bound("polymarket_post_fee_book_and_fee_join_20261126",
                          ("fee_book_observation_pairs.json",), hashes)
    _, (depth_days, snapshots) = bound("polymarket_nov21_24_v31_depth_20261126",
                                     ("date_depth_summary.json", "snapshot_depth_summary.json"), hashes)
    _, (fees, samples) = bound("polymarket_post_fee_taker_sample_20261126",
                               ("observed_taker_fees.json", "selected_transactions.json"), hashes)
    if any(hashes.get(path) != expected for path, expected in join["input_files_sha256"].items()):
        raise ValueError("Fee and depth inputs do not match the earlier point-observation join")
    _, (manifest_lines,) = bound("polymarket_nov21_25_v31_manifest_20261126", ("date_coverage.jsonl",), hashes)
    point, = [row for row in json.loads(joins) if row["event_date_et"] == DAY
              and row["book_evidence"] == "prior_valid_direct_book_observation"]
    if point["archive_time_gap_seconds"] != 0.023 or not point["full_fee_flow_independently_verified"]:
        raise ValueError("The target is not the fixed 23 ms book/fee observation")
    trade, = [row for row in json.loads(fees) if row["transaction_hash"] == point["transaction_hash"]]
    if (trade["status"] != "verified_taker_fee_log" or trade["archive_rows_for_transaction"] != 1
            or not trade["fee_charged_and_collateral_transfers_verified"]
            or any(trade[field] != point[field] for field in ("event_date_et", "condition_id", "asset_id"))
            or trade["collector_received_at_utc"] != point["archive_trade_capture_utc"]
            or trade["block_time_utc"] != point["observed_fee_log_utc"]):
        raise ValueError("The joined trade does not bind to one archive print and verified fee receipt")
    book, = [row for row in json.loads(snapshots) if row["event_date_et"] == DAY
             and row["condition_id"] == point["condition_id"] and row["asset_id"] == point["asset_id"]
             and row["collector_time_utc"] == point["archived_earlier_book_utc"]
             and row["result"] == "valid_uncrossed_two_sided_depth"]
    depth, = [row for row in json.loads(depth_days) if row["event_date_et"] == DAY]
    sample, = [row for row in json.loads(samples) if row["target"]["event_date_et"] == DAY]
    manifest, = [row for row in map(json.loads, manifest_lines.splitlines()) if row["event_date_et"] == DAY]
    if (depth["manifest_sha256"] != sample["manifest_sha256"] or depth["manifest_sha256"] != manifest["manifest_sha256"]
            or depth["manifest_generation"] != manifest["manifest_generation"] or depth["manifest_url"] != manifest["manifest_url"]
            or not depth["status"].startswith("bounded_") or sample["status"] != "complete_projected_archive_window"
            or manifest["manifest_state"] != "published_crypto_pair"):
        raise ValueError("The fixed 64, 66 and 67 evidence does not identify the same archive manifest")
    parts = {row["file"]: row for row in depth["archive_partition_summaries"]}
    trades = {row["url"].rsplit("/", 1)[-1]: row for row in sample["parts"]}
    if parts.keys() != trades.keys() or any(parts[key]["source_object_metadata"] != trades[key]["object_identity"]
                                           or parts[key]["archive_url"] != trades[key]["url"] for key in parts):
        raise ValueError("The prior depth and trade scans disagree about source objects")
    identities = {
        "book": (datetime.fromisoformat(book["venue_time_utc"]), datetime.fromisoformat(book["collector_time_utc"])),
        "last_trade_price": (datetime.fromisoformat(trade["venue_at_utc"]), datetime.fromisoformat(trade["collector_received_at_utc"])),
    }
    return point, book["archive_partition"], identities, {
        filename: {**row, "book_groups": depth["book_groups_checked"][filename],
                   "trade_groups": trades[filename]["trade_row_groups"]} for filename, row in parts.items()
    }, manifest, hashes


def choose_groups(metadata, groups_for_type, identities, condition):
    selected = []
    for event_type, indices in groups_for_type.items():
        venue, collector = identities[event_type]
        lag = (collector - venue) // timedelta(milliseconds=1)
        for index in indices:
            group = metadata.row_group(index)
            chunks = {group.column(number).path_in_schema: group.column(number) for number in range(group.num_columns)}
            kind = chunks["event_type"].statistics
            if kind is None or not kind.has_min_max or (kind.min, kind.max) != (event_type, event_type):
                raise ValueError("The requested group is not exclusively the expected book/trade type")
            spans = ((chunks["market"].statistics, condition), (chunks["timestamp"].statistics, venue),
                     (chunks["recv_lag_ms"].statistics, lag))
            if all(span is None or not span.has_min_max or span.min <= needle <= span.max for span, needle in spans):
                selected.append(index)
    return sorted(set(selected))


def match_ordinals(reader, url, headers, groups_for_type, expected, point):
    condition = bytes.fromhex(point["condition_id"][2:])
    asset = int(point["asset_id"]).to_bytes(32, "big")
    tx = bytes.fromhex(point["transaction_hash"][2:])
    table, groups = WITNESS["projection"](
        reader, url.rsplit("/", 1)[-1], url, headers, LEAN,
        lambda metadata: choose_groups(metadata, groups_for_type, expected, condition),
    )
    exact = pc.and_(pc.equal(table["market"].cast(pa.binary()), pa.scalar(condition, type=pa.binary())),
                    pc.equal(table["asset_id"].cast(pa.binary()), pa.scalar(asset, type=pa.binary())))
    result = {}
    for row in table.filter(exact).to_pylist():
        kind, venue, lag = row["event_type"], row["timestamp"], row["recv_lag_ms"]
        if kind not in groups_for_type:
            raise ValueError("Unexpected event type in the exact paired projection")
        if venue is None or lag is None or (venue, venue + timedelta(milliseconds=lag)) != expected[kind]:
            continue
        if kind == "last_trade_price" and row["transaction_hash"] != tx:
            continue
        ordinal = row["row_ordinal"]
        if kind in result or type(ordinal) is not int or ordinal < 0:
            raise ValueError("An exact record has ambiguous or invalid row ordinals")
        result[kind] = ordinal
    return result, groups


def classify(rows, primary):
    book, print_ = rows["book"], rows["last_trade_price"]
    if any(not row.get("source_witness") or row["source_witness"] not in (row["witness_set"] or "").strip("|").split("|")
           or (primary is not None and row["is_primary_copy"] != (row["source_witness"] == primary))
           for row in rows.values()):
        return {"status": "retained_witness_unknown", "same_retained_witness": None, "shared_primary_sequence_order": None}
    same = book["source_witness"] == print_["source_witness"]
    primary_sequence = book["is_primary_copy"] and print_["is_primary_copy"]
    return {"status": "same_retained_witness" if same else "different_retained_witnesses",
            "same_retained_witness": same, "shared_primary_sequence_order":
                (book["sequence"] < print_["sequence"] if same and primary_sequence else None)}


def run(output):
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}")
    point, book_part, expected, parts, manifest, hashes = prior_pair()
    reader = WITNESS["BoundedRanges"]()
    report = {"status": "blocked", "development_only": True, "scope": "One November 24 direct book and observed fee trade",
              "input_files_sha256": hashes, "new_price_fields_read": False, "settlement_fields_read": False,
              "model_outputs_read": False, "orders_simulated": 0, "strategy_returns_computed": False,
              "historical_execution_verified": False, "uninterrupted_depth_verified": False,
              "same_retained_witness": None,
              "limits": ["Published recorder clock offsets from UTC are not independently measured.",
                         "Read only pinned market/asset/type, transaction ID, venue and collector clock, and provenance fields.",
                         "A nearby archive record does not establish imputed order arrival, queue, continued depth or counterfactual fills."]}
    result = {"point": point, "records": [], "status": "retained_witness_unknown"}
    try:
        manifest_url = manifest["manifest_url"]
        raw, _ = SOURCE["get"](manifest_url, 1_000_000)
        received = json.loads(raw)
        if digest(raw) != manifest["manifest_sha256"] or received["generation"] != manifest["manifest_generation"]:
            raise ValueError("The published manifest is no longer the pinned 64 generation")
        entries = {row["file"]: row for row in received["files"]}
        expected_files = {row["file"]: row for row in manifest["crypto_files"]}
        matches, opened = {}, {}
        order = [book_part, *(name for name in sorted(parts) if name != book_part)]
        for filename in order:
            group_types = {"last_trade_price": parts[filename]["trade_groups"]}
            if filename == book_part:
                group_types["book"] = parts[filename]["book_groups"]
            entry, bound_entry = entries[filename], expected_files[filename]
            if entry["role"] != "lean" or entry["size"] != bound_entry["bytes"] or entry["sha256"] != bound_entry["sha256"]:
                raise ValueError("The lean part differs from the 64 manifest listing")
            url = parts[filename]["archive_url"]
            head = SOURCE["archive_head"](url, entry)
            if head != parts[filename]["source_object_metadata"]:
                raise ValueError("The lean part no longer matches the prior depth and trade evidence")
            local, groups = match_ordinals(reader, url, head, group_types, expected, point)
            if set(matches).intersection(local):
                raise ValueError("An exact record appears in more than one lean part")
            matches.update({kind: (filename, row) for kind, row in local.items()})
            opened[filename] = {"url": url, "object_identity": head, "lean_row_groups": groups}
            if matches.keys() == expected.keys():
                break
        if matches.keys() != expected.keys() or len({v[1] for v in matches.values()}) != 2:
            raise ValueError("Expected two distinct exact ordinals from the pinned lean records")
        by_file = defaultdict(set)
        for filename, ordinal in matches.values():
            by_file[filename].add(ordinal)
        provenance = {}
        for filename, ordinals in by_file.items():
            companion = f"{filename.removesuffix('.parquet')}.provenance.parquet"
            entry, bound_entry = entries[companion], expected_files[companion]
            if (entry["role"] != "provenance" or entry["size"] != bound_entry["bytes"] or entry["sha256"] != bound_entry["sha256"]
                    or any(entry.get(key) != entries[filename].get(key) for key in ("category", "sub_tag", "part"))):
                raise ValueError("The provenance file is not the exact companion of the bound lean part")
            url = manifest_url.rsplit("/", 1)[0] + "/" + companion
            head = SOURCE["archive_head"](url, entry)
            witness_rows, group_ids = WITNESS["provenance_by_ordinal"](reader, url, head, ordinals)
            if SOURCE["archive_head"](url, entry) != head:
                raise ValueError("The provenance companion changed while it was read")
            provenance.update(witness_rows)
            opened[filename].update(provenance_url=url, provenance_object_identity=head, provenance_row_groups=group_ids)
        if (len(provenance) != 2 or digest(SOURCE["get"](manifest_url, 1_000_000)[0]) != digest(raw)
                or any(SOURCE["archive_head"](info["url"], entries[filename]) != info["object_identity"]
                       for filename, info in opened.items())):
            raise ValueError("The pinned archive generation, objects or paired join did not remain exact")
        rows = {}
        for kind, (filename, ordinal) in matches.items():
            venue, collector = expected[kind]
            rows[kind] = {"archive_part": filename, "venue_at_utc": venue.isoformat(timespec="milliseconds"),
                          "collector_received_at_utc": collector.isoformat(timespec="milliseconds"), **provenance[ordinal]}
        classification = classify(rows, received.get("primary_witness"))
        result.update(classification, records=rows, opened_parts=opened,
                      archive_collector_difference_ms=(expected["last_trade_price"][1] - expected["book"][1]) // timedelta(milliseconds=1),
                      venue_timestamp_difference_ms=(expected["last_trade_price"][0] - expected["book"][0]) // timedelta(milliseconds=1))
        report.update(status="completed", **{key: value for key, value in classification.items() if key != "status"},
                      manifest_url=manifest_url, manifest_sha256=digest(raw), manifest_generation=received["generation"],
                      primary_witness=received.get("primary_witness"), primary_reason=received.get("primary_reason"),
                      joined_records=len(provenance), original_trade_identity_count=1)
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError, pa.ArrowException) as error:
        report["blocker"] = f"{type(error).__name__}: {error}"
    output.mkdir(parents=True, exist_ok=False)
    row_path = output / "fee_book_witness_pair.json"
    SOURCE["write_json"](row_path, result)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), range_reads=reader.reads,
                  parquet_bytes_received=sum(row.get("bytes_received", 0) for row in reader.reads),
                  runner_sha256=digest(Path(__file__).read_bytes()),
                  dependency_sha256={str(path): digest(path.read_bytes())
                                     for path in (WITNESS_PATH, WITNESS["SOURCE_PATH"])},
                  files_sha256={row_path.name: digest(row_path.read_bytes())})
    SOURCE["write_json"](output / "completion.json", report)
    print(json.dumps({key: report.get(key) for key in ("status", "same_retained_witness", "primary_witness",
                     "joined_records", "parquet_bytes_received", "blocker")}))
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    raise SystemExit(run(parser.parse_args().output))
