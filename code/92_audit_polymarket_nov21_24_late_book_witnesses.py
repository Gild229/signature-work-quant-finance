import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
from subprocess import CalledProcessError
from time import sleep

import pyarrow as pa


BASE_PATH = Path(__file__).resolve().with_name("63_audit_polymarket_nov20_book_witnesses.py")
BASE = runpy.run_path(str(BASE_PATH))
SOURCE, ROOT = BASE["SOURCE"], BASE["ROOT"]
CATALOG = ROOT / "polymarket_nov21_25_v31_manifest_20261126"
LADDERS = ROOT / "polymarket_nov21_24_later_direct_ladders_20261126"
INTAKE = ROOT / "polymarket_nov21_24_direct_ladder_intake_20261126"
PREVIOUS = ROOT / "polymarket_nov21_24_v31_continuity_20261126"
OUTPUT = ROOT / "polymarket_nov21_24_late_book_witnesses_20261126"
DAYS = tuple(f"2026-11-{day}" for day in range(21, 25))
DAY_BYTE_CAP = 12 * 1024 * 1024
VALID = "valid_uncrossed_two_sided_depth"
INDEX_FIELDS = ("event_date_et", "condition_id", "asset_id", "outcome_token_side", "state", "venue_at_utc", "received_at_utc",
                "recv_lag_ms", "manifest_generation", "row_ordinal", "source_archive_sha256", "source_file", "source_record_sha256",
                "source_ledger_line_number", "source_ledger_byte_offset", "source_ledger_line_bytes")
PAIR_CATEGORIES = ("same_primary_p", "same_retained_witness_other", "different_retained_witnesses",
                   "unresolved_witness_provenance", "ambiguous_same_millisecond_snapshots")


class DayRanges(BASE["BoundedRanges"]):
    def __init__(self, budget):
        super().__init__()
        self.budget = budget

    def read(self, part, url, identity, offset, length, purpose):
        if self.budget["requested"] + length > DAY_BYTE_CAP:
            raise ValueError("Next provenance range would exceed the shared date budget")
        previous = self.bytes_requested
        try:
            return super().read(part, url, identity, offset, length, purpose)
        finally:
            self.budget["requested"] += self.bytes_requested - previous


def digest(body):
    return sha256(body).hexdigest()


def bound(folder, name, hashes):
    receipt, artefact = folder / "completion.json", folder / name
    claim, data = receipt.read_bytes(), artefact.read_bytes()
    info = json.loads(claim)
    if digest(data) != info["files_sha256"][name]:
        raise ValueError(f"Hash mismatch in the retained {name}")
    hashes.update({str(receipt): digest(claim), str(artefact): digest(data)})
    return data, info


def unique(rows, key):
    out = {key(row): row for row in rows}
    if len(out) != len(rows):
        raise ValueError("An exact source key repeats in a bound input")
    return out


def projection_only(record):
    return {key: value for key, value in record.items() if key in INDEX_FIELDS}


