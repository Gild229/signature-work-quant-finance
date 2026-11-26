import argparse
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError

import pyarrow as pa


HERE = Path(__file__).resolve().parent
PROJECTION_PATH = HERE / "63_audit_polymarket_nov20_book_witnesses.py"
PROJECT = runpy.run_path(str(PROJECTION_PATH))
SOURCE, ROOT = PROJECT["SOURCE"], PROJECT["ROOT"]
TICKS = ROOT / "polymarket_nov21_24_archived_tick_grid_20261126"
WITNESSES = ROOT / "polymarket_nov21_24_late_book_witnesses_20261126"
CATALOG = ROOT / "polymarket_nov21_25_v31_manifest_20261126"
IDENTITIES = ROOT / "polymarket_post_fee_threshold_identity_20261126"
OUTPUT = ROOT / "polymarket_nov24_tick_change_witnesses_20261126"
DAY = "2026-11-24"
LEAN = f"{DAY}T11.crypto.bitcoin.parquet"
PROVENANCE = f"{DAY}T11.crypto.bitcoin.provenance.parquet"
KNOWN_ORDINALS = {117483246, 117483247, 117483248, 117483249}
STRIKE = "62000"


def digest(data):
    return sha256(data).hexdigest()


def bound(folder, filename, hashes):
    completion, file = folder / "completion.json", folder / filename
    binding, raw = completion.read_bytes(), file.read_bytes()
    claim = json.loads(binding)
    if digest(raw) != claim["files_sha256"][filename]:
        raise ValueError(f"Retained evidence changed: {filename}")
    hashes.update({str(completion): digest(binding), str(file): digest(raw)})
    return raw, claim


def stamp(value):
    time = datetime.fromisoformat(value)
    if time.utcoffset() != timedelta(0):
        raise ValueError("Expected explicit UTC archive time")
    return time


def inputs(hashes):
    raw, ticks = bound(TICKS, "observed_tick_change_events.jsonl", hashes)
    neighbor_raw, _ = bound(TICKS, "tick_book_clock_neighbors.json", hashes)
    scanned_raw, _ = bound(TICKS, "part_projection_by_date.json", hashes)
    book_raw, witnesses = bound(WITNESSES, "witness_index.jsonl", hashes)
    part_raw, _ = bound(WITNESSES, "part_receipts.json", hashes)
    catalog_raw, _ = bound(CATALOG, "date_coverage.jsonl", hashes)
    roster_raw, _ = bound(IDENTITIES, "event_rosters.json", hashes)
    if (ticks["runner_sha256"] != digest((HERE / "95_audit_polymarket_nov21_24_tick_grid.py").read_bytes())
            or witnesses["runner_sha256"] != digest((HERE / "92_audit_polymarket_nov21_24_late_book_witnesses.py").read_bytes())
            or witnesses["projection_runner_sha256"] != digest(PROJECTION_PATH.read_bytes())
            or witnesses["status"] != "complete_provenance_projection"):
        raise ValueError("Previous source scan or provenance code changed")
    for path, expected in ticks["source_files_sha256"].items():
        if path in hashes and hashes[path] != expected:
            raise ValueError("The 95 transition evidence does not bind to the same static manifest/roster")
    for path, expected in witnesses["input_files_sha256"].items():
        if path in hashes and hashes[path] != expected:
            raise ValueError("The 92 provenance evidence does not bind to the same manifest")
    manifest, = [row for line in catalog_raw.splitlines() if (row := json.loads(line))["event_date_et"] == DAY]
    scan, = (row for row in json.loads(scanned_raw) if row["event_date_et"] == DAY)
    tick_part, = (row for row in scan["parts"] if row["file"] == LEAN)
    part, = (row for row in json.loads(part_raw) if row["event_date_et"] == DAY and row["source_file"] == LEAN)
    event, = (row for row in json.loads(roster_raw) if row["event_date_et"] == DAY)
    contract, = (row for row in event["contracts"] if row["strike_usdt"] == STRIKE)
    key = {row["file"]: row for row in manifest["crypto_files"]}
    if (manifest["manifest_state"] != "published_crypto_pair" or part["status"] != "exact_provenance_join"
            or any(scan[field] != manifest[field] or part[field] != manifest[field] for field in ("manifest_generation", "manifest_sha256"))
            or (key[LEAN]["role"], key[PROVENANCE]["role"]) != ("lean", "provenance")
            or any(key[LEAN][field] != key[PROVENANCE][field] for field in ("category", "sub_tag", "part"))
            or key[LEAN]["sub_tag"] != "bitcoin" or tick_part["pinned_object"] != part["lean_object_identity"]
            or event["rule_status"] != "exact_later_rule"):
        raise ValueError("The transition and ladder provenance are from different market, rule or archive generations")
    for name, identity in ((LEAN, part["lean_object_identity"]), (PROVENANCE, part["provenance_object_identity"])):
        if (key[name]["sha256"], key[name]["bytes"]) != (
                identity["x-bz-info-sha256"], int(identity["content-length"])):
            raise ValueError("Provider object hash or byte length does not match the pinned manifest")
    exact_url = f"https://dl.pendulumflow.com/v3.1/{DAY}/11/{PROVENANCE}"
    if part["provenance_url"] != exact_url:
        raise ValueError("Unexpected official provenance path")
    records = [{**json.loads(line), "tick_ledger_line_sha256": digest(line)} for line in raw.splitlines(keepends=True)]
    if len(records) != 4 or {row["row_ordinal"] for row in records} != KNOWN_ORDINALS:
        raise ValueError("The retained tick change ordinal set differs from the four authorized records")
    for row in records:
        side = row["outcome_token_side"]
        if (side not in ("yes", "no") or row["asset_id"] != contract[f"{side}_asset_id"]
                or row["condition_id"] != contract["condition_id"] or row["event_date_et"] != DAY
                or row["manifest_generation"] != manifest["manifest_generation"] or row["source_file"] != LEAN
                or row["source_archive_sha256"] != key[LEAN]["sha256"] or row["state"] != "tick_change_clocks_bound"
                or stamp(row["received_at_utc"]) - stamp(row["venue_at_utc"]) != timedelta(milliseconds=row["recv_lag_ms"])):
            raise ValueError("A 95 record does not match the exact transition identity or nominal clock")
    neighbors = json.loads(neighbor_raw)
    if len(neighbors) != 4 or {row["tick_source_row_ordinal"] for row in neighbors} != KNOWN_ORDINALS:
        raise ValueError("The neighbor projection does not bind to each of the four tick events")
    wanted = {row["later_book"]["book_row_ordinal"] for row in neighbors}
    if len(wanted) != 2:
        raise ValueError("The retained neighbors should identify two exact later snapshots")
    books = [row for line in book_raw.splitlines() if (row := json.loads(line))["event_date_et"] == DAY
             and row["manifest_generation"] == manifest["manifest_generation"] and row["row_ordinal"] in wanted]
    if len(books) != 2 or {row["row_ordinal"] for row in books} != wanted or any(
        row["witness_status"] != "exact_provenance_join" or row["source_file"] != LEAN
        or row["state"] != "valid_uncrossed_two_sided_depth" or row["recorded_primary_witness"] != "p"
        for row in books):
        raise ValueError("A previously bound later book has no exact witness record in 92")
    return records, neighbors, {row["row_ordinal"]: row for row in books}, part


