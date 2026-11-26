from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import runpy
from subprocess import CalledProcessError
from tempfile import TemporaryFile

import pyarrow as pa
import pyarrow.parquet as pq


HERE = Path(__file__).resolve().parent
WITNESS = runpy.run_path(str(HERE / "63_audit_polymarket_nov20_book_witnesses.py"))
SOURCE = WITNESS["SOURCE"]
ROOT = SOURCE["ROOT"]
DEPTH = runpy.run_path(str(HERE / "60_validate_polymarket_nov20_v31_depth.py"))
OUTPUT = ROOT / "polymarket_nov21_fee_book_witness_20261126"
HOUR = "2026-11-21T05"
START = datetime(2026, 11, 21, 5, tzinfo=UTC)
CAP = 12 * 1024 * 1024
IDENTITY = WITNESS["LEAN"]
MILLISECOND = timedelta(milliseconds=1)


def bound(folder, filename, status, bindings):
    folder = ROOT / folder
    receipt = folder / "completion.json"
    file = folder / filename
    receipt_bytes, data = receipt.read_bytes(), file.read_bytes()
    raw = json.loads(receipt_bytes)
    digest = SOURCE["digest"]
    if raw["status"] != status or digest(data) != raw["files_sha256"][filename]:
        raise ValueError(f"Binding to completed {filename} failed")
    bindings.update({str(receipt): digest(receipt_bytes), str(file): digest(data)})
    return data


def inputs(bindings):
    fees = bound("polymarket_nov21_24_native_fee_field_20261126",
                 "observed_native_fee_metadata.json", "six_prior_fee_fields_reconciled", bindings)
    target, = (row for row in json.loads(fees) if row["event_date_et"] == "2026-11-21")
    coverage = bound("polymarket_nov21_23_precutoff_manifest_20261126", "hour_coverage.jsonl",
                     "completed_manifest_check", bindings)
    manifest, = (row for line in coverage.splitlines() if (row := json.loads(line))["hour_utc"] == HOUR)
    parts = bound("polymarket_nov21_23_precutoff_trade_inputs_20261126", "part_receipts.json",
                  "completed", bindings)
    print_source, = (row for row in json.loads(parts) if row["hour_utc"] == HOUR)
    lean, companion = sorted(manifest["crypto_files"], key=lambda item: item["role"])
    origin = f"https://dl.pendulumflow.com/v3.1/2026-11-21/05"
    seconds = datetime.fromisoformat(target["archive_received_at_utc"]) - START
    if not (seconds == timedelta(milliseconds=8555) and target["aggregate_cash_transfer_verified"]
            and target["fee_collateral_atoms_observed"] > 0
            and manifest["manifest_url"] == f"{origin}/{HOUR}.manifest.json"
            and manifest["manifest_state"] == "published_crypto_pair"
            and manifest["manifest_generation"] == print_source["manifest_generation"]
            == target["manifest_generation"]
            and manifest["manifest_sha256"] == print_source["manifest_sha256"]
            and lean["role"] == "lean" and companion["role"] == "provenance"
            and lean["file"] == print_source["file"] == target["source_archive_file"] == f"{HOUR}.crypto.parquet"
            and companion["file"] == f"{HOUR}.crypto.provenance.parquet"
            and lean["sha256"] == print_source["object_identity"]["x-bz-info-sha256"]
            and print_source["state"] == "verified_projection"
            and all("book" not in item["purpose"] for item in print_source["range_reads"])):
        raise ValueError("Source/date or exact already verified print does not match the bounded request")
    return target, manifest, origin, lean, companion, print_source


class ScanBudget:
    def __init__(self):
        self.parts = {}
        self.headers = []

    @property
    def bytes_requested(self):
        return sum(reader.bytes_requested for reader in self.parts.values())

    def open(self, name, url, entry, pinned=None):
        if name in self.parts:
            raise ValueError("A second source attempt is outside the audit scope")
        self.parts[name] = WITNESS["BoundedRanges"]()
        self.headers.append({"file": name, "url": url})
        head = SOURCE["archive_head"](url, {"size": entry["bytes"], "sha256": entry["sha256"]})
        if pinned is not None and head != pinned:
            raise ValueError("Previously pinned lean object differs")
        self.headers[-1]["object_identity"] = head
        return head

    def read(self, part, url, identity, offset, length, purpose):
        name = url.rsplit("/", 1)[-1]
        if self.bytes_requested + length > CAP:
            raise ValueError("A projected range would exceed the 12 MiB combined budget")
        return self.parts[name].read(name, url, identity, offset, length, purpose)