def inputs():
    hashes = {}
    index_raw, intake = bound(INTAKE, "source_key_index.jsonl", hashes)
    ladder_raw, ladder = bound(LADDERS, "direct_ladders.jsonl", hashes)
    coverage, _ = bound(LADDERS, "coverage_by_event.json", hashes)
    dates, _ = bound(CATALOG, "date_coverage.jsonl", hashes)
    witness_rows, _ = bound(PREVIOUS, "hour_continuity.json", hashes)
    if (ladder["code_dependencies_sha256"][str(BASE_PATH)] != digest(BASE_PATH.read_bytes())
            or ladder["code_dependencies_sha256"][str(BASE["SOURCE_PATH"])] != digest(BASE["SOURCE_PATH"].read_bytes())
            or not intake["raw_ledger_sha256"] == digest(ladder_raw) or intake["archive_arrival_book_verified"]
            or ladder["arrival_state_verified"] or not intake["source_records_indexed"] == ladder["total_records"] == 916):
        raise ValueError("The existing direct ladder intake or projection dependencies changed")
    for path, expected in ladder["input_files_sha256"].items():
        if path in hashes and expected != hashes[path]:
            raise ValueError("The retained ladder capture and manifest catalog are not the same sources")
    for path, expected in hashes.items():
        if path in intake["input_files_sha256"] and intake["input_files_sha256"][path] != expected:
            raise ValueError("The intake and source receipt disagree on source identity")
    indexed = [json.loads(raw, object_hook=projection_only) for raw in index_raw.splitlines()]
    unique(indexed, lambda row: (row["manifest_generation"], row["row_ordinal"]))
    raw_lines = ladder_raw.splitlines(keepends=True)
    cursor = 0
    for line_number, (record, line) in enumerate(zip(indexed, raw_lines, strict=True), start=1):
        key = (record["source_ledger_line_number"], record["source_ledger_byte_offset"],
               record["source_ledger_line_bytes"], record["source_record_sha256"])
        if key != (line_number, cursor, len(line), digest(line)):
            raise ValueError("An archive ordinal does not bind to its exact original ledger line bytes")
        cursor += len(line)
    if cursor != len(ladder_raw) or len(indexed) != ladder["total_records"]:
        raise ValueError("The witness input does not cover the sealed ladder ledger")
    manifests = unique([json.loads(line) for line in dates.splitlines()], lambda row: row["event_date_et"])
    windows = unique(json.loads(coverage), lambda row: row["event_date_et"])
    witnesses = unique(json.loads(witness_rows), lambda row: row["event_date_et"])
    contexts = {}
    for day in DAYS:
        manifest, cov, witness = manifests[day], windows[day], witnesses[day]
        if (manifest["manifest_state"] != "published_crypto_pair" or not cov["projection_complete"]
                or witness["manifest_status"] != "exact_manifest_hash_and_generation_matched"
                or any(manifest[key] != witness[key] for key in ("manifest_url", "manifest_generation", "manifest_sha256"))
                or manifest["manifest_url"] != f"https://dl.pendulumflow.com/v3.1/{day}/11/{day}T11.manifest.json"):
            raise ValueError(f"The pinned ladder and recorder evidence do not cover the exact archive hour on {day}")
        contexts[day] = {"manifest": manifest, "coverage": cov, "primary": witness["recorder_metadata"]["primary_witness"]}
    return indexed, contexts, hashes


def bind_part(day, context, filename, records):
    manifest, coverage = context["manifest"], context["coverage"]
    catalogue = unique(manifest["crypto_files"], lambda row: row["file"])
    lean = catalogue[filename]
    provenance = catalogue[filename.removesuffix(".parquet") + ".provenance.parquet"]
    known, = (row for row in coverage["parts"] if row["file"] == filename)
    start, end = (datetime.fromisoformat(coverage[key]) for key in ("window_start_inclusive_utc", "window_end_exclusive_utc"))
    if (known["state"] != "projected" or lean["role"] != "lean" or provenance["role"] != "provenance"
            or any(lean[key] != provenance[key] for key in ("category", "sub_tag", "part"))
            or lean["category"] != "crypto" or lean["sub_tag"] not in (None, "bitcoin")
            or not all(re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) and type(row["bytes"]) is int and row["bytes"] > 0
                       for row in (lean, provenance))
            or known["identity"]["x-bz-info-sha256"] != lean["sha256"] or int(known["identity"]["content-length"]) != lean["bytes"]):
        raise ValueError("The proven lean object and the prelisted companion do not bind")
    for record in records:
        receive = datetime.fromisoformat(record["received_at_utc"])
        if (record["event_date_et"] != day or record["manifest_generation"] != manifest["manifest_generation"]
                or record["source_archive_sha256"] != lean["sha256"] or type(record["row_ordinal"]) is not int
                or record["row_ordinal"] < 0 or not start <= receive < end or receive.microsecond % 1000):
            raise ValueError("A requested ordinal differs from its manifest origin or observed archive interval")
    return lean, provenance, known["identity"]


def observe(day, context, filename, records, reader, part):
    lean, provenance, previously_known = bind_part(day, context, filename, records)
    origin = context["manifest"]["manifest_url"].rsplit("/", 1)[0]
    lean_url, proof_url = (f"{origin}/{entry['file']}" for entry in (lean, provenance))
    lean_head = SOURCE["archive_head"](lean_url, {"size": lean["bytes"], "sha256": lean["sha256"]})
    if lean_head != previously_known:
        raise ValueError("The lean object no longer matches the original ordinal projection")
    proof_entry = {"size": provenance["bytes"], "sha256": provenance["sha256"]}
    witness_head = SOURCE["archive_head"](proof_url, proof_entry)
    part.update(lean_url=lean_url, lean_object_identity=lean_head, provenance_url=proof_url,
                provenance_object_identity=witness_head)
    ordinals = {record["row_ordinal"] for record in records}
    lookup, groups = BASE["provenance_by_ordinal"](reader, proof_url, witness_head, ordinals)
    if SOURCE["archive_head"](proof_url, proof_entry) != witness_head:
        raise ValueError("Witness companion changed during the projected read")
    part["provenance_groups_read"] = groups
    return lookup


