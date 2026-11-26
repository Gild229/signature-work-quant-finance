import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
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
BOOK_PATH = HERE / "88_capture_polymarket_later_direct_book_ladders.py"
INTAKE_PATH = HERE / "91_intake_polymarket_nov21_24_direct_ladders.py"
BOOK = runpy.run_path(str(BOOK_PATH))
INTAKE = runpy.run_path(str(INTAKE_PATH))
ROOT = BOOK["ROOT"]
OUTPUT = ROOT / "polymarket_nov21_24_archived_tick_grid_20261126"
UPSTREAM = BOOK["OUTPUT"]
INDEX = INTAKE["OUTPUT"]
DAYS = BOOK["DAYS"]
ARCHIVE = BOOK["ARCHIVE"]
RANGES = BOOK["WITNESS"]
KIND = "tick_size_change"
COLUMNS = ("event_type", "market", "asset_id", "timestamp", "recv_lag_ms", "row_ordinal")
TICKS = ("old_tick_size", "new_tick_size")
GRID_PROBES = (Decimal("0.01"), Decimal("0.001"), Decimal("0.0001"))
DOCS = ("https://archive.pendulumflow.com/formats/v3.1",
        "https://docs.polymarket.com/market-data/realtime-data#tick-size-change")


def digest(blob):
    return sha256(blob).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode()


def json_lines(rows):
    return b"".join(canonical(row) for row in rows)


def read_bound(folder, name, bindings):
    receipt_file = folder / "completion.json"
    payload_file = folder / name
    raw_receipt, payload = receipt_file.read_bytes(), payload_file.read_bytes()
    receipt = json.loads(raw_receipt)
    if digest(payload) != receipt["files_sha256"][name]:
        raise ValueError(f"Input differs from the prior validated receipt: {payload_file}")
    bindings[str(receipt_file)] = digest(raw_receipt)
    bindings[str(payload_file)] = digest(payload)
    return receipt, payload


def load_inputs():
    hours, bindings = BOOK["bind_inputs"]()
    receipt, raw = read_bound(UPSTREAM, "direct_ladders.jsonl", bindings)
    _, summary = read_bound(UPSTREAM, "coverage_by_event.json", bindings)
    index_receipt, index_raw = read_bound(INDEX, "source_key_index.jsonl", bindings)
    if (receipt["runner_sha256"] != digest(BOOK_PATH.read_bytes())
            or index_receipt["runner_sha256"] != digest(INTAKE_PATH.read_bytes())
            or index_receipt["raw_ledger_sha256"] != digest(raw)
            or any(bindings.get(path) != value for path, value in receipt["input_files_sha256"].items())
            or receipt["settlement_outcomes_read"] or index_receipt["settlement_outcomes_read"]):
        raise ValueError("Tick scan needs the same bound manifests, books, rosters and code")
    bindings.update({str(path): digest(path.read_bytes()) for path in (BOOK_PATH, INTAKE_PATH)})
    source_rows = [(json.loads(line), digest(line)) for line in raw.splitlines(keepends=True)]
    index_rows = [json.loads(line) for line in index_raw.splitlines()]
    if len(source_rows) != len(index_rows) or len(source_rows) != receipt["total_records"]:
        raise ValueError("Ladder rows do not align with the pinned index")
    books = []
    for (row, line_hash), entry in zip(source_rows, index_rows, strict=True):
        if (entry["source_record_sha256"] != line_hash
                or any(row[key] != entry[key] for key in INTAKE["KEY_FIELDS"])):
            raise ValueError("Ladder entry has a changed source hash or identity")
        if entry["intake_status"] == "direct_ladder_converted":
            books.append((entry, tuple(Decimal(price) for side in ("bids", "asks") for price, _ in row[side])))
    if len(books) != receipt["valid_full_ladders"] or len(books) != index_receipt["full_ladders_converted_and_reloaded"]:
        raise ValueError("The independently retained converted ladder count differs")
    book_coverage = {row["event_date_et"]: row for row in json.loads(summary)}
    if len(book_coverage) != len(hours) or set(book_coverage) != set(DAYS):
        raise ValueError("Unexpected ladder coverage dates")
    return hours, books, book_coverage, bindings


def chunks_for(group):
    return {group.column(index).path_in_schema: group.column(index) for index in range(group.num_columns)}


