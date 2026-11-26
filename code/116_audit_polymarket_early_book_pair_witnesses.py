import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess
from time import sleep

import pyarrow as pa


HERE = Path(__file__).resolve().parent
LATE_PATH = HERE / "92_audit_polymarket_nov21_24_late_book_witnesses.py"
EARLY_PATH = HERE / "111_capture_polymarket_early_direct_book_ladders.py"
LATE = runpy.run_path(str(LATE_PATH))
BASE, SOURCE, ROOT = (LATE[key] for key in ("BASE", "SOURCE", "ROOT"))
EARLY = ROOT / "polymarket_nov21_24_early_direct_ladders_20261126"
OUTPUT = ROOT / "polymarket_nov21_24_early_book_witnesses_20261126"
DAYS = LATE["DAYS"]
PAIR_COUNTS = (5, 2, 4, 8)
FIELDS = ("event_date_et", "condition_id", "asset_id", "outcome_token_side", "state", "venue_at_utc", "received_at_utc",
          "recv_lag_ms", "row_ordinal", "source_file", "source_archive_sha256", "manifest_generation", "manifest_sha256",
          "prior_66_zero_based_record_index")
CATEGORIES = ("same_primary_retained_witness", "same_nonprimary_retained_witness",
              "different_retained_witnesses", "unknown_retained_witness_provenance")


def digest(body):
    return sha256(body).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def clock(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() == timedelta(0) and stamp.microsecond % 1000 == 0, "Require exact UTC-millisecond clocks")
    return stamp.astimezone(UTC)


def read_inputs():
    bindings = {}
    read = LATE["bound"]
    early_raw, early = read(EARLY, "direct_ladders.jsonl", bindings)
    early_cover, _ = read(EARLY, "coverage_by_event.json", bindings)
    catalog, _ = read(LATE["CATALOG"], "date_coverage.jsonl", bindings)
    continuity, _ = read(LATE["PREVIOUS"], "hour_continuity.json", bindings)
    late_cover, late_ladder = read(LATE["LADDERS"], "coverage_by_event.json", bindings)
    previous_raw, late_witness = read(LATE["OUTPUT"], "part_receipts.json", bindings)
    roster_raw, roster = read(ROOT / "polymarket_post_fee_threshold_identity_20261126", "event_rosters.json", bindings)
    for path, expected in ((EARLY_PATH, early["runner_sha256"]), (LATE_PATH, late_witness["runner_sha256"]),
                           (LATE["BASE_PATH"], late_witness["projection_runner_sha256"])):
        bindings[str(path)] = digest(path.read_bytes())
        require(bindings[str(path)] == expected, f"Pinned runner changed: {path.name}")
    for receipt in (early, late_ladder, late_witness):
        require(all(bindings[path] == expected for path, expected in receipt["input_files_sha256"].items() if path in bindings),
                "Archive generation or previously retained evidence hashes differ")
    require(early["status"] == "early_ladders_fully_reconciled" and early["reconciled_records"] == 212
            and early["valid_full_ladders"] == 208 and not early["settlement_outcomes_read"]
            and not late_witness["settlement_outcomes_read"] and not roster["settlement_label_fields_projected"],
            "Unexpected fixed early development input scope")
    index = LATE["unique"]
    by_date = lambda entries: index(entries, lambda item: item["event_date_et"])
    manifests = by_date([json.loads(line) for line in catalog.splitlines()])
    first, last, witnesses, rosters = (by_date(json.loads(raw)) for raw in (early_cover, late_cover, continuity, roster_raw))
    proofs = index(json.loads(previous_raw), lambda row: (row["event_date_et"], row["source_file"]))
    contexts = {}
    for day in DAYS:
        manifest, window, late, witness, static = (rows[day] for rows in (manifests, first, last, witnesses, rosters))
        start, end = (clock(window[name]) for name in ("window_start_inclusive_utc", "window_end_exclusive_utc"))
        require(start == datetime.fromisoformat(f"{day}T11:00:00+00:00") and end == start + timedelta(minutes=15)
                and window["projection_complete"] and late["projection_complete"]
                and manifest["manifest_state"] == "published_crypto_pair"
                and witness["manifest_status"] == "exact_manifest_hash_and_generation_matched"
                and manifest["manifest_url"] == f"https://dl.pendulumflow.com/v3.1/{day}/11/{day}T11.manifest.json"
                and all(manifest[k] == witness[k] for k in ("manifest_url", "manifest_generation", "manifest_sha256")),
                "Source scopes disagree on an exact archive hour")
        tokens = {(row["condition_id"], row[f"{side}_asset_id"]): side for row in static["contracts"] for side in ("yes", "no")}
        require(static["rule_status"] == "exact_later_rule" and len(tokens) == 22
                and clock(static["diagnostic_cutoff_utc"]) == start, "Native roster and early window differ")
        early_parts = [{**row, "file": row["source_file"],
                        "state": "projected" if row["state"] == "fully_reconciled" else row["state"],
                        "identity": row.get("source_object_metadata")} for row in window["parts"]]
        contexts[day] = {"manifest": manifest, "coverage": {**window, "parts": early_parts},
                         "early_parts": index(early_parts, lambda row: row["file"]),
                         "late_parts": index(late["parts"], lambda row: row["file"]),
                         "primary": witness["recorder_metadata"]["primary_witness"], "tokens": tokens, "start": start, "end": end}
    identities = lambda source: {field: source[field] for field in FIELDS if field in source}
    rows = [{**json.loads(line, object_hook=identities), "source_record_sha256": digest(line)}
            for line in early_raw.splitlines(keepends=True)]
    require(len(rows) == 212 and len(index(rows, coordinate)) == 212
            and all(set(row) == set(FIELDS) | {"source_record_sha256"} for row in rows),
            "An early ladder is unbound or has a repeated archive ordinal")
    return rows, contexts, proofs, bindings


