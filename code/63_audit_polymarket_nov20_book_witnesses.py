import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryFile
from time import monotonic, sleep

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq


HERE = Path(__file__).resolve().parent
SOURCE_PATH = HERE / "59_audit_polymarket_nov20_v31_books.py"
DEPTH_PATH = HERE / "60_validate_polymarket_nov20_v31_depth.py"
SOURCE = runpy.run_path(str(SOURCE_PATH))
ROOT = SOURCE["ROOT"]
OUTPUT = ROOT / "polymarket_nov20_v31_book_witnesses_20261126"
LEAN = (*SOURCE["COLUMNS"], "row_ordinal")
PROVENANCE = ("row_ordinal", "source_witness", "is_primary_copy", "witness_set", "sequence")
KEYS = ("condition_id", "asset_id", "venue_time_utc", "collector_time_utc")
BYTE_CAP = 8 * 1024 * 1024
RANGE_CAP = 40


def bound_files(folder, receipt, names):
    result = {}
    for name in names:
        payload = (folder / name).read_bytes()
        if SOURCE["digest"](payload) != receipt["files_sha256"][name]:
            raise ValueError(f"The retained {name} differs from its completion receipt")
        result[name] = payload
    return result


def source_inputs():
    coverage = ROOT / "polymarket_later_v31_coverage_20261126"
    observed_depth = ROOT / "polymarket_later_v31_depth_20261126"
    coverage_bytes = (coverage / "completion.json").read_bytes()
    depth_bytes = (observed_depth / "completion.json").read_bytes()
    reference, depth = json.loads(coverage_bytes), json.loads(depth_bytes)
    if (reference["status"] != "completed" or depth["status"] != "completed"
            or depth["input_receipt_sha256"] != SOURCE["digest"](coverage_bytes)
            or reference["runner_sha256"] != SOURCE["digest"](SOURCE_PATH.read_bytes())
            or depth["runner_sha256"] != SOURCE["digest"](DEPTH_PATH.read_bytes())
            or depth["archive_url"] != reference["archive_url"] or depth["manifest_sha256"] != reference["manifest_sha256"]
            or depth["manifest_generation"] != reference["manifest_generation"]
            or depth["source_object_metadata"] != reference["source_object_metadata"]):
        raise ValueError("The retained source and depth receipts are not bound to one generation")
    retained = bound_files(coverage, reference, ("roster.json", "book_identity_times.jsonl"))
    checks = bound_files(observed_depth, depth, ("depth_checks.jsonl",))
    if (depth["input_roster_sha256"] != reference["files_sha256"]["roster.json"]
            or depth["input_book_identities_sha256"] != reference["files_sha256"]["book_identity_times.jsonl"]):
        raise ValueError("Depth checks do not bind to the retained identities")
    original = Counter(tuple(row[field] for field in KEYS) for row in
                       (json.loads(line) for line in retained["book_identity_times.jsonl"].splitlines()))
    rows = [json.loads(line) for line in checks["depth_checks.jsonl"].splitlines()]
    if len(rows) != 50 or Counter(tuple(row[field] for field in KEYS) for row in rows) != original:
        raise ValueError("The depth table does not reproduce all retained identities")
    wanted = set(map(tuple, depth["simultaneous_condition_collector_ms"]))
    targets = defaultdict(dict)
    roster = {(row["condition_id"], row[f"{side}_asset_id"]): side
              for row in json.loads(retained["roster.json"])["markets"] for side in ("yes", "no")}
    for row in rows:
        key = tuple(row[field] for field in KEYS)
        group = key[0], key[3]
        if group not in wanted or row["result"] != "valid_uncrossed_two_sided_depth":
            continue
        side = row["outcome_token_side"]
        if roster.get(key[:2]) != side or side in targets[group]:
            raise ValueError("A retained pair has duplicate or unbound token identities")
        targets[group][side] = key
    if len(wanted) != 19 or set(targets) != wanted or any(set(pair) != {"yes", "no"} for pair in targets.values()):
        raise ValueError("Expected 19 groups with one valid snapshot per outcome token")
    paths = {
        str(coverage / "completion.json"): SOURCE["digest"](coverage_bytes),
        str(observed_depth / "completion.json"): SOURCE["digest"](depth_bytes),
    }
    for directory, contents in ((coverage, retained), (observed_depth, checks)):
        paths.update({str(directory / name): SOURCE["digest"](body) for name, body in contents.items()})
    return reference, targets, paths