def classify_row(record, provenance, primary):
    if provenance is None:
        return {**record, "witness_status": "unresolved_source_part", "recorded_primary_witness": primary}
    witness = provenance["source_witness"]
    members = (provenance["witness_set"] or "").strip("|").split("|")
    valid = (isinstance(witness, str) and bool(witness) and witness in members and type(provenance["is_primary_copy"]) is bool
             and provenance["is_primary_copy"] == (witness == primary) and type(provenance["sequence"]) is int
             and provenance["sequence"] >= 0)
    return {**record, **provenance, "recorded_primary_witness": primary,
            "witness_status": "exact_provenance_join" if valid else "unresolved_inconsistent_provenance"}


def simultaneous(records):
    groups = defaultdict(lambda: defaultdict(list))
    for record in records:
        if record["state"] == VALID:
            time = datetime.fromisoformat(record["received_at_utc"]).isoformat(timespec="milliseconds")
            groups[record["event_date_et"], record["condition_id"], time][record["outcome_token_side"]].append(record)
    output = []
    for (day, condition, time), sides in sorted(groups.items()):
        if set(sides) != {"yes", "no"}:
            continue
        if any(len(rows) != 1 for rows in sides.values()):
            status = "ambiguous_same_millisecond_snapshots"
        else:
            yes, no = (sides[side][0] for side in ("yes", "no"))
            if any(row["witness_status"] != "exact_provenance_join" for row in (yes, no)):
                status = "unresolved_witness_provenance"
            elif yes["source_witness"] != no["source_witness"]:
                status = "different_retained_witnesses"
            elif yes["source_witness"] == "p" and yes["is_primary_copy"] and no["is_primary_copy"]:
                status = "same_primary_p"
            else:
                status = "same_retained_witness_other"
        keys = ("asset_id", "manifest_generation", "row_ordinal", "source_file", "source_record_sha256",
                "venue_at_utc", "received_at_utc", "source_witness", "is_primary_copy", "sequence", "witness_status")
        output.append({"event_date_et": day, "condition_id": condition, "archive_millisecond_utc": time,
                       "witness_pair_status": status, "snapshots": {side: [{key: row.get(key) for key in keys}
                                                                            for row in items] for side, items in sides.items()}})
    return output


def witness_day_summary(day, rows, pairs, context):
    category_times = {}
    for category in PAIR_CATEGORIES:
        subset = sorted((row for row in pairs if row["witness_pair_status"] == category),
                        key=lambda row: (row["archive_millisecond_utc"], row["condition_id"]))
        coordinates = ("archive_millisecond_utc", "condition_id", "snapshots")
        category_times[category] = {"pairs": len(subset), "conditions": len({row["condition_id"] for row in subset}),
                                    "first": {key: subset[0][key] for key in coordinates} if subset else None,
                                    "last": {key: subset[-1][key] for key in coordinates} if subset else None}
    valid = [row for row in rows if row["state"] == VALID]
    exact = [row for row in rows if row["witness_status"] == "exact_provenance_join"]
    return {"event_date_et": day, "primary_witness": context["primary"], "records": len(rows), "valid_records": len(valid),
            "witness_rows_joined": len(exact), "witness_rows_unresolved": len(rows) - len(exact),
            "valid_witness_rows_joined": sum(row["state"] == VALID for row in exact),
            "retained_rows_by_witness": dict(Counter(row["source_witness"] for row in exact)),
            "total_same_archive_ms_valid_yes_no_pair_coordinates": len(pairs),
            "same_archive_ms_valid_yes_no_conditions": len({row["condition_id"] for row in pairs}),
            "witness_pair_categories": category_times}