def range_can_overlap(columns, start, end):
    clock, lag = (columns[name].statistics for name in ("timestamp", "recv_lag_ms"))
    if clock is None or lag is None or not clock.has_min_max or not lag.has_min_max:
        return True
    return (clock.min + timedelta(milliseconds=lag.min) < end
            and clock.max + timedelta(milliseconds=lag.max) >= start)


def matching_positions(table, key, end):
    exact, missing, negative = [], 0, 0
    for position, row in enumerate(table.to_pylist()):
        if row["event_type"] != "book":
            raise ValueError("Projection contained an event other than a direct native book")
        if (row["market"], row["asset_id"]) != key:
            continue
        venue, lag = row["timestamp"], row["recv_lag_ms"]
        if venue is None or lag is None:
            missing += 1
            continue
        received = venue + timedelta(milliseconds=lag)
        if not START <= received < end:
            continue
        if lag < 0:
            negative += 1
        exact.append((position, row["row_ordinal"], venue, received, lag))
    return exact, missing, negative


def exact_depth(arrays):
    bids, asks = (DEPTH["levels"](arrays[name]) for name in DEPTH["DEPTH_FIELDS"])
    if not bids or not asks or max(bids)[0] >= min(asks)[0]:
        return {"depth_status": "not_uncrossed_two_sided", "bid_levels": len(bids), "ask_levels": len(asks)}
    return {"depth_status": "valid_uncrossed_two_sided",
            "bids": [[str(price), str(size)] for price, size in sorted(bids, reverse=True)],
            "asks": [[str(price), str(size)] for price, size in sorted(asks)]}


