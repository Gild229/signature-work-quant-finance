import argparse
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess
from tempfile import TemporaryFile
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.parquet as pq


HERE = Path(__file__).resolve().parent
IDENTITY = HERE / "59_audit_polymarket_nov20_v31_books.py"
DEPTH = HERE / "60_validate_polymarket_nov20_v31_depth.py"
BOOKS = runpy.run_path(str(IDENTITY))
LEVELS = runpy.run_path(str(DEPTH))
DAY_FIRST, DAY_LAST = "2026-10-27", "2026-11-20"
RULE = "377a7fcdbfbde7f03601631b19ae532d9bc8c438876202a478458dd944fc6db5"
EXPECTED_FRIDAYS = ("2026-10-30", "2026-11-06", "2026-11-13", "2026-11-20")
STATIC_FIELDS = {"slug", "markets", "conditionId", "clobTokenIds", "outcomes", "description"}


def digest(value):
    return sha256(value).hexdigest()


def read_bound(directory, filename, hashes):
    path, receipt = directory / filename, directory / "completion.json"
    source, binding = path.read_bytes(), receipt.read_bytes()
    if json.loads(binding)["files_sha256"][filename] != digest(source):
        raise ValueError("Archive input differs from its bound completion record")
    hashes.update({str(path): digest(source), str(receipt): digest(binding)})
    return source


def static_projection(record):
    return {key: value for key, value in record.items() if key in STATIC_FIELDS}


def map_roster(payload, expected_slug, expected_conditions):
    doc = json.loads(payload, object_hook=static_projection)
    if doc["slug"] != expected_slug:
        raise ValueError("Unmatched public event identity")
    markets, used_tokens = {}, set()
    for row in doc["markets"]:
        condition = row["conditionId"]
        operative = " ".join(row["description"].partition("\n\n")[0].split())
        if condition in markets or digest(operative.encode()) != RULE:
            raise ValueError("Repeated condition or different operative rule")
        token_keys, outcomes = json.loads(row["clobTokenIds"]), json.loads(row["outcomes"])
        if outcomes != ["Yes", "No"] or len(token_keys) != 2 or token_keys[0] == token_keys[1]:
            raise ValueError("Unexpected binary token metadata")
        if any(not isinstance(token, str) or not token.isdecimal() or not 0 < int(token) < 2**256 or token in used_tokens
               for token in token_keys):
            raise ValueError("Invalid or reused outcome token")
        markets[condition] = dict(zip(("yes", "no"), token_keys, strict=True))
        used_tokens.update(token_keys)
    if set(markets) != set(expected_conditions) or len(markets) != 11:
        raise ValueError("Current static identities differ from the prior cohort roster")
    return markets


def fetch_columns(handle, metadata, context, number, columns, footer_offset):
    group = metadata.row_group(number)
    chunks = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
    for name in columns:
        chunk = chunks[name]
        offset = chunk.dictionary_page_offset if chunk.has_dictionary_page else chunk.data_page_offset
        length = chunk.total_compressed_size
        if not 4 <= offset < offset + length <= footer_offset:
            raise ValueError("Projected chunk is outside the Parquet data area")
        handle.seek(offset)
        handle.write(LEVELS["read_range"](context, offset, length, f"group {number} {name}"))
    handle.flush()


def matching_indices(raw, roster, window_start, window_end):
    positions, keys, excluded = [], [], Counter()
    for index, row in enumerate(raw):
        if row["event_type"] != "book":
            raise ValueError("A projected book-only group included a non-book record")
        condition = "0x" + row["market"].hex() if row["market"] else None
        if condition not in roster:
            continue
        venue, lag = row["timestamp"], row["recv_lag_ms"]
        if venue is None or lag is None:
            excluded["missing_clock_in_hour"] += 1
            continue
        received = venue + timedelta(milliseconds=lag)
        if not window_start <= received < window_end:
            continue
        if not window_start <= venue <= received:
            excluded["venue_clock_outside_window_or_after_capture"] += 1
            continue
        asset = str(int.from_bytes(row["asset_id"], "big")) if row["asset_id"] else None
        if asset not in roster[condition].values():
            excluded["unbound_asset_in_window"] += 1
            continue
        positions.append(index)
        keys.append((condition, asset, venue.isoformat(timespec="milliseconds"), received.isoformat(timespec="milliseconds")))
    return positions, keys, excluded


