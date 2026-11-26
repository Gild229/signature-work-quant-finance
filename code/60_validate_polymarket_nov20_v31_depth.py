import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryFile

import pyarrow as pa
import pyarrow.parquet as pq


BASELINE = Path(__file__).with_name("59_audit_polymarket_nov20_v31_books.py")
SOURCE = runpy.run_path(str(BASELINE))
ROOT = SOURCE["ROOT"]
INPUT = ROOT / "polymarket_later_v31_coverage_20261126"
MAX_BYTES = 12 * 1024 * 1024
IDENTITY_FIELDS = ("condition_id", "asset_id", "venue_time_utc", "collector_time_utc")
DEPTH_FIELDS = ("bids", "asks")
DEPTH_PATHS = tuple(f"{side}.list.element.{field}" for side in DEPTH_FIELDS for field in ("price", "size"))


def identity(record):
    return tuple(record[field] for field in IDENTITY_FIELDS)


def load_inputs():
    reference_payload = (INPUT / "completion.json").read_bytes()
    reference = json.loads(reference_payload)
    digest = SOURCE["digest"]
    if reference["status"] != "completed" or digest(BASELINE.read_bytes()) != reference["runner_sha256"]:
        raise ValueError("The prior completed identity scan or its runner changed")
    files = {}
    for name in ("roster.json", "book_identity_times.jsonl"):
        files[name] = (INPUT / name).read_bytes()
        if digest(files[name]) != reference["files_sha256"][name]:
            raise ValueError(f"Pinned {name} changed")
    roster = json.loads(files["roster.json"])
    sides = {(row["condition_id"], row[f"{side}_asset_id"]): side
             for row in roster["markets"] for side in ("yes", "no")}
    keys = Counter(identity(json.loads(line)) for line in files["book_identity_times.jsonl"].splitlines())
    known = {bytes.fromhex(key[0][2:]) for key in keys}
    if sum(keys.values()) != 50 or any(key[:2] not in sides for key in keys):
        raise ValueError("Unexpected retained identities or an unbound outcome token")
    return reference, digest(reference_payload), keys, known, sides


def read_range(context, offset, length, purpose):
    size = context["size"]
    end = offset + length - 1
    if not 0 <= offset <= end < size or context["bytes"] + length > MAX_BYTES:
        raise ValueError("Projected range exceeds the byte budget or source object")
    data, headers = SOURCE["get"](context["url"], length, (offset, end))
    context["bytes"] += len(data)
    context["ranges"].append({"offset": offset, "bytes": len(data), "purpose": purpose})
    if (headers.get("status") != 206 or headers.get("content-range") != f"bytes {offset}-{end}/{size}"
            or len(data) != length or any(headers.get(key) != context["identity"][key]
                                         for key in ("x-bz-file-id", "x-bz-info-sha256"))):
        raise ValueError("Depth range did not match the pinned source identity or byte range")
    return data