def lean_scan(budget, target, origin, lean, source_print, diagnostics, books):
    url = f"{origin}/{lean['file']}"
    identity = budget.open(lean["file"], url, lean, source_print["object_identity"])
    read = lambda offset, length, purpose: budget.read(lean["file"], url, identity, offset, length, purpose)
    size = int(identity["content-length"])
    trailer = read(size - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    footer_at = size - 8 - footer_size
    if trailer[4:] != b"PAR1" or footer_at < 4 or not 0 < footer_size <= 1024 * 1024:
        raise ValueError("Unexpected bounded lean Parquet footer")
    key = (bytes.fromhex(target["condition_id"][2:]), int(target["asset_id"]).to_bytes(32, "big"))
    end = datetime.fromisoformat(target["archive_received_at_utc"])
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_at)
        handle.write(read(footer_at, footer_size, "Parquet footer") + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        for index, _ in SOURCE["find_book_groups"](parquet.metadata, [key[0]]):
            group = parquet.metadata.row_group(index)
            columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
            token = columns["asset_id"].statistics
            if token is not None and token.has_min_max and not token.min <= key[1] <= token.max:
                continue
            if not range_can_overlap(columns, START, end):
                continue
            entry = {"group": index, "projected_rows": group.num_rows, "status": "pending"}
            diagnostics.append(entry)

            def fetch(names):
                for name in names:
                    chunk = columns[name]
                    offset = chunk.dictionary_page_offset if chunk.has_dictionary_page else chunk.data_page_offset
                    length = chunk.total_compressed_size
                    if not 4 <= offset < offset + length <= footer_at:
                        raise ValueError("Projected chunk is outside the Parquet data area")
                    handle.seek(offset)
                    handle.write(read(offset, length, f"book group {index} {name}"))
                handle.flush()

            fetch(IDENTITY)
            table = parquet.read_row_group(index, columns=IDENTITY, use_threads=False)
            matches, missing, negative = matching_positions(table, key, end)
            entry.update(exact_token_clock_nulls=missing, negative_lag_matches=negative, book_matches=len(matches))
            if matches:
                fetch(DEPTH["DEPTH_PATHS"])
                levels = parquet.read_row_group(index, columns=DEPTH["DEPTH_FIELDS"], use_threads=False)
                for match, arrays in zip(matches, levels.take(pa.array([row[0] for row in matches])).to_pylist(),
                                         strict=True):
                    _, ordinal, venue, received, lag = match
                    record = {"book_row_ordinal": ordinal, "venue_at_utc": venue.isoformat(),
                              "received_at_utc": received.isoformat(), "recv_lag_ms": lag, "book_group": index}
                    try:
                        record.update(exact_depth(arrays))
                    except ValueError as exc:
                        record.update(depth_status="invalid_levels", reason=str(exc))
                    books.append(record)
            entry["status"] = "projected"


def provenance_scan(budget, books, target, origin, companion, primary):
    valid = [row for row in books if row["depth_status"] == "valid_uncrossed_two_sided"]
    if not valid:
        return []
    print_ordinal = target["archive_row_ordinal"]
    ordinals = {row["book_row_ordinal"] for row in valid} | {print_ordinal}
    if None in ordinals or len(ordinals) != len(valid) + 1:
        raise ValueError("Matching lean rows did not have distinct usable ordinals")
    url = f"{origin}/{companion['file']}"
    head = budget.open(companion["file"], url, companion)
    provenance, groups = WITNESS["provenance_by_ordinal"](budget, url, head, ordinals)
    trade = provenance[print_ordinal]
    for book in valid:
        witness = provenance[book["book_row_ordinal"]]
        collector_delay = datetime.fromisoformat(target["archive_received_at_utc"]) - datetime.fromisoformat(
            book["received_at_utc"])
        venue_delay = datetime.fromisoformat(target["archive_venue_at_utc"]) - datetime.fromisoformat(
            book["venue_at_utc"])
        same = bool(witness["source_witness"] and witness["source_witness"] == trade["source_witness"])
        book.update(book_provenance=witness, trade_provenance=trade, same_retained_witness=same,
                    same_retained_primary=same and witness["source_witness"] == primary
                    and witness["is_primary_copy"] is True and trade["is_primary_copy"] is True,
                    collector_lead_ms=collector_delay // MILLISECOND, venue_lead_ms=venue_delay // MILLISECOND,
                    earlier_on_both_clocks=collector_delay > timedelta() and venue_delay > timedelta()
                    and book["recv_lag_ms"] >= 0)
    return groups


def main():
    bindings = {}
    target, manifest, origin, lean, companion, source_print = inputs(bindings)
    OUTPUT.mkdir(parents=True, exist_ok=False)
    budget, diagnostics, books = ScanBudget(), [], []
    report = {"status": "unknown", "scope": "one previously inspected development token, one UTC archive hour",
              "start_utc_inclusive": START.isoformat(),
              "end_utc_exclusive": target["archive_received_at_utc"], "clock": "venue timestamp plus recv_lag_ms",
              "exact_fee_print": target, "manifest_sha256": manifest["manifest_sha256"],
              "manifest_generation": manifest["manifest_generation"], "combined_parquet_byte_cap": CAP,
              "input_files_sha256": bindings, "projected_book_groups": diagnostics, "retries": 0,
              "settlement_outcomes_read": False, "models_run": 0, "orders_placed_or_simulated": 0,
              "receipt_read_limits": ["Book unavailability applies only to retained direct native rows in this window.",
                                      "Earlier books, earlier-hour state, updates and capture continuity are unaudited.",
                                      "Third-party archive clocks are not order arrival or executable fill evidence.",
                                      "Observed fee is specific to the existing actual transaction."]}
    try:
        lean_scan(budget, target, origin, lean, source_print, diagnostics, books)
        report["lean_projection_complete"] = True
        report["provenance_groups"] = provenance_scan(budget, books, target, origin, companion,
                                                       manifest["capture_metadata"]["primary_witness"])
        report["status"] = "completed_with_unknown_target_clocks" if any(
            row["exact_token_clock_nulls"] for row in diagnostics) else "completed"
    except CalledProcessError as exc:
        report["failure"] = exc.stderr.decode("utf-8", errors="replace").strip()
    except (ValueError, OSError, KeyError) as exc:
        report["failure"] = f"{type(exc).__name__}: {exc}"
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), head_attempts=budget.headers,
                  bytes_requested=budget.bytes_requested,
                  range_reads=[record for reader in budget.parts.values() for record in reader.reads],
                  exact_native_books=len(books), valid_native_books=sum(
                      row["depth_status"] == "valid_uncrossed_two_sided" for row in books),
                  strictly_earlier_same_retained_witness_books=sum(bool(
                      row.get("same_retained_witness") and row.get("earlier_on_both_clocks")) for row in books),
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()))
    for helper in ("63_audit_polymarket_nov20_book_witnesses.py", "59_audit_polymarket_nov20_v31_books.py",
                   "60_validate_polymarket_nov20_v31_depth.py"):
        path = HERE / helper
        bindings[str(path)] = SOURCE["digest"](path.read_bytes())
    SOURCE["write_json"](OUTPUT / "exact_prior_native_books.json", books)
    report["files_sha256"] = {path.name: SOURCE["digest"](path.read_bytes()) for path in OUTPUT.iterdir()}
    SOURCE["write_json"](OUTPUT / "completion.json", report)
    return 0 if report["status"].startswith("completed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