def authenticate(raw, witness):
    source = witness["source_witness"]
    members = (witness["witness_set"] or "").strip("|").split("|")
    if (not source or source not in members or type(witness["is_primary_copy"]) is not bool
            or witness["is_primary_copy"] != (source == "p") or type(witness["sequence"]) is not int
            or witness["sequence"] < 0 or witness["row_ordinal"] != raw["row_ordinal"]):
        raise ValueError("The exact tick row has inconsistent recorder provenance")
    return {**raw, **witness, "recorded_primary_witness": "p"}


def match_neighbors(records, neighbors, books):
    recorded = {row["row_ordinal"]: row for row in records}
    output = {}
    for link in neighbors:
        tick = recorded[link["tick_source_row_ordinal"]]
        known = link["later_book"]
        book = books[known["book_row_ordinal"]]
        if any(book[field] != link[field] or book[field] != tick[field] for field in
               ("event_date_et", "condition_id", "asset_id", "manifest_generation")):
            raise ValueError("The 95 later-book neighbor does not match the tick token and 92 witness row")
        if (book["source_record_sha256"] != known["source_record_sha256"]
                or stamp(book["received_at_utc"]) != stamp(known["received_at_utc"])
                or stamp(book["venue_at_utc"]) != stamp(known["venue_at_utc"])):
            raise ValueError("The 95 later-book neighbor disagrees on exact stored clock or source digest")
        receipt_ms = (stamp(book["received_at_utc"]) - stamp(tick["received_at_utc"])) // timedelta(milliseconds=1)
        venue_ms = (stamp(book["venue_at_utc"]) - stamp(tick["venue_at_utc"])) // timedelta(milliseconds=1)
        if receipt_ms != known["archive_clock_offset_ms"] or receipt_ms <= 0 or venue_ms <= 0:
            raise ValueError("The prior neighboring book clock order is no longer exactly reproduced")
        same = tick["source_witness"] == book["source_witness"]
        compare = None
        if same:
            compare = "tick_sequence_before_book" if tick["sequence"] < book["sequence"] else (
                "equal_recorded_sequence" if tick["sequence"] == book["sequence"] else "tick_sequence_after_book")
        output[tick["row_ordinal"]] = {"tick_row_ordinal": tick["row_ordinal"], "later_book_row_ordinal": book["row_ordinal"],
                                       "later_book_source_record_sha256": book["source_record_sha256"],
                                       "later_book_source_witness": book["source_witness"], "later_book_sequence": book["sequence"],
                                       "later_book_received_at_utc": book["received_at_utc"], "later_book_venue_at_utc": book["venue_at_utc"],
                                       "same_retained_witness": same, "both_primary_copies": tick["is_primary_copy"] and book["is_primary_copy"],
                                       "same_witness_recorded_sequence_relation": compare, "archive_receive_offset_ms": receipt_ms,
                                       "venue_clock_offset_ms": venue_ms, "later_book_tick_compatibility_from_95": known["compatible_with_transition_tick"]}
    return output