def group_candidates(metadata, conditions):
    retained, excluded = [], Counter()
    for index in range(metadata.num_row_groups):
        cols = chunks_for(metadata.row_group(index))
        kind = cols["event_type"].statistics
        if kind is not None and kind.has_min_max and not kind.min <= KIND <= kind.max:
            excluded["other_event_type"] += 1
            continue
        market = cols["market"].statistics
        if market is not None and market.has_min_max and not any(market.min <= item <= market.max for item in conditions):
            excluded["other_market"] += 1
            continue
        retained.append(index)
    return retained, dict(excluded)


def positions(rows, roster):
    selected, counts = [], Counter()
    for index, row in enumerate(rows):
        if row["event_type"] != KIND:
            counts["other_event_type_in_candidate_group"] += 1
            continue
        market, asset = (bytes(row[key] or b"") for key in ("market", "asset_id"))
        if market not in roster:
            counts["other_markets"] += 1
            continue
        if asset not in roster[market]:
            counts["target_condition_missing_or_unknown_native_token"] += 1
            continue
        selected.append((index, row, roster[market][asset]))
    return selected, counts


def normalize(row, token_binding, tick, start, end):
    condition, asset, side = token_binding
    stamp, lag, ordinal = (row[key] for key in ("timestamp", "recv_lag_ms", "row_ordinal"))
    old, new = (tick[key] for key in TICKS)
    if (not isinstance(stamp, datetime) or stamp.utcoffset() != timedelta(0)
            or type(lag) is not int or type(ordinal) is not int or ordinal < 0):
        return None, "invalid_source_clock_or_ordinal"
    receive = stamp + timedelta(milliseconds=lag)
    if not start <= receive < end:
        return None, "target_clock_outside_pinned_receive_hour"
    valid_tick = lambda number: isinstance(number, Decimal) and number.is_finite() and 0 < number < 1
    if not valid_tick(new) or (old is not None and (not valid_tick(old) or old == new)):
        return None, "invalid_source_tick_change"
    state = "tick_change_clocks_bound" if stamp <= receive else "tick_change_negative_archive_lag"
    return {"condition_id": condition, "asset_id": asset, "outcome_token_side": side,
            "venue_at_utc": stamp.isoformat(), "received_at_utc": receive.isoformat(), "recv_lag_ms": lag,
            "row_ordinal": ordinal, "old_tick_size": str(old) if old is not None else None,
            "new_tick_size": str(new), "state": state}, state


def chunks(handle, reader, part, url, identity, cols, group, names, footer_start):
    for name in names:
        column = cols[name]
        offset = column.dictionary_page_offset if column.has_dictionary_page else column.data_page_offset
        length = column.total_compressed_size
        if not 4 <= offset < offset + length <= footer_start:
            raise ValueError(f"Projection of {name} lies outside the pinned Parquet data area")
        handle.seek(offset)
        handle.write(reader.read(part, url, identity, offset, length, f"tick candidate group {group} {name}"))
    handle.flush()


def scan_part(reader, entry, origin, roster, start, pinned):
    part = entry["file"]
    expected = {"size": entry["bytes"], "sha256": entry["sha256"]}
    url = f"{origin}/{part}"
    identity = ARCHIVE["archive_head"](url, expected)
    if identity != pinned:
        raise ValueError("Pinned 88 object identity changed")
    size = int(identity["content-length"])
    tail = reader.read(part, url, identity, size - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(tail[:4], "little")
    footer_start = size - footer_size - 8
    if tail[4:] != b"PAR1" or not 0 < footer_size <= 1024 * 1024 or footer_start < 4:
        raise ValueError("Invalid Parquet footer")
    rows, counts = [], Counter()
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_start)
        handle.write(reader.read(part, url, identity, footer_start, footer_size, "Parquet footer") + tail)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        schema = parquet.schema_arrow
        missing = set((*COLUMNS, *TICKS)) - set(schema.names)
        if missing:
            return [], {"state": "projection_schema_missing_fields", "file": part, "missing_columns": sorted(missing)}
        if any(schema.field(field).type != pa.decimal128(9, 4) for field in TICKS):
            raise ValueError("Tick-size field precision or scale differs from the documented schema")
        groups, excluded = group_candidates(parquet.metadata, roster.keys())
        for group in groups:
            cols = chunks_for(parquet.metadata.row_group(group))
            chunks(handle, reader, part, url, identity, cols, group, COLUMNS, footer_start)
            table = parquet.read_row_group(group, columns=COLUMNS, use_threads=False)
            targets, rejections = positions(table.to_pylist(), roster)
            counts.update(rejections)
            if targets:
                chunks(handle, reader, part, url, identity, cols, group, TICKS, footer_start)
                values = parquet.read_row_group(group, columns=TICKS, use_threads=False)
                ticks = values.take(pa.array([position for position, _, _ in targets], type=pa.int64())).to_pylist()
                for (_, source, key), tick in zip(targets, ticks, strict=True):
                    row, state = normalize(source, key, tick, start, start + timedelta(hours=1))
                    counts[state] += 1
                    if row is not None:
                        rows.append({**row, "source_file": part, "source_archive_sha256": entry["sha256"], "row_group": group})
        scanned = parquet.metadata.num_row_groups
    return rows, {"state": "projected", "file": part, "pinned_object": identity, "archive_row_groups": scanned,
                  "tick_candidate_row_groups": groups, "excluded_group_counts": excluded, "row_counts": dict(counts)}


