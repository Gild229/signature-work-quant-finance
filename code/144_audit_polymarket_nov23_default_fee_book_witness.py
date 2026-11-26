from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError


HERE = Path(__file__).resolve().parent
PRIOR = HERE / "141_audit_polymarket_nov22_23_fee_book_witness.py"
CHECK = runpy.run_path(str(PRIOR))
BASE = CHECK["BASE"]
SOURCE = CHECK["SOURCE"]
ROOT = CHECK["ROOT"]
DATE = "2026-11-23"
HOUR = f"{DATE}T05"
OUTPUT = ROOT / "polymarket_nov23_t05_default_fee_book_witness_20261126"


def inputs(bindings):
    previous = "polymarket_nov23_fee_book_witness_20261126"
    filename = "exact_prior_native_books.json"
    payload = BASE["bound"](previous, filename, "completed", bindings)
    receipt = json.loads((ROOT / previous / "completion.json").read_bytes())
    target, manifest, origin, bitcoin, bitcoin_provenance, _, start, end = CHECK["inputs"](DATE, bindings)
    shard, provenance = sorted((item for item in manifest["crypto_files"] if item["sub_tag"] is None),
                               key=lambda item: item["role"])
    earlier = BASE["bound"]("polymarket_nov21_23_precutoff_trade_inputs_20261126", "part_receipts.json",
                            "completed", bindings)
    pin, = (row for row in json.loads(earlier) if row["file"] == shard["file"])
    sha = SOURCE["digest"](PRIOR.read_bytes())
    if not (receipt["runner_sha256"] == sha and receipt["exact_fee_print"] == target
            and receipt["end_utc_exclusive"] == end.isoformat() and receipt["start_utc_inclusive"] == start.isoformat()
            and receipt["lean_file"] == bitcoin["file"] and receipt["lean_projection_complete"]
            and receipt["finding"] == "no_earlier_direct_native_row_in_scope" and json.loads(payload) == []
            and receipt["manifest_generation"] == manifest["manifest_generation"] == pin["manifest_generation"]
            and receipt["manifest_sha256"] == manifest["manifest_sha256"] == pin["manifest_sha256"]
            and [row["file"] for row in receipt["head_attempts"]] == [bitcoin["file"]]
            and shard["role"] == "lean" and shard["file"] == f"{HOUR}.crypto.parquet" != bitcoin["file"]
            and shard["sha256"] != bitcoin["sha256"]
            and provenance["role"] == "provenance" and provenance["file"] == f"{HOUR}.crypto.provenance.parquet"
            and shard["sha256"] == pin["object_identity"]["x-bz-info-sha256"]
            and pin["state"] == "verified_projection" and pin["archive_url"] == f"{origin}/{shard['file']}"
            and all("book" not in read["purpose"] for read in pin["range_reads"])):
        raise ValueError("The pinned default shard is not demonstrably distinct and unexamined for book records")
    bindings[str(PRIOR)] = sha
    return target, manifest, origin, shard, provenance, bitcoin_provenance, pin["object_identity"], start, end


def project_provenance(budget, origin, entry, ordinals):
    url = f"{origin}/{entry['file']}"
    identity = budget.open(entry["file"], url, entry)
    return BASE["WITNESS"]["provenance_by_ordinal"](budget, url, identity, ordinals)


def compare_cross_part(budget, target, origin, default, bitcoin, books):
    valid = [row for row in books if row["depth_status"] == "valid_uncrossed_two_sided"]
    if not valid:
        return {}
    ordinals = {row["book_row_ordinal"] for row in valid}
    if None in ordinals or len(ordinals) != len(valid):
        raise ValueError("Direct default-shard snapshots have unusable ordinals")
    print_ordinal = target["archive_row_ordinal"]
    book_rows, book_groups = project_provenance(budget, origin, default, ordinals)
    trade_rows, trade_groups = project_provenance(budget, origin, bitcoin, {print_ordinal})
    trade = trade_rows[print_ordinal]
    millis = timedelta(milliseconds=1)
    for book in valid:
        native = book_rows[book["book_row_ordinal"]]
        received = datetime.fromisoformat(target["archive_received_at_utc"]) - datetime.fromisoformat(
            book["received_at_utc"])
        venue = datetime.fromisoformat(target["archive_venue_at_utc"]) - datetime.fromisoformat(book["venue_at_utc"])
        book.update(book_provenance=native, trade_provenance=trade,
                    equal_archive_witness_label=bool(
                        native["source_witness"] and native["source_witness"] == trade["source_witness"]),
                    same_recorder_session_established=False, earlier_on_both_archive_clocks=(
                        received > timedelta() and venue > timedelta() and book["recv_lag_ms"] >= 0),
                    collector_lead_ms=received // millis, venue_lead_ms=venue // millis)
    return {"default_book": book_groups, "tagged_bitcoin_trade": trade_groups}


def main():
    OUTPUT.mkdir(parents=True, exist_ok=False)
    budget = BASE["ScanBudget"]()
    bindings, diagnostics, books = {}, [], []
    report = {"status": "local_source_binding_failed", "scope_et": DATE, "development_only": True,
              "input_files_sha256": bindings, "projected_book_groups": diagnostics, "retries": 0,
              "combined_parquet_byte_cap": BASE["CAP"], "bitcoin_tagged_lean_rescanned": False,
              "previous_hour_read": False, "orders_placed_or_simulated": 0, "models_run": 0,
              "settlement_outcomes_read": False,
              "limits": ["Exact native book identity and recorder time in the published default shard only.",
                         "No direct snapshots do not imply no earlier book state, quote updates or capture gaps.",
                         "Matching labels across files do not establish a shared recorder session or continuity."]}
    try:
        target, manifest, origin, lean, default, bitcoin, pin, start, end = inputs(bindings)
        report.update(status="source_projection_unknown", manifest_generation=manifest["manifest_generation"],
                      manifest_sha256=manifest["manifest_sha256"], exact_fee_print=target, lean_file=lean["file"],
                      start_utc_inclusive=start.isoformat(), end_utc_exclusive=end.isoformat())
        CHECK["lean_scan"](budget, target, origin, lean, pin, start, end, diagnostics, books)
        report["lean_projection_complete"] = True
        report["provenance_groups"] = compare_cross_part(budget, target, origin, default, bitcoin, books)
        report["status"] = "completed"
        report["finding"] = ("unknown_target_clocks" if any(row["exact_token_clock_nulls"] for row in diagnostics)
                             else "observed_native_books" if books else "no_earlier_direct_native_row_in_scope")
    except CalledProcessError as exc:
        message = exc.stderr.decode("utf-8", errors="replace").strip()
        report.update(status="source_forbidden" if "403" in message else "source_request_failed", failure=message)
    except (ValueError, OSError, KeyError) as exc:
        report["failure"] = f"{type(exc).__name__}: {exc}"
        if "budget" in str(exc):
            report["status"] = "budget_exceeded"
    name = "exact_prior_native_books.json"
    SOURCE["write_json"](OUTPUT / name, books)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), exact_native_books=len(books),
                  verified_native_ladders=sum(row["depth_status"] == "valid_uncrossed_two_sided" for row in books),
                  head_attempts=budget.headers, bytes_requested=budget.bytes_requested, range_reads=[
                      item for reader in budget.parts.values() for item in reader.reads],
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()),
                  files_sha256={name: SOURCE["digest"]((OUTPUT / name).read_bytes())})
    SOURCE["write_json"](OUTPUT / "completion.json", report)
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