def matched_depth(context, reference, keys, known):
    trailer = read_range(context, context["size"] - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    if trailer[4:] != b"PAR1" or not 0 < footer_size <= 1024 * 1024:
        raise ValueError("Unexpected Parquet trailer or footer size")
    footer_offset = context["size"] - 8 - footer_size
    footer = read_range(context, footer_offset, footer_size, "Parquet footer")
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_offset)
        handle.write(footer + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        groups = SOURCE["find_book_groups"](parquet.metadata, known)
        group_numbers = [number for number, _ in groups]
        if not set(group_numbers).issubset(reference["book_row_groups"]) or not group_numbers:
            raise ValueError("Depth rows are outside the previously projected book-only groups")
        for number in group_numbers:
            group = parquet.metadata.row_group(number)
            chunks = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
            for name in (*SOURCE["COLUMNS"], *DEPTH_PATHS):
                chunk = chunks[name]
                offset = chunk.dictionary_page_offset if chunk.has_dictionary_page else chunk.data_page_offset
                length = chunk.total_compressed_size
                if not 4 <= offset < offset + length <= footer_offset:
                    raise ValueError("Projected chunk is outside the Parquet data area")
                handle.seek(offset)
                handle.write(read_range(context, offset, length, f"group {number} {name}"))
        handle.flush()
        identity_rows = parquet.read_row_groups(group_numbers, columns=SOURCE["COLUMNS"], use_threads=False)
        observed = Counter()
        indices, identities = [], []
        for index, row in enumerate(identity_rows.to_pylist()):
            condition = row["market"]
            if row["event_type"] != "book":
                raise ValueError("A projected depth group included a non-book event")
            if (condition not in known or row["asset_id"] is None or row["timestamp"] is None
                    or row["recv_lag_ms"] is None):
                continue
            venue = row["timestamp"]
            collector = venue + timedelta(milliseconds=row["recv_lag_ms"])
            key = ("0x" + condition.hex(), str(int.from_bytes(row["asset_id"], "big")),
                   venue.isoformat(timespec="milliseconds"), collector.isoformat(timespec="milliseconds"))
            if key in keys:
                observed[key] += 1
                indices.append(index)
                identities.append(key)
        if observed != keys:
            raise ValueError("Depth projection failed exact identity and multiplicity matching")
        arrays = parquet.read_row_groups(group_numbers, columns=DEPTH_FIELDS, use_threads=False)
        return list(zip(identities, arrays.take(pa.array(indices)).to_pylist(), strict=True)), group_numbers


def levels(array):
    if array is None:
        return []
    if any(not isinstance(level[field], Decimal) or not level[field].is_finite()
           for level in array for field in ("price", "size")):
        raise ValueError("invalid_level_value")
    values = [(level["price"], level["size"]) for level in array]
    if any(not 0 < price < 1 or size <= 0 for price, size in values):
        raise ValueError("price_or_size_out_of_bounds")
    if len({price for price, _ in values}) != len(values):
        raise ValueError("duplicate_price_level")
    return values


def validate(pairs, sides):
    results, valid_by_condition = [], defaultdict(set)
    valid_at = defaultdict(set)
    for key, arrays in pairs:
        result = dict(zip(IDENTITY_FIELDS, key, strict=True))
        result["outcome_token_side"] = sides[key[:2]]
        try:
            bids, asks = levels(arrays["bids"]), levels(arrays["asks"])
            result.update(bid_levels=len(bids), ask_levels=len(asks))
            if not bids or not asks:
                raise ValueError("missing_book_side")
            bid, ask = max(bids), min(asks)
            if bid[0] >= ask[0]:
                raise ValueError("locked_or_crossed")
            result.update(result="valid_uncrossed_two_sided_depth", best_bid=str(bid[0]), best_ask=str(ask[0]),
                          best_bid_size=str(bid[1]), best_ask_size=str(ask[1]))
            valid_by_condition[key[0]].add(result["outcome_token_side"])
            valid_at[key[0], key[3]].add(result["outcome_token_side"])
        except ValueError as error:
            result["result"] = str(error)
        results.append(result)
    synchronized = sorted(key for key, tokens in valid_at.items() if tokens == {"yes", "no"})
    results.sort(key=lambda row: (row["collector_time_utc"], row["condition_id"], row["asset_id"]))
    counts = {"matched_book_records": len(results),
              "records_by_status": dict(Counter(row["result"] for row in results)),
              "valid_uncrossed_records_by_token_side": {side: sum(
                  row["outcome_token_side"] == side and row["result"] == "valid_uncrossed_two_sided_depth"
                  for row in results) for side in ("yes", "no")},
              "tokens_with_valid_depth": sum(map(len, valid_by_condition.values())),
              "conditions_with_either_token_valid": len(valid_by_condition),
              "conditions_with_both_tokens_valid_somewhere": sum(len(tokens) == 2 for tokens in valid_by_condition.values()),
              "conditions_with_both_tokens_valid_at_same_collector_ms": len({key[0] for key in synchronized}),
              "condition_collector_ms_pairs_both_tokens_valid": len(synchronized)}
    return results, counts, synchronized


def run(output):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "blocked", "scope": "50 prebound November 20, 2026 development book identities",
              "max_market_parquet_bytes": MAX_BYTES, "primary_endpoint_evaluated": False,
              "orders_simulated": False, "source_docs": [SOURCE["FORMAT"], SOURCE["AUDIT"]],
              "limits": ["Compressed chunks contain other book rows. Only the prior bound identities are decoded to output arrays and validated.",
                         "Only directly stored lean snapshots are counted. Mirrors and deliberate duplicate suppression can lower measured coverage.",
                         "Equal collector milliseconds are an archive-time equality, not independent synchronized venue receipt or durable depth.",
                         "No forward fill, reconstructed complements or simulated execution."]}
    context = None
    try:
        reference, receipt_digest, keys, conditions, sides = load_inputs()
        manifest, _ = SOURCE["get"](reference["manifest_url"], 1_000_000)
        digest = SOURCE["digest"]
        if digest(manifest) != reference["manifest_sha256"]:
            raise ValueError("The provider manifest no longer matches the prior receipt")
        identity_headers = reference["source_object_metadata"]
        url = reference["archive_url"]
        size = int(identity_headers["content-length"])
        entry = {"size": size, "sha256": identity_headers["x-bz-info-sha256"]}
        if SOURCE["archive_head"](url, entry) != identity_headers:
            raise ValueError("The source object no longer matches the prior receipt")
        context = {"url": url, "size": size, "identity": identity_headers, "bytes": 0, "ranges": []}
        pairs, group_numbers = matched_depth(context, reference, keys, conditions)
        if SOURCE["archive_head"](url, entry) != identity_headers:
            raise ValueError("The source object changed during the depth scan")
        records, counts, simultaneous = validate(pairs, sides)
        (output / "depth_checks.jsonl").write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in records))
        report.update(status="completed", input_receipt_sha256=receipt_digest,
                      input_book_identities_sha256=reference["files_sha256"]["book_identity_times.jsonl"],
                      input_roster_sha256=reference["files_sha256"]["roster.json"],
                      window_utc=reference["window_utc"], archive_url=url, manifest_sha256=digest(manifest),
                      manifest_generation=reference["manifest_generation"], source_object_metadata=identity_headers,
                      arrow_version=pa.__version__, counts=counts, book_row_groups=group_numbers,
                      simultaneous_condition_collector_ms=simultaneous)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        report["failure"] = f"{type(error).__name__}: {error}"
    finally:
        if context is not None:
            report.update(market_parquet_bytes=context["bytes"], range_reads=context["ranges"])
        report["recorded_at_utc"] = datetime.now(UTC).isoformat()
        report["runner_sha256"] = SOURCE["digest"](Path(__file__).read_bytes())
        report["files_sha256"] = {path.name: SOURCE["digest"](path.read_bytes()) for path in output.iterdir()}
        SOURCE["write_json"](output / "completion.json", report)
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_later_v31_depth_20261126")
    raise SystemExit(run(parser.parse_args().output))