def archive_scan(hours, book_coverage):
    rows, reports = [], []
    saw_access_failure = False
    for day, roster, start, manifest, origin, parts, _ in hours:
        tokens = {bytes.fromhex(condition[2:]): {int(asset).to_bytes(32, "big"): (condition, asset, side)
                                                for side, asset in sides.items()} for condition, sides in roster.items()}
        existing = {row["file"]: row for row in book_coverage[day]["parts"]}
        if len(tokens) != 11 or sum(map(len, tokens.values())) != 22 or set(existing) != {p["file"] for p in parts}:
            raise ValueError("Expected each of 11 conditions to bind two tokens and the complete published part list")
        day_checks, day_rows = [], []
        for part in parts:
            reader = RANGES["BoundedRanges"]()
            selected = []
            retained = existing[part["file"]]
            if retained["state"] != "projected" or saw_access_failure:
                check = {"state": "unvisited_source_binding_or_access_unconfirmed", "file": part["file"]}
            else:
                try:
                    selected, check = scan_part(reader, part, origin, tokens, start, retained["identity"])
                except (ValueError, TypeError, KeyError, OSError, subprocess.CalledProcessError, pa.ArrowException) as error:
                    stderr = getattr(error, "stderr", None)
                    reason = stderr.decode(errors="replace") if isinstance(stderr, bytes) else str(error)
                    saw_access_failure = isinstance(error, subprocess.CalledProcessError) and any(
                        f"error: {status}" in reason for status in (401, 403, 429)
                    )
                    check = {"state": "unverified", "file": part["file"], "reason": f"{type(error).__name__}: {reason[:380]}"}
                sleep(0.4)
            day_checks.append({**check, "range_reads": reader.reads, "range_bytes_requested": reader.bytes_requested})
            day_rows.extend(selected)
        if len({row["row_ordinal"] for row in day_rows}) != len(day_rows):
            raise ValueError("Pinned archive hour repeats an exact transition ordinal")
        day_rows.sort(key=lambda row: (datetime.fromisoformat(row["received_at_utc"]), row["row_ordinal"]))
        rows.extend({"event_date_et": day, "manifest_generation": manifest["manifest_generation"], **row} for row in day_rows)
        reports.append({"event_date_et": day, "window_start_inclusive_utc": start.isoformat(),
                        "window_end_exclusive_utc": (start + timedelta(hours=1)).isoformat(),
                        "projection_complete": all(row["state"] == "projected" for row in day_checks),
                        "manifest_generation": manifest["manifest_generation"], "manifest_sha256": manifest["manifest_sha256"],
                        "retained_target_tick_records": len(day_rows), "parts": day_checks})
    return rows, reports


def grid_stats(books):
    counts = []
    for day in DAYS:
        ladders = [levels for row, levels in books if row["event_date_et"] == day]
        counts.append({"event_date_et": day, "retained_valid_ladders": len(ladders),
                       "ladders_with_any_off_grid_level": {
                           str(grid): sum(any(price % grid != 0 for price in levels) for levels in ladders)
                           for grid in GRID_PROBES},
                       "statistic_implies_authenticated_active_tick": False})
    return counts


