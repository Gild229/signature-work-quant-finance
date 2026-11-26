import argparse
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError
from tempfile import TemporaryFile

import pyarrow as pa
import pyarrow.parquet as pq


HERE = Path(__file__).resolve().parent
PRIOR = HERE / "139_audit_polymarket_nov21_fee_book_witness.py"
BASE = runpy.run_path(str(PRIOR))
SOURCE, DEPTH = (BASE[name] for name in ("SOURCE", "DEPTH"))
ROOT = BASE["ROOT"]
WINDOW_MS = {"2026-11-22": 1069, "2026-11-23": 1145}


def inputs(date, bindings):
    bound = BASE["bound"]
    previous = "polymarket_nov21_fee_book_witness_20261126"
    bound(previous, "exact_prior_native_books.json", "completed", bindings)
    reference = json.loads((ROOT / previous / "completion.json").read_bytes())
    sha = SOURCE["digest"](PRIOR.read_bytes())
    if sha != reference["runner_sha256"]:
        raise ValueError("The shared range audit runner differs from its prior receipt")
    bindings[str(PRIOR)] = sha
    for name, expected in reference["input_files_sha256"].items():
        if SOURCE["digest"](Path(name).read_bytes()) != expected:
            raise ValueError(f"Existing range-audit input changed: {Path(name).name}")
        bindings[name] = expected
    fee = bound("polymarket_nov21_24_native_fee_field_20261126", "observed_native_fee_metadata.json",
                "six_prior_fee_fields_reconciled", bindings)
    coverage = bound("polymarket_nov21_23_precutoff_manifest_20261126", "hour_coverage.jsonl",
                     "completed_manifest_check", bindings)
    parts = bound("polymarket_nov21_23_precutoff_trade_inputs_20261126", "part_receipts.json",
                  "completed", bindings)
    target, = (row for row in json.loads(fee) if row["event_date_et"] == date)
    hour = f"{date}T05"
    origin = f"https://dl.pendulumflow.com/v3.1/{date}/05"
    manifest, = (row for line in coverage.splitlines() if (row := json.loads(line))["hour_utc"] == hour)
    lean_name = f"{hour}.crypto.bitcoin.parquet"
    lean, companion = sorted((file for file in manifest["crypto_files"] if file["sub_tag"] == "bitcoin"),
                             key=lambda file: file["role"])
    print_source, = (part for part in json.loads(parts) if part["file"] == lean_name)
    start, end, venue = (datetime.fromisoformat(stamp) for stamp in (
        manifest["hour_start_utc"], target["archive_received_at_utc"], target["archive_venue_at_utc"]))
    if not (start == datetime.fromisoformat(f"{hour}:00:00+00:00") and start <= venue < end
            and end - start == timedelta(milliseconds=WINDOW_MS[date])
            and target["aggregate_cash_transfer_verified"] and target["fee_collateral_atoms_observed"] > 0
            and manifest["manifest_url"] == f"{origin}/{hour}.manifest.json"
            and manifest["manifest_state"] == "published_crypto_pair"
            and manifest["manifest_generation"] == target["manifest_generation"] == print_source["manifest_generation"]
            and print_source["manifest_sha256"] == manifest["manifest_sha256"]
            and print_source["archive_url"] == f"{origin}/{lean_name}"
            and print_source["state"] == "verified_projection"
            and lean["role"] == "lean" and companion["role"] == "provenance"
            and lean["file"] == lean_name == target["source_archive_file"]
            and companion["file"] == f"{hour}.crypto.bitcoin.provenance.parquet"
            and lean["sha256"] == print_source["object_identity"]["x-bz-info-sha256"]):
        raise ValueError("Exact fee point and pinned local archive receipts do not agree")
    return target, manifest, origin, lean, companion, print_source, start, end


def fetch_chunks(handle, read, columns, wanted, group, footer_at):
    for name in wanted:
        chunk = columns[name]
        at = chunk.dictionary_page_offset if chunk.has_dictionary_page else chunk.data_page_offset
        length = chunk.total_compressed_size
        if not 4 <= at < at + length <= footer_at:
            raise ValueError("Projected chunk lies outside the Parquet data area")
        handle.seek(at)
        handle.write(read(at, length, f"book group {group} {name}"))
    handle.flush()


def eligible_positions(table, key, start, end):
    matches, clock_nulls = [], 0
    for position, row in enumerate(table.to_pylist()):
        if row["event_type"] != "book":
            raise ValueError("A projected book group contains another event type")
        if (row["market"], row["asset_id"]) != key:
            continue
        venue, lag = row["timestamp"], row["recv_lag_ms"]
        if venue is None or lag is None:
            clock_nulls += 1
            continue
        received = venue + timedelta(milliseconds=lag)
        if start <= received < end:
            matches.append((position, row["row_ordinal"], venue, received, lag))
    return matches, clock_nulls