def coordinate(row):
    return row["manifest_generation"], row["row_ordinal"]


def select_pairs(rows, contexts):
    grouped = defaultdict(lambda: defaultdict(list))
    for row in rows:
        day = row["event_date_et"]
        context = contexts[day]
        venue, received = (clock(row[key]) for key in ("venue_at_utc", "received_at_utc"))
        require(context["tokens"].get((row["condition_id"], row["asset_id"])) == row["outcome_token_side"]
                and type(row["recv_lag_ms"]) is int and type(row["row_ordinal"]) is int and row["row_ordinal"] >= 0
                and venue + timedelta(milliseconds=row["recv_lag_ms"]) == received
                and context["start"] <= venue <= received < context["end"], "Invalid retained early token, ordinal, or clock")
        if row["state"] == LATE["VALID"]:
            grouped[day, row["condition_id"], received][row["outcome_token_side"]].append(row)
    pairs, parts = [], defaultdict(list)
    for key, sides in sorted(grouped.items()):
        if sides.keys() != {"yes", "no"}:
            continue
        require(all(len(v) == 1 for v in sides.values()), "Multiple retained books for one early same-time native token")
        yes, no = sides["yes"][0], sides["no"][0]
        pairs.append((key, yes, no))
        for row in (yes, no):
            parts[row["event_date_et"], row["source_file"]].append(row)
    require(Counter(pair[0][0] for pair in pairs) == dict(zip(DAYS, PAIR_COUNTS, strict=True))
            and len(pairs) == 19 and sum(map(len, parts.values())) == 38 and len(parts) == 4,
            "Project only the 19 exact input pairs across four relevant parts")
    return pairs, parts


def bind_part(day, filename, rows, context, prior):
    lean, proof, identity = LATE["bind_part"](day, context, filename, rows)
    manifest = context["manifest"]
    require(context["late_parts"][filename]["state"] == "projected"
            and prior["status"] == "exact_provenance_join"
            and all(prior[key] == manifest[key] for key in ("manifest_generation", "manifest_sha256"))
            and all(row["manifest_sha256"] == manifest["manifest_sha256"] for row in rows)
            and context["late_parts"][filename]["identity"] == identity == prior["lean_object_identity"],
            "Previously projected early and late book source objects do not agree")
    url = manifest["manifest_url"].rsplit("/", 1)[0] + "/" + proof["file"]
    expected = prior["provenance_object_identity"]
    require(url == prior["provenance_url"] and expected["x-bz-info-sha256"] == proof["sha256"]
            and int(expected["content-length"]) == proof["bytes"], "Pinned published provenance companion changed")
    return url, expected, proof


def scan_parts(parts, contexts, prior_proofs):
    joined, receipts, stopped = {}, [], False
    for (day, filename), rows in sorted(parts.items()):
        context = contexts[day]
        reader = BASE["BoundedRanges"]()
        ordinals = {row["row_ordinal"] for row in rows}
        receipt = {"event_date_et": day, "lean_source_file": filename, "target_ordinals": sorted(ordinals),
                   "manifest_generation": context["manifest"]["manifest_generation"]}
        result = {}
        if stopped:
            receipt.update(status="unvisited_after_access_limit")
        else:
            try:
                url, expected, proof = bind_part(day, filename, rows, context, prior_proofs[day, filename])
                current = SOURCE["archive_head"](url, {"size": proof["bytes"], "sha256": proof["sha256"]})
                require(current == expected, "Live companion metadata disagrees with the retained exact witness source")
                result, groups = BASE["provenance_by_ordinal"](reader, url, current, ordinals)
                require(result.keys() == ordinals, "Companion did not contain exactly the requested source ordinals")
                receipt.update(status="projected", provenance_url=url, provenance_identity=current, projected_groups=groups)
            except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, pa.ArrowException) as error:
                stderr = getattr(error, "stderr", None)
                detail = stderr.decode(errors="replace") if isinstance(stderr, bytes) else str(error)
                stopped = bool(re.search(r"\b(?:HTTP|error)\D{0,16}(?:401|403|429)\b", detail, re.I))
                receipt.update(status="unverified", reason=detail[:450])
                result = {}
            sleep(0.4)
        for row in rows:
            joined[coordinate(row)] = LATE["classify_row"](row, result.get(row["row_ordinal"]), context["primary"])
        receipts.append({**receipt, "range_reads": reader.reads, "range_bytes_requested": reader.bytes_requested})
    return joined, receipts