def scan_books(context, roster, start):
    trailer = LEVELS["read_range"](context, context["size"] - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    if trailer[4:] != b"PAR1" or not 0 < footer_size <= 1024 * 1024:
        raise ValueError("Unexpected Parquet trailer or footer size")
    footer_offset = context["size"] - 8 - footer_size
    footer = LEVELS["read_range"](context, footer_offset, footer_size, "Parquet footer")
    end = start + timedelta(minutes=15)
    pairs, groups_checked, excluded = [], [], Counter()
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_offset)
        handle.write(footer + trailer)
        handle.flush()
        reader = pq.ParquetFile(handle, pre_buffer=False)
        conditions = [bytes.fromhex(key[2:]) for key in roster]
        groups = BOOKS["find_book_groups"](reader.metadata, conditions)
        for number, _ in groups:
            groups_checked.append(number)
            fetch_columns(handle, reader.metadata, context, number, BOOKS["COLUMNS"], footer_offset)
            identity_rows = reader.read_row_group(number, columns=BOOKS["COLUMNS"], use_threads=False)
            indices, keys, reasons = matching_indices(identity_rows.to_pylist(), roster, start, end)
            excluded.update(reasons)
            if not indices:
                continue
            fetch_columns(handle, reader.metadata, context, number, LEVELS["DEPTH_PATHS"], footer_offset)
            arrays = reader.read_row_group(number, columns=LEVELS["DEPTH_FIELDS"], use_threads=False)
            pairs.extend(zip(keys, arrays.take(pa.array(indices)).to_pylist(), strict=True))
    sides = {(condition, token): side for condition, tokens in roster.items() for side, token in tokens.items()}
    rows, counts, paired_clocks = LEVELS["validate"](pairs, sides)
    return rows, {"book_groups_checked": groups_checked, "excluded_identity_rows": dict(excluded), "counts": counts,
                  "same_collector_millisecond_pairs": paired_clocks}


def site_base(metadata):
    url = metadata["manifest_url"]
    parts = urlsplit(url)
    start = datetime.fromisoformat(metadata["diagnostic_cutoff_utc"])
    expected_path = start.strftime("/v3.1/%Y-%m-%d/%H/%Y-%m-%dT%H.manifest.json")
    if parts.scheme != "https" or parts.netloc != "dl.pendulumflow.com" or parts.path != expected_path or parts.query or parts.fragment:
        raise ValueError("Unexpected archive manifest host or object scope")
    return url.rsplit("/", 1)[0], start


def matched_files(metadata, start):
    expected = start.strftime("%Y-%m-%dT%H.crypto.parquet")
    files = [entry for entry in metadata["crypto_files"] if entry["role"] == "lean" and entry["file"] == expected]
    if len(files) != 1 or not re.fullmatch("[0-9a-f]{64}", files[0]["sha256"]):
        raise ValueError("The catalog does not identify one exact default crypto lean object")
    selected = files[0]
    if len([entry for entry in metadata["crypto_files"] if entry["role"] == "lean"]) != 1:
        raise ValueError("Additional crypto lean partitions require explicit coverage review")
    return {"file": selected["file"], "size": selected["bytes"], "sha256": selected["sha256"]}


def check_day(metadata, context):
    base, start = site_base(metadata)
    if metadata["verified_later_rule_conditions"] != 11 or not metadata["manifest_generation"]:
        raise ValueError("The archive hour or rule metadata is incomplete")
    entry = matched_files(metadata, start)
    url = f"{base}/{entry['file']}"
    gamma_url = "https://gamma-api.polymarket.com/events/slug/" + metadata["event_slug"]
    payload, response = BOOKS["get"](gamma_url, 2_000_000)
    if response.get("status") != 200:
        raise ValueError("Public identity metadata did not return HTTP 200")
    roster = map_roster(payload, metadata["event_slug"], metadata["condition_ids"])
    identity = BOOKS["archive_head"](url, entry)
    context.update(url=url, size=entry["size"], identity=identity)
    results, summary = scan_books(context, roster, start)
    if BOOKS["archive_head"](url, entry) != identity:
        raise ValueError("The archive object changed during the bounded projection")
    return results, {**summary, "archive_url": url, "source_object_metadata": identity, "gamma_url": gamma_url,
                     "condition_token_roster": roster}