def by_token(records, links):
    output = []
    for side in ("yes", "no"):
        rows = sorted((row for row in records if row["outcome_token_side"] == side), key=lambda row: row["row_ordinal"])
        if len(rows) != 2 or len({(row["old_tick_size"], row["new_tick_size"], row["received_at_utc"], row["venue_at_utc"]) for row in rows}) != 1:
            raise ValueError("Expected a same-field pair of retained raw transition records for each token")
        first, second = rows
        same = first["source_witness"] == second["source_witness"]
        same_sequence = first["sequence"] == second["sequence"] if same else None
        status = ("different_retained_witnesses" if not same else
                  "same_retained_witness_same_sequence" if same_sequence else "same_retained_witness_distinct_sequences")
        output.append({"outcome_token_side": side, "asset_id": first["asset_id"], "duplicate_field_observation_class": status,
                       "tick_row_ordinals_preserved": [row["row_ordinal"] for row in rows],
                       "retained_witnesses": [row["source_witness"] for row in rows],
                       "retained_sequences": [row["sequence"] for row in rows],
                       "archive_clock_tie": True, "venue_clock_tie": True, "later_book_checks": [links[row["row_ordinal"]] for row in rows]})
    return output


def run(output):
    output.mkdir(parents=True, exist_ok=False)
    reader = PROJECT["BoundedRanges"]()
    hashes, rows, comparisons = {}, [], []
    report = {"status": "unverified_provenance", "development_only": True, "event_date_et": DAY, "strike_usdt": STRIKE,
              "continuous_tick_state_verified": False, "active_grid_verified": False, "archive_rows_deduplicated": 0,
              "new_book_or_price_fields_read": False, "settlement_fields_read": False, "orders_simulated": 0,
              "source_columns": PROJECT["PROVENANCE"], "retries": 0,
              "limits": ["Matching time, tick fields, recorder or sequence do not identify a unique venue message or warrant removing a raw source record.",
                         "Archive timestamp ties and source ordinals are preserved without claiming sub-millisecond execution order.",
                         "A matching recorder and a later compatible observed book do not establish an uninterrupted active grid, accepted order size or fill eligibility."]}
    try:
        records, neighbors, books, part = inputs(hashes)
        rows = records
        url, pinned = part["provenance_url"], part["provenance_object_identity"]
        expected = {"size": int(pinned["content-length"]), "sha256": pinned["x-bz-info-sha256"]}
        report.update(provenance_url=url, provenance_object_identity=pinned, pinned_generation=part["manifest_generation"],
                      pinned_manifest_sha256=part["manifest_sha256"], target_ordinals=sorted(KNOWN_ORDINALS))
        if SOURCE["archive_head"](url, expected) != pinned:
            raise ValueError("The exact companion no longer matches the previous 92 object")
        witnesses, groups = PROJECT["provenance_by_ordinal"](reader, url, pinned, KNOWN_ORDINALS)
        if SOURCE["archive_head"](url, expected) != pinned:
            raise ValueError("The exact companion changed during the four-ordinal read")
        resolved = [authenticate(row, witnesses[row["row_ordinal"]]) for row in records]
        links = match_neighbors(resolved, neighbors, books)
        comparisons = by_token(resolved, links)
        rows = resolved
        report.update(status="exact_four_tick_witness_rows_verified", provenance_row_groups=groups,
                      exact_witness_joins=len(rows), same_retained_witness_later_book_comparisons=sum(
                          link["same_retained_witness"] for link in links.values()))
    except (ValueError, KeyError, TypeError, OSError, CalledProcessError, pa.ArrowException) as error:
        stderr = getattr(error, "stderr", None)
        detail = stderr.decode(errors="replace").strip() if isinstance(stderr, bytes) else str(error)
        report["blocker"] = f"{type(error).__name__}: {detail[:500]}"
    outputs = {"tick_witness_rows.json": rows, "token_witness_comparisons.json": comparisons}
    for filename, data in outputs.items():
        SOURCE["write_json"](output / filename, data)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), input_files_sha256=hashes,
                  runner_sha256=digest(Path(__file__).read_bytes()), projection_runner_sha256=digest(PROJECTION_PATH.read_bytes()),
                  range_bytes_requested=reader.bytes_requested, range_reads=reader.reads,
                  files_sha256={name: digest((output / name).read_bytes()) for name in outputs})
    SOURCE["write_json"](output / "completion.json", report)
    return 0 if report["status"] == "exact_four_tick_witness_rows_verified" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    raise SystemExit(run(parser.parse_args().output))
