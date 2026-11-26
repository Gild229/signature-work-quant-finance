from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryFile
from time import sleep

import pyarrow as pa
import pyarrow.parquet as pq


HERE = Path(__file__).resolve().parent
PARTITION_CODE = HERE / "66_audit_polymarket_post_fee_depth.py"
SCAN_CODE = HERE / "62_audit_polymarket_later_friday_depth.py"
WITNESS_CODE = HERE / "63_audit_polymarket_nov20_book_witnesses.py"
PARTITIONS = runpy.run_path(str(PARTITION_CODE))
SCAN = PARTITIONS["SCAN"]
WITNESS = runpy.run_path(str(WITNESS_CODE))
ARCHIVE, ROOT, LEVELS = SCAN["BOOKS"], PARTITIONS["ROOT"], SCAN["LEVELS"]
OUTPUT = ROOT / "polymarket_nov21_24_later_direct_ladders_20261126"
DAYS = tuple(f"2026-11-{day}" for day in range(21, 25))
IDENTITY_COLUMNS = (*ARCHIVE["COLUMNS"], "row_ordinal")
LEVEL_COLUMNS = LEVELS["DEPTH_FIELDS"]
WINDOW_START = timedelta(minutes=15)
WINDOW_END = timedelta(hours=1)


def bind_inputs():
    bindings = {}
    root, identities = PARTITIONS["CATALOG"], PARTITIONS["IDENTITIES"]
    coverage = [json.loads(line) for line in SCAN["read_bound"](root, "date_coverage.jsonl", bindings).splitlines()]
    events = json.loads(SCAN["read_bound"](identities, "event_rosters.json", bindings))
    depth = json.loads(SCAN["read_bound"](ROOT / "polymarket_nov21_24_v31_depth_20261126", "date_depth_summary.json", bindings))
    by_coverage = {row["event_date_et"]: row for row in coverage}
    by_event = {row["event_date_et"]: row for row in events}
    by_depth = {row["event_date_et"]: row for row in depth}
    data = []
    for day in DAYS:
        entry, event, previous = by_coverage[day], by_event[day], by_depth[day]
        origin, cutoff = SCAN["site_base"](entry)
        if (entry["manifest_state"] != "published_crypto_pair"
                or entry["manifest_generation"] != previous["manifest_generation"]
                or entry["manifest_sha256"] != previous["manifest_sha256"]
                or previous["status"] not in {"bounded_book_rows_checked", "bounded_book_rows_checked_reused"}
                or datetime.fromisoformat(event["diagnostic_cutoff_utc"]) != cutoff):
            raise ValueError("The independent roster and archive receipts do not bind to one event-hour")
        groups = previous["book_groups_checked"]
        if isinstance(groups, list):
            groups = {previous["archive_url"].rsplit("/", 1)[-1]: groups}
        paths = PARTITIONS["exact_partitions"](entry, cutoff)
        if set(groups) != {item["file"] for item in paths}:
            raise ValueError("Prior bounded projection omits a crypto archive part")
        data.append((day, PARTITIONS["map_roster"](event), cutoff, entry, origin, paths, groups))
    return data, bindings


def exact_books(identities, tokens, start, end):
    retained, reasons = [], Counter()
    for index, row in enumerate(identities):
        if row["event_type"] != "book":
            raise ValueError("Projected group is not book-only")
        asset = (bytes(row["market"] or b""), bytes(row["asset_id"] or b""))
        if asset not in tokens:
            continue
        venue, lag, ordinal = row["timestamp"], row["recv_lag_ms"], row["row_ordinal"]
        if venue is None or type(lag) is not int or type(ordinal) is not int or ordinal < 0:
            reasons["unverifiable_archive_record"] += 1
            continue
        received = venue + timedelta(milliseconds=lag)
        if not start <= received < end:
            continue
        if venue > received:
            reasons["venue_clock_after_receipt"] += 1
            continue
        condition, token, side = tokens[asset]
        retained.append((index, {"condition_id": condition, "asset_id": token, "outcome_token_side": side,
                                 "venue_at_utc": venue.isoformat(), "received_at_utc": received.isoformat(),
                                 "row_ordinal": ordinal, "recv_lag_ms": lag}))
    return retained, reasons


def capture_array(raw):
    try:
        bids, asks = (LEVELS["levels"](raw[name]) for name in LEVEL_COLUMNS)
        if not bids or not asks:
            return {"state": "missing_book_side", "bid_levels": len(bids), "ask_levels": len(asks)}
        if max(bids)[0] >= min(asks)[0]:
            return {"state": "locked_or_crossed", "bid_levels": len(bids), "ask_levels": len(asks)}
    except ValueError as exc:
        return {"state": str(exc)}
    return {"state": "valid_uncrossed_two_sided_depth", "record_type": "direct_snapshot",
            "bids": [[str(price), str(size)] for price, size in sorted(bids, reverse=True)],
            "asks": [[str(price), str(size)] for price, size in sorted(asks)]}