def book_neighbors(transitions, books):
    by_token = defaultdict(list)
    for row, levels in books:
        by_token[row["event_date_et"], row["condition_id"], row["asset_id"]].append((row, levels))
    results = []
    for event in transitions:
        start_time = datetime.fromisoformat(event["received_at_utc"])
        venue_time = datetime.fromisoformat(event["venue_at_utc"])
        items = by_token[event["event_date_et"], event["condition_id"], event["asset_id"]]
        lower, higher, tied, conflicts = [], [], [], []
        for book, levels in items:
            received = datetime.fromisoformat(book["received_at_utc"])
            venue = datetime.fromisoformat(book["venue_at_utc"])
            if received == start_time or venue == venue_time:
                tied.append((book, levels))
            elif received < start_time and venue < venue_time:
                lower.append((book, levels))
            elif received > start_time and venue > venue_time:
                higher.append((book, levels))
            else:
                conflicts.append((book, levels))

        def nearest(candidates, later):
            if not candidates or event["state"] != "tick_change_clocks_bound":
                return None
            slot = (min if later else max)(datetime.fromisoformat(row["received_at_utc"]) for row, _ in candidates)
            matching = [(row, levels) for row, levels in candidates if datetime.fromisoformat(row["received_at_utc"]) == slot]
            if len(matching) != 1:
                return {"status": "ambiguous_nearest_capture_tie", "candidate_count": len(matching)}
            book, levels = matching[0]
            tick = event["new_tick_size" if later else "old_tick_size"]
            return {"status": "exact_token_temporal_neighbor_only", "source_record_sha256": book["source_record_sha256"],
                    "book_row_ordinal": book["row_ordinal"], "venue_at_utc": book["venue_at_utc"],
                    "received_at_utc": book["received_at_utc"], "archive_clock_offset_ms": (
                        slot - start_time) // timedelta(milliseconds=1),
                    "compatible_with_transition_tick": all(price % Decimal(tick) == 0 for price in levels) if tick else None}

        results.append({"event_date_et": event["event_date_et"], "condition_id": event["condition_id"], "asset_id": event["asset_id"],
                        "manifest_generation": event["manifest_generation"], "tick_source_row_ordinal": event["row_ordinal"],
                        "earlier_book": nearest(lower, False), "later_book": nearest(higher, True),
                        "book_clock_ties": len(tied), "book_clock_order_conflicts": len(conflicts),
                        "venue_tick_at_book_authenticated": False, "same_recorder_authenticated": False})
    return results


def main(output):
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}")
    hours, books, old_coverage, bindings = load_inputs()
    grids = grid_stats(books)
    transitions, checks = archive_scan(hours, old_coverage)
    neighbors = book_neighbors(transitions, books)
    computed = {"part_projection_by_date.json": canonical(checks), "observed_tick_change_events.jsonl": json_lines(transitions),
                "retained_ladder_grid_summary.json": canonical(grids), "tick_book_clock_neighbors.json": canonical(neighbors)}
    report = {"state": "development_tick_events_projected" if all(check["projection_complete"] for check in checks)
              else "development_tick_events_partially_projected", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "development_only": True, "event_dates_et": DAYS, "manifest_parts": sum(len(check["parts"]) for check in checks),
              "projected_parts": sum(part["state"] == "projected" for check in checks for part in check["parts"]),
              "retained_target_tick_records": len(transitions),
              "strictly_ordered_target_tick_records": sum(row["state"] == "tick_change_clocks_bound" for row in transitions),
              "retained_existing_ladders": len(books), "strict_price_levels_added_or_fetched": 0,
              "source_fields": (*COLUMNS, *TICKS), "sources": DOCS, "retries": 0,
              "range_bytes_requested": sum(part["range_bytes_requested"] for check in checks for part in check["parts"]),
              "starting_tick_known": False, "continuous_tick_state_verified": False, "active_minimum_notional_or_size_known": False,
              "orders_simulated": 0, "model_runs": 0, "settlement_outcomes_read": False, "strategy_returns_calculated": False,
              "source_files_sha256": bindings, "files_sha256": {name: digest(data) for name, data in computed.items()},
              "runner_sha256": digest(Path(__file__).read_bytes()),
              "limitations": ["Published row-group projections only check the retained event stream. Missing or unvisited parts remain unknown.",
                              "An absent event does not authenticate the opening or active tick. Existing level granularity checks a representation, not the venue's admissible order grid.",
                              "An explicit native transition fixes its observed old and new fields. A clock neighbor cannot authenticate continuous tick state, matched recorder clocks or execution.",
                              "No opening-state market fields, provenance shard, settlement fields, or incremental order book prices were queried."]}
    output.mkdir(parents=True, exist_ok=False)
    for name, data in computed.items():
        (output / name).write_bytes(data)
    (output / "completion.json").write_bytes(canonical(report))
    print(f"Verified {report['projected_parts']}/{report['manifest_parts']} archive parts; {len(transitions)} targeted tick changes; {len(books)} retained ladders")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    main(parser.parse_args().output)