def classify_pair(yes, no):
    if any(row["witness_status"] != "exact_provenance_join" for row in (yes, no)):
        return CATEGORIES[3]
    if yes["source_witness"] != no["source_witness"]:
        return CATEGORIES[2]
    require(yes["is_primary_copy"] == no["is_primary_copy"], "One retained recorder has inconsistent primary flags")
    return CATEGORIES[0] if yes["is_primary_copy"] else CATEGORIES[1]


def assemble(pairs, joined):
    result = []
    for (day, condition, stamp), yes, no in pairs:
        y, n = (joined[coordinate(row)] for row in (yes, no))
        venue_diff = abs(clock(y["venue_at_utc"]) - clock(n["venue_at_utc"])) // timedelta(milliseconds=1)
        result.append({"event_date_et": day, "condition_id": condition, "archive_millisecond_utc": stamp.isoformat(timespec="milliseconds"),
                       "snapshots": {"yes": y, "no": n}, "witness_pair_status": classify_pair(y, n),
                       "same_recorded_venue_millisecond": venue_diff == 0, "absolute_venue_millisecond_difference": venue_diff,
                       "capture_continuity_verified": False, "actual_order_arrival_authenticated": False})
    return result


def save(path, report):
    path.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")


def run(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    records, contexts, prior_proofs, bindings = read_inputs()
    pairs, parts = select_pairs(records, contexts)
    output.mkdir(parents=True, exist_ok=False)
    save(output / "preselected_early_pairs.json", [
        {"event_date_et": day, "condition_id": condition, "archive_millisecond_utc": stamp.isoformat(timespec="milliseconds"),
         "snapshots": {"yes": yes, "no": no}} for (day, condition, stamp), yes, no in pairs
    ])
    joined, receipts = scan_parts(parts, contexts, prior_proofs)
    results = assemble(pairs, joined)
    summary = []
    for day in DAYS:
        daily = [row for row in results if row["event_date_et"] == day]
        status = Counter(row["witness_pair_status"] for row in daily)
        summary.append({"event_date_et": day, "pair_count": len(daily), "status_counts": {
            key: status[key] for key in CATEGORIES}, "same_recorded_venue_millisecond_pairs": sum(
                row["same_recorded_venue_millisecond"] for row in daily)})
    for name, content in (("verified_early_pairs.json", results), ("pair_witness_by_date.json", summary),
                          ("companion_projection_receipts.json", receipts)):
        save(output / name, content)
    counts = Counter(row["witness_pair_status"] for row in results)
    report = {"status": "partial_early_pair_provenance_projection" if counts[CATEGORIES[3]]
              else "complete_early_pair_provenance_projection",
              "recorded_at_utc": datetime.now(UTC).isoformat(), "development_only": True, "event_dates_et": DAYS,
              "target_pairs": len(pairs), "target_snapshot_ordinals": len(joined), "target_parts": len(receipts),
              "exactly_joined_ordinals": sum(row["witness_status"] == "exact_provenance_join" for row in joined.values()),
              "pair_status_counts": {category: counts[category] for category in CATEGORIES},
              "pairs_same_recorded_venue_millisecond": sum(row["same_recorded_venue_millisecond"] for row in results),
              "companion_bytes_requested": sum(row["range_bytes_requested"] for row in receipts),
              "projected_companion_columns": BASE["PROVENANCE"], "range_byte_cap_per_part": BASE["BYTE_CAP"], "retry_count": 0,
              "input_files_sha256": bindings, "files_sha256": {path.name: digest(path.read_bytes()) for path in output.iterdir()},
              "runner_sha256": digest(Path(__file__).read_bytes()), "new_lean_data_bytes": 0, "new_price_or_size_reads": 0,
              "capture_continuity_verified": False, "actual_order_arrival_authenticated": False, "settlement_outcomes_read": False,
              "models_run": 0, "orders_simulated": 0, "strategy_returns_calculated": False,
              "limitations": ["Same retained source and same archive millisecond establish archived provenance only.",
                              "Different retained witnesses do not exclude a common underlying observer.",
                              "No sub-millisecond order, continuous state, order arrival or fills is established.",
                              "Only 38 exact ordinal rows are retained, although compressed companion ranges can contain other rows."]}
    save(output / "completion.json", report)
    print(json.dumps(report["pair_status_counts"], sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    run(parser.parse_args().output)