def capture_part(reader, entry, origin, roster, start, end, prior_groups):
    part = entry["file"]
    url = f"{origin}/{part}"
    header = ARCHIVE["archive_head"](url, {"size": entry["bytes"], "sha256": entry["sha256"]})
    read = lambda offset, length, purpose: reader.read(part, url, header, offset, length, purpose)
    size = int(header["content-length"])
    trailer = read(size - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    footer_offset = size - 8 - footer_size
    if trailer[4:] != b"PAR1" or not 0 < footer_size <= 1024 * 1024 or footer_offset < 4:
        raise ValueError("Invalid Parquet footer")
    tokens = {(bytes.fromhex(condition[2:]), int(token).to_bytes(32, "big")): (condition, token, side)
              for condition, ids in roster.items() for side, token in ids.items()}
    rows, counts = [], Counter()
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_offset)
        handle.write(read(footer_offset, footer_size, "Parquet footer") + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        groups = [group for group, _ in ARCHIVE["find_book_groups"](parquet.metadata, [token[0] for token in tokens])]
        if groups != prior_groups:
            raise ValueError("Archive book-only group list changed since the earlier window audit")
        for group in groups:
            record = parquet.metadata.row_group(group)
            columns = {record.column(i).path_in_schema: record.column(i) for i in range(record.num_columns)}

            def fetch(names):
                for name in names:
                    column = columns[name]
                    offset = column.dictionary_page_offset if column.has_dictionary_page else column.data_page_offset
                    length = column.total_compressed_size
                    if not 4 <= offset < offset + length <= footer_offset:
                        raise ValueError("Column lies outside the Parquet data area")
                    handle.seek(offset)
                    handle.write(read(offset, length, f"book group {group} {name}"))
                handle.flush()

            fetch(IDENTITY_COLUMNS)
            identities = parquet.read_row_group(group, columns=IDENTITY_COLUMNS, use_threads=False)
            selected, excluded = exact_books(identities.to_pylist(), tokens, start, end)
            counts.update(excluded)
            if not selected:
                continue
            fetch(LEVELS["DEPTH_PATHS"])
            price_rows = parquet.read_row_group(group, columns=LEVEL_COLUMNS, use_threads=False)
            arrays = price_rows.take(pa.array([index for index, _ in selected])).to_pylist()
            for (_, identity), levels in zip(selected, arrays, strict=True):
                result = capture_array(levels)
                counts[result["state"]] += 1
                rows.append({**identity, **result, "source_file": part, "source_archive_sha256": entry["sha256"]})
    return rows, {"state": "projected", "file": part, "identity": header, "book_groups": groups, "counts": dict(counts)}


def add_development_evidence(data):
    rows, coverage = [], []
    for day, roster, cutoff, entry, origin, paths, groups in data:
        start, end = cutoff + WINDOW_START, cutoff + WINDOW_END
        checks, captured = [], []
        for part in paths:
            reader = WITNESS["BoundedRanges"]()
            try:
                snapshots, status = capture_part(reader, part, origin, roster, start, end, groups[part["file"]])
                captured.extend(snapshots)
            except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
                error = exc.stderr.decode(errors="replace").strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
                status = {"state": "unverified", "file": part["file"], "reason": error}
            status["range_reads"] = reader.reads
            checks.append(status)
            sleep(0.4)
        if len({row["row_ordinal"] for row in captured}) != len(captured):
            raise ValueError("The same archive hour and row ordinal has more than one retained book")
        day_rows = [{**row, "event_date_et": day, "manifest_generation": entry["manifest_generation"]} for row in captured]
        rows.extend(sorted(day_rows, key=lambda row: (row["received_at_utc"], row["row_ordinal"])))
        valid = [row for row in day_rows if row["state"] == "valid_uncrossed_two_sided_depth"]
        status = all(check["state"] == "projected" for check in checks)
        coverage.append({"event_date_et": day, "window_start_inclusive_utc": start.isoformat(),
                         "window_end_exclusive_utc": end.isoformat(), "projection_complete": status,
                         "recorded_books": len(day_rows), "valid_full_ladders": len(valid),
                         "conditions_with_valid_ladders": len({row["condition_id"] for row in valid}), "parts": checks})
        print(f"{day} complete={status} books={len(day_rows)} valid={len(valid)}", flush=True)
    return rows, coverage


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    data, bindings = bind_inputs()
    rows, coverage = add_development_evidence(data)
    OUTPUT.mkdir()
    row_path, day_path = (OUTPUT / filename for filename in ("direct_ladders.jsonl", "coverage_by_event.json"))
    row_path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))
    day_path.write_text(json.dumps(coverage, indent=2, sort_keys=True) + "\n")
    receipt = {"status": "bounded_development_ladders_recorded", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "event_dates_et": list(DAYS), "events_with_complete_projection": sum(r["projection_complete"] for r in coverage),
               "total_records": len(rows), "valid_full_ladders": sum(r["valid_full_ladders"] for r in coverage),
               "observed_direct_ladders_only": True, "continuity_verified": False, "arrival_state_verified": False,
               "settlement_outcomes_read": False, "strategy_returns_calculated": False, "orders_simulated": 0,
               "input_files_sha256": bindings, "files_sha256": {path.name: sha256(path.read_bytes()).hexdigest()
                                                                 for path in (row_path, day_path)},
               "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
               "code_dependencies_sha256": {str(p): sha256(p.read_bytes()).hexdigest()
                                            for p in (PARTITION_CODE, SCAN_CODE, WITNESS_CODE,
                                                      HERE / "60_validate_polymarket_nov20_v31_depth.py",
                                                      HERE / "59_audit_polymarket_nov20_v31_books.py")},
               "limits": "Separate post-cutoff diagnostic ladders, 15 minutes through one hour from the existing cutoff. No decision, delay, stale-state or execution rule is selected. Venue timestamps older than the window remain visible."}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