class BoundedRanges:
    def __init__(self):
        self.reads = []
        self.bytes_requested = 0
        self.next_request_at = 0.0

    def read(self, part, url, identity, offset, length, purpose):
        size = int(identity["content-length"])
        end = offset + length - 1
        if (not 0 <= offset <= end < size or self.bytes_requested + length > BYTE_CAP
                or len(self.reads) >= RANGE_CAP or length > 4 * 1024 * 1024):
            raise ValueError("The next projected range exceeds the point-audit budget")
        sleep(max(0, self.next_request_at - monotonic()))
        self.next_request_at = monotonic() + 0.35
        self.bytes_requested += length
        record = {"part": part, "offset": offset, "bytes_requested": length, "purpose": purpose}
        self.reads.append(record)
        body, headers = SOURCE["get"](url, length, (offset, end))
        record["bytes_received"] = len(body)
        if (headers.get("status") != 206 or headers.get("content-range") != f"bytes {offset}-{end}/{size}"
                or len(body) != length or any(headers.get(field) != identity[field]
                                              for field in ("x-bz-file-id", "x-bz-info-sha256"))):
            raise ValueError(f"The {part} range did not match the pinned archive object")
        return body


def projection(reader, part, url, identity, columns, choose_groups):
    size = int(identity["content-length"])
    read = lambda offset, length, purpose: reader.read(part, url, identity, offset, length, purpose)
    trailer = read(size - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    footer_at = size - 8 - footer_size
    if trailer[4:] != b"PAR1" or not 0 < footer_size <= 1024 * 1024 or footer_at < 4:
        raise ValueError(f"The {part} has an unexpected Parquet footer")
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_at)
        handle.write(read(footer_at, footer_size, "Parquet footer") + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        groups = choose_groups(parquet.metadata)
        if not groups:
            raise ValueError(f"No certifiable {part} row groups cover the requested rows")
        for group_no in groups:
            group = parquet.metadata.row_group(group_no)
            chunks = {group.column(index).path_in_schema: group.column(index) for index in range(group.num_columns)}
            for name in columns:
                chunk = chunks[name]
                offset = chunk.dictionary_page_offset if chunk.has_dictionary_page else chunk.data_page_offset
                length = chunk.total_compressed_size
                if not 4 <= offset < offset + length <= footer_at:
                    raise ValueError(f"A {part} projected chunk is outside the Parquet data")
                handle.seek(offset)
                handle.write(read(offset, length, f"row group {group_no} {name}"))
        handle.flush()
        return parquet.read_row_groups(groups, columns=columns, use_threads=False), groups


def lean_ordinals(reader, url, headers, reference, expected):
    conditions = {bytes.fromhex(key[0][2:]) for key in expected}

    def choose(metadata):
        numbers = [index for index, _ in SOURCE["find_book_groups"](metadata, conditions)]
        if not set(numbers).issubset(reference["book_row_groups"]):
            raise ValueError("The lean projection escapes the pinned book-only groups")
        return numbers

    table, groups = projection(reader, "lean", url, headers, LEAN, choose)
    table = table.filter(pc.is_in(table["market"].cast(pa.binary()), value_set=pa.array(sorted(conditions), type=pa.binary())))
    binding = {}
    for row in table.to_pylist():
        if row["event_type"] != "book":
            raise ValueError("Unexpected non-book event in the targeted lean projection")
        venue, lag, asset = row["timestamp"], row["recv_lag_ms"], row["asset_id"]
        if venue is None or lag is None or asset is None:
            continue
        collector = venue + timedelta(milliseconds=lag)
        key = ("0x" + row["market"].hex(), str(int.from_bytes(asset, "big")),
               venue.isoformat(timespec="milliseconds"), collector.isoformat(timespec="milliseconds"))
        if key in expected:
            if key in binding or type(row["row_ordinal"]) is not int or row["row_ordinal"] < 0:
                raise ValueError("An exact snapshot identity has ambiguous or invalid lean ordinals")
            binding[key] = row["row_ordinal"]
    if binding.keys() != expected or len(set(binding.values())) != len(expected):
        raise ValueError("The lean file did not bind each snapshot identity to exactly one ordinal")
    return binding, groups


def provenance_by_ordinal(reader, url, headers, ordinals):
    def choose(metadata):
        groups = []
        for index in range(metadata.num_row_groups):
            group = metadata.row_group(index)
            column = next((group.column(i) for i in range(group.num_columns)
                           if group.column(i).path_in_schema == "row_ordinal"), None)
            if column is None or column.statistics is None or not column.statistics.has_min_max:
                raise ValueError("The provenance footer cannot bound an ordinal-only read")
            span = column.statistics
            if any(span.min <= row <= span.max for row in ordinals):
                groups.append(index)
        return groups

    table, groups = projection(reader, "provenance", url, headers, PROVENANCE, choose)
    table = table.filter(pc.is_in(table["row_ordinal"], value_set=pa.array(sorted(ordinals), type=pa.int64())))
    rows = table.to_pylist()
    lookup = {row["row_ordinal"]: row for row in rows}
    if lookup.keys() != ordinals or len(lookup) != len(rows):
        raise ValueError("Provenance did not give exactly one row per target lean ordinal")
    return lookup, groups


def paired_witnesses(targets, binding, provenance, primary):
    pairs = []
    for (condition, collector), sides in sorted(targets.items()):
        clock_rows = {}
        for side, key in sorted(sides.items()):
            ordinal = binding[key]
            row = provenance[ordinal]
            witness = row["source_witness"]
            membership = (row["witness_set"] or "").strip("|").split("|")
            valid = bool(witness and witness in membership and primary is not None
                         and type(row["is_primary_copy"]) is bool and row["is_primary_copy"] == (witness == primary))
            clock_rows[side] = {**dict(zip(KEYS, key, strict=True)), "row_ordinal": ordinal, "source_witness": witness,
                                "witness_set": row["witness_set"], "is_primary_copy": row["is_primary_copy"],
                                "sequence": row["sequence"], "witness_binding_valid": valid}
        yes, no = clock_rows["yes"], clock_rows["no"]
        if not (yes["witness_binding_valid"] and no["witness_binding_valid"]):
            status = "retained_witness_unknown"
        elif yes["source_witness"] == no["source_witness"]:
            status = "same_retained_witness"
        else:
            status = "different_retained_witnesses"
        pairs.append({"condition_id": condition, "collector_time_utc": collector, "status": status,
                      "both_primary_copies": status == "same_retained_witness" and yes["is_primary_copy"] and no["is_primary_copy"],
                      "snapshots": clock_rows})
    return pairs


def run(output):
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing evidence at {output}")
    reference, targets, inputs = source_inputs()
    reader = BoundedRanges()
    report = {
        "status": "blocked",
        "purpose": "Compare retained recorder identity for the 19 already observed November 20 same-collector-millisecond pairs.",
        "development_only": True,
        "expected_pairs": len(targets),
        "same_retained_witness_pairs": None,
        "different_retained_witness_pairs": None,
        "pairs_both_primary": None,
        "unknown_pairs": len(targets),
        "parquet_byte_cap": BYTE_CAP,
        "parquet_range_cap": RANGE_CAP,
        "lean_columns": LEAN,
        "provenance_columns": PROVENANCE,
        "inputs_sha256": inputs,
        "limits": [
            "Same recorder and stored millisecond establish provenance of two stored rows. They do not establish sub-millisecond ordering, continuous book state, market-wide receipt, or executable fills.",
            "Object identity is checked against manifest and range headers. The bounded read does not hash entire Parquet objects.",
        ],
        "new_price_fields_read": False,
        "settlement_fields_read": False,
        "method_outputs_read": False,
        "orders_simulated": 0,
        "strategy_returns_computed": False,
        "formal_protocol_frozen": False,
    }
    rows = []
    try:
        manifest_bytes, _ = SOURCE["get"](reference["manifest_url"], 1_000_000)
        manifest = json.loads(manifest_bytes)
        digest = SOURCE["digest"]
        if digest(manifest_bytes) != reference["manifest_sha256"] or manifest["generation"] != reference["manifest_generation"]:
            raise ValueError("The published manifest differs from the retained generation")
        url = reference["archive_url"]
        filename = url.rsplit("/", 1)[-1]
        lean, = [entry for entry in manifest["files"] if entry["role"] == "lean" and entry["file"] == filename]
        expected_companion = f"{filename.removesuffix('.parquet')}.provenance.parquet"
        provenance, = [entry for entry in manifest["files"] if entry["role"] == "provenance"
                       and entry["file"] == expected_companion]
        if any(lean.get(key) != provenance.get(key) for key in ("category", "sub_tag", "part")):
            raise ValueError("The provenance entry does not identify the exact lean companion part")
        provenance_url = url.rsplit("/", 1)[0] + "/" + expected_companion
        lean_head = SOURCE["archive_head"](url, lean)
        prov_head = SOURCE["archive_head"](provenance_url, provenance)
        if lean_head != reference["source_object_metadata"]:
            raise ValueError("Lean object identity changed from the retained observation")
        report.update(manifest_url=reference["manifest_url"], manifest_generation=manifest["generation"],
                      manifest_sha256=digest(manifest_bytes), lean_url=url, provenance_url=provenance_url,
                      lean_source_identity=lean_head, provenance_source_identity=prov_head,
                      primary_witness=manifest.get("primary_witness"), primary_reason=manifest.get("primary_reason"))
        expected = {key for pair in targets.values() for key in pair.values()}
        ordinals, lean_groups = lean_ordinals(reader, url, lean_head, reference, expected)
        witnesses, provenance_groups = provenance_by_ordinal(reader, provenance_url, prov_head, set(ordinals.values()))
        if (SOURCE["archive_head"](url, lean) != lean_head or SOURCE["archive_head"](provenance_url, provenance) != prov_head
                or digest(SOURCE["get"](reference["manifest_url"], 1_000_000)[0]) != digest(manifest_bytes)):
            raise ValueError("The archive objects or manifest changed during the bounded read")
        rows = paired_witnesses(targets, ordinals, witnesses, manifest.get("primary_witness"))
        counts = Counter(row["status"] for row in rows)
        report.update(status="completed", joined_snapshot_rows=len(witnesses),
                      lean_row_groups=lean_groups, provenance_row_groups=provenance_groups,
                      same_retained_witness_pairs=counts["same_retained_witness"],
                      different_retained_witness_pairs=counts["different_retained_witnesses"],
                      pairs_both_primary=sum(row["both_primary_copies"] for row in rows),
                      unknown_pairs=counts["retained_witness_unknown"])
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, pa.ArrowException) as error:
        report["blocker"] = f"{type(error).__name__}: {error}"
        rows = [{"condition_id": condition, "collector_time_utc": collector,
                 "status": "retained_witness_unknown"} for condition, collector in sorted(targets)]
    output.mkdir(parents=True, exist_ok=False)
    path = output / "paired_book_witnesses.jsonl"
    path.write_text("".join(json.dumps(row, sort_keys=True, allow_nan=False) + "\n" for row in rows))
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), range_reads=reader.reads,
                  parquet_bytes_requested=reader.bytes_requested,
                  parquet_bytes_received=sum(read.get("bytes_received", 0) for read in reader.reads),
                  files_sha256={path.name: SOURCE["digest"](path.read_bytes())},
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()))
    SOURCE["write_json"](output / "completion.json", report)
    print(json.dumps({key: report.get(key) for key in ("status", "same_retained_witness_pairs",
                     "different_retained_witness_pairs", "unknown_pairs", "parquet_bytes_received", "blocker")}))
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    raise SystemExit(run(parser.parse_args().output))