def run(output):
    records, contexts, hashes = inputs()
    output.mkdir(parents=True, exist_ok=False)
    part_rows = defaultdict(list)
    for row in records:
        part_rows[row["event_date_et"], row["source_file"]].append(row)
    projected, parts = [], []
    stopped = False
    for day in DAYS:
        budget = {"requested": 0}
        context = contexts[day]
        for (event_date, filename), target in sorted(part_rows.items()):
            if event_date != day:
                continue
            reader = DayRanges(budget)
            part = {"event_date_et": day, "source_file": filename, "target_ordinals": len(target),
                    "manifest_generation": context["manifest"]["manifest_generation"],
                    "manifest_sha256": context["manifest"]["manifest_sha256"]}
            joined = {}
            if stopped:
                part.update(status="unvisited_after_access_limit", error="Earlier archive request was access-limited.")
            else:
                if parts:
                    sleep(0.5)
                try:
                    joined = observe(day, context, filename, target, reader, part)
                    part["status"] = "exact_provenance_join"
                except (ValueError, KeyError, TypeError, OSError, CalledProcessError, pa.ArrowException) as error:
                    stderr = getattr(error, "stderr", None)
                    detail = stderr.decode(errors="replace").strip() if isinstance(stderr, bytes) else str(error)
                    stopped = bool(re.search(r"\b(?:HTTP|error)\D{0,16}(?:401|403|429)\b", detail, re.I))
                    part.update(status="part_provenance_unverified", error=f"{type(error).__name__}: {detail[:500]}")
            projected.extend(classify_row(row, joined.get(row["row_ordinal"]), context["primary"]) for row in target)
            part.update(range_reads=reader.reads, range_bytes_requested=reader.bytes_requested,
                        range_bytes_received=sum(row.get("bytes_received", 0) for row in reader.reads))
            parts.append(part)
    if len(projected) != len(records):
        raise ValueError("One or more existing direct ladder records did not receive a witness status")
    projected.sort(key=lambda row: (row["event_date_et"], row["received_at_utc"], row["row_ordinal"]))
    pairs = simultaneous(projected)
    days = [witness_day_summary(day, [row for row in projected if row["event_date_et"] == day],
                                [row for row in pairs if row["event_date_et"] == day], contexts[day]) for day in DAYS]
    files = {"witness_index.jsonl": projected, "same_archive_ms_pairs.jsonl": pairs,
             "witness_by_date.json": days, "part_receipts.json": parts}
    for name, content in files.items():
        path = output / name
        if name.endswith(".jsonl"):
            path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in content))
        else:
            SOURCE["write_json"](path, content)
    unresolved = sum(row["witness_status"] != "exact_provenance_join" for row in projected)
    report = {"status": "complete_provenance_projection" if not unresolved else "partial_provenance_projection",
              "recorded_at_utc": datetime.now(UTC).isoformat(), "fixed_development_dates_et": DAYS,
              "target_ordinals": len(records), "unresolved_witnesses": unresolved,
              "part_statuses": dict(Counter(row["status"] for row in parts)),
              "same_archive_millisecond_pair_categories": dict(Counter(row["witness_pair_status"] for row in pairs)),
              "range_bytes_requested": sum(row["range_bytes_requested"] for row in parts),
              "range_bytes_received": sum(row["range_bytes_received"] for row in parts),
              "source_columns": BASE["PROVENANCE"], "per_part_byte_cap": BASE["BYTE_CAP"],
              "per_part_range_cap": BASE["RANGE_CAP"], "per_date_byte_cap": DAY_BYTE_CAP,
              "input_files_sha256": hashes, "runner_sha256": digest(Path(__file__).read_bytes()),
              "projection_runner_sha256": digest(BASE_PATH.read_bytes()),
              "files_sha256": {name: digest((output / name).read_bytes()) for name in files},
              "new_lean_data_bytes": 0, "prices_or_sizes_projected": False, "settlement_outcomes_read": False,
              "models_run": 0, "orders_simulated": 0, "capture_continuity_verified": False, "arrival_state_verified": False,
              "limits": ["The archive generation and companion were bound to the original lean ordinals. No raw lean data or unavailable witness-status sidecars were re-requested.",
                         "Same retained source and archive millisecond indicate a preserved recorder and its nominal clock, without resolving sub-millisecond arrival, historical execution or complete book continuity.",
                         "The archive sequence field is retained exactly. It is not a contiguous counter for a selected token or proof of coverage.",
                         "Duplicate snapshots at a common recorded millisecond are flagged rather than selecting a favorable witness pair."]}
    SOURCE["write_json"](output / "completion.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    run(parser.parse_args().output)