def lean_scan(budget, target, origin, lean, pin, start, end, diagnostics, books):
    url = f"{origin}/{lean['file']}"
    identity = budget.open(lean["file"], url, lean, pin)
    read = lambda offset, length, purpose: budget.read(lean["file"], url, identity, offset, length, purpose)
    size = int(identity["content-length"])
    trailer = read(size - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    footer_at = size - 8 - footer_size
    if trailer[4:] != b"PAR1" or footer_at < 4 or not 0 < footer_size <= 1024 * 1024:
        raise ValueError("Invalid lean Parquet footer")
    key = (bytes.fromhex(target["condition_id"][2:]), int(target["asset_id"]).to_bytes(32, "big"))
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_at)
        handle.write(read(footer_at, footer_size, "Parquet footer") + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        for index, _ in SOURCE["find_book_groups"](parquet.metadata, [key[0]]):
            group = parquet.metadata.row_group(index)
            cols = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
            token = cols["asset_id"].statistics
            if token is not None and token.has_min_max and not token.min <= key[1] <= token.max:
                continue
            if not BASE["range_can_overlap"](cols, start, end):
                continue
            entry = {"group": index, "projected_rows": group.num_rows, "status": "pending"}
            diagnostics.append(entry)
            fields = BASE["IDENTITY"]
            fetch_chunks(handle, read, cols, fields, index, footer_at)
            selected, clock_nulls = eligible_positions(
                parquet.read_row_group(index, columns=fields, use_threads=False), key, start, end)
            entry.update(book_matches=len(selected), exact_token_clock_nulls=clock_nulls)
            if selected:
                fetch_chunks(handle, read, cols, DEPTH["DEPTH_PATHS"], index, footer_at)
                table = parquet.read_row_group(index, columns=DEPTH["DEPTH_FIELDS"], use_threads=False)
                depths = table.take(pa.array([row[0] for row in selected])).to_pylist()
                for (_, ordinal, venue, received, lag), depth in zip(selected, depths, strict=True):
                    row = {"book_row_ordinal": ordinal, "book_group": index, "venue_at_utc": venue.isoformat(),
                           "received_at_utc": received.isoformat(), "recv_lag_ms": lag}
                    try:
                        row.update(BASE["exact_depth"](depth))
                    except ValueError as exc:
                        row.update(depth_status="invalid_levels", reason=str(exc))
                    books.append(row)
            entry["status"] = "projected"


def run(date):
    output = ROOT / f"polymarket_nov{date[-2:]}_fee_book_witness_20261126"
    output.mkdir(parents=True, exist_ok=False)
    bindings, diagnostics, books = {}, [], []
    budget = BASE["ScanBudget"]()
    report = {"status": "local_source_binding_failed", "scope_et": date,
              "development_only": True, "retries": 0, "combined_parquet_byte_cap": BASE["CAP"],
              "projected_book_groups": diagnostics, "input_files_sha256": bindings,
              "primary_endpoint_evaluated": False, "models_run": 0, "orders_placed_or_simulated": 0,
              "settlement_outcomes_read": False,
              "limits": ["This audit queries only the tagged BTC file that carries the exact fee print.",
                         "Absence is restricted to retained direct native snapshots and usable archive clocks.",
                         "Earlier hours, incremental changes and capture continuity are outside the audit.",
                         "Archive timing and displayed quotes do not establish placement or fills."]}
    try:
        target, manifest, origin, lean, companion, print_source, start, end = inputs(date, bindings)
        report.update(status="source_projection_unknown", start_utc_inclusive=start.isoformat(),
                      end_utc_exclusive=end.isoformat(), exact_fee_print=target, lean_file=lean["file"],
                      companion_file=companion["file"], manifest_sha256=manifest["manifest_sha256"],
                      manifest_generation=manifest["manifest_generation"])
        lean_scan(budget, target, origin, lean, print_source["object_identity"], start, end, diagnostics, books)
        report["lean_projection_complete"] = True
        report["provenance_groups"] = BASE["provenance_scan"](
            budget, books, target, origin, companion, manifest["capture_metadata"]["primary_witness"])
        report["status"] = "completed"
        report["finding"] = ("unknown_target_clocks" if any(row["exact_token_clock_nulls"] for row in diagnostics)
                             else "observed_native_books" if books else "no_earlier_direct_native_row_in_scope")
    except CalledProcessError as exc:
        error = exc.stderr.decode("utf-8", errors="replace").strip()
        report.update(status="source_forbidden" if "403" in error else "source_request_failed", failure=error)
    except (ValueError, OSError, KeyError) as exc:
        error = str(exc)
        if "budget" in error:
            report["status"] = "budget_exceeded"
        elif any(word in error for word in ("pinned", "did not match", "object differs")):
            report["status"] = "source_identity_unverified"
        report["failure"] = f"{type(exc).__name__}: {error}"
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), head_attempts=budget.headers,
                  bytes_requested=budget.bytes_requested, range_reads=[
                      row for reader in budget.parts.values() for row in reader.reads],
                  exact_native_books=len(books), valid_native_books=sum(
                      row["depth_status"] == "valid_uncrossed_two_sided" for row in books),
                  strictly_earlier_same_retained_witness_books=sum(bool(
                      row.get("same_retained_witness") and row.get("earlier_on_both_clocks")) for row in books),
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()))
    name = "exact_prior_native_books.json"
    SOURCE["write_json"](output / name, books)
    report["files_sha256"] = {name: SOURCE["digest"]((output / name).read_bytes())}
    SOURCE["write_json"](output / "completion.json", report)
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("date", choices=WINDOW_MS)
    raise SystemExit(run(parser.parse_args().date))