def artificial():
    utc = datetime(2000, 1, 1, 11, tzinfo=UTC)
    condition = bytes.fromhex("ab" * 32)
    roster = {"0x" + condition.hex(): {"yes": "1", "no": "2"}}
    first = {"event_type": "book", "market": condition, "asset_id": (1).to_bytes(32, "big"), "timestamp": utc,
             "recv_lag_ms": 1}
    rows = [first, {**first, "recv_lag_ms": -1}, {**first, "timestamp": utc + timedelta(minutes=15)},
            {**first, "asset_id": (3).to_bytes(32, "big")}, {**first, "timestamp": utc - timedelta(milliseconds=1)}]
    indices, keys, failures = matching_indices(rows, roster, utc, utc + timedelta(minutes=15))
    assert indices == [0] and keys[0][:2] == ("0x" + condition.hex(), "1")
    assert failures == {"unbound_asset_in_window": 1, "venue_clock_outside_window_or_after_capture": 1}
    bids, asks = ([{"price": Decimal("0.45"), "size": Decimal("5")}], [{"price": Decimal("0.55"), "size": Decimal("10")}])
    second = (keys[0][0], "2", *keys[0][2:])
    _, counts, paired = LEVELS["validate"]([(keys[0], {"bids": bids, "asks": asks}), (second, {"bids": bids, "asks": asks})],
                                           {(keys[0][0], "1"): "yes", (keys[0][0], "2"): "no"})
    assert len(paired) == counts["conditions_with_both_tokens_valid_at_same_collector_ms"] == 1
    return ["bind_identity_and_separate_invalid_clocks", "use_exclusive_window_end", "same_collector_millisecond_requires_both_tokens"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.evidence_root.resolve()
    bindings = {}
    catalog = read_bound(root / "polymarket_later_v31_manifest_coverage_20261126", "date_coverage.jsonl", bindings)
    rows = [json.loads(line) for line in catalog.splitlines()]
    dates = [row["event_date_et"] for row in rows]
    if len(rows) != len(set(dates)) or min(dates) != DAY_FIRST or max(dates) != DAY_LAST or len(rows) != 25:
        raise ValueError("Expected the full predetermined calendar intersection for source feasibility")
    observations = [row for row in rows if date.fromisoformat(row["event_date_et"]).weekday() == 4]
    if tuple(row["event_date_et"] for row in observations) != EXPECTED_FRIDAYS:
        raise ValueError("The fixed diagnostic Fridays do not match the full catalog")
    prior_root = root / "polymarket_later_v31_depth_20261126"
    prior = json.loads((prior_root / "completion.json").read_bytes())
    prior_rows = [json.loads(line) for line in read_bound(prior_root, "depth_checks.jsonl", bindings).splitlines()]
    if prior["status"] != "completed" or prior["input_roster_sha256"] is None:
        raise ValueError("The already completed November 20 audit is unbound")
    checks = artificial()
    args.output.mkdir()
    events, results, access_limited = [], [], False
    for metadata in observations:
        day = metadata["event_date_et"]
        row = {"event_date_et": day, "event_slug": metadata["event_slug"],
               "window_start_utc": metadata["diagnostic_cutoff_utc"], "manifest_generation": metadata["manifest_generation"],
               "manifest_sha256": metadata["manifest_sha256"], "manifest_state": metadata["manifest_state"]}
        context = {"bytes": 0, "ranges": []}
        observation = []
        try:
            if day == DAY_LAST:
                if (metadata["manifest_generation"] != prior["manifest_generation"] or metadata["manifest_sha256"] != prior["manifest_sha256"]
                        or row["window_start_utc"] != prior["window_utc"][0]):
                    raise ValueError("The known window differs from its prior pinned observation")
                observation = prior_rows
                row.update(status="previous_development_observation_reused", counts=prior["counts"],
                           same_collector_millisecond_pairs=prior["simultaneous_condition_collector_ms"])
            elif access_limited:
                row.update(status="not_attempted_after_access_limit", counts=None)
            else:
                observation, audit = check_day(metadata, context)
                row.update(status="bounded_book_rows_checked", **audit)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, pa.ArrowException) as exc:
            stderr = getattr(exc, "stderr", None)
            error = stderr.decode(errors="replace") if isinstance(stderr, bytes) else str(exc)
            access_limited |= bool(re.search(r"\b(?:HTTP|error)\D{0,16}(?:401|403|429)\b", error, flags=re.I))
            row.update(status="archive_window_unverified", error=error[:550], counts=None)
        row.update(new_range_bytes=context["bytes"], range_reads=context["ranges"])
        events.append(row)
        results.extend({**item, "event_date_et": day} for item in observation)
        print(day, row["status"], (row["counts"] or {}).get("condition_collector_ms_pairs_both_tokens_valid"), flush=True)
    paths = {}
    for name, values in (("date_depth_summary.json", events), ("snapshot_depth_summary.json", results)):
        content = (json.dumps(values, indent=2, allow_nan=False) + "\n").encode()
        (args.output / name).write_bytes(content)
        paths[name] = digest(content)
    completion = {"state": "later_cohort_development_friday_book_probe", "recorded_at_utc": datetime.now(UTC).isoformat(),
                  "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__).read_bytes()),
                  "libraries_sha256": {str(p): digest(p.read_bytes()) for p in (IDENTITY, DEPTH)},
                  "input_files_sha256": bindings, "files_sha256": paths,
                  "fixed_pilot_dates": EXPECTED_FRIDAYS, "selection_basis": "All Fridays in the fixed Oct 27–Nov 20 source catalog and shared metadata inventory overlap, selected before reading their book data. Nov 20 reused as the original development probe.",
                  "status_counts": dict(Counter(row["status"] for row in events)), "artificial_checks": checks,
                  "total_new_range_bytes": sum(row["new_range_bytes"] for row in events),
                  "operative_rule_sha256": RULE, "formal_evaluation_cohort_selected": False, "settlement_labels_read": False,
                  "orders_simulated": 0, "returns_calculated": False,
                  "limits": "Observed stored lean point snapshots and collector-clock equality only. Neither continuous coverage, historical fees nor executable fills are established. This rule cohort remains distinct from the April–May cohort."}
    (args.output / "completion.json").write_text(json.dumps(completion, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
