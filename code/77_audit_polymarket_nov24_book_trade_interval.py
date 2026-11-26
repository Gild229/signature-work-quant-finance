import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess

import pyarrow as pa
import pyarrow.compute as pc


PAIR_PATH = Path(__file__).with_name("71_audit_polymarket_nov24_fee_book_witness.py")
PAIR = runpy.run_path(str(PAIR_PATH))
WITNESS, SOURCE, ROOT = (PAIR[key] for key in ("WITNESS", "SOURCE", "ROOT"))
INPUT = ROOT / "polymarket_nov24_fee_book_witness_20261126"
EVENT_TYPES = ("price_change", "best_bid_ask", "book")
COLUMNS = (*WITNESS["LEAN"], "side")
EXPECTED_START = datetime(2026, 11, 24, 11, 0, 50, 535000, tzinfo=UTC)
EXPECTED_END = datetime(2026, 11, 24, 11, 0, 50, 558000, tzinfo=UTC)
TARGET_WITNESS = "p"


class NoPotentialGroups(ValueError):
    pass


def digest(value):
    return sha256(value).hexdigest()


def bound_point():
    prior_path = INPUT / "completion.json"
    pair_path = INPUT / "fee_book_witness_pair.json"
    prior_raw, pair_raw = prior_path.read_bytes(), pair_path.read_bytes()
    prior, pair = json.loads(prior_raw), json.loads(pair_raw)
    if (prior["status"] != "completed" or prior["files_sha256"][pair_path.name] != digest(pair_raw)
            or prior["runner_sha256"] != digest(PAIR_PATH.read_bytes())
            or not prior["same_retained_witness"] or not prior["shared_primary_sequence_order"]
            or prior["primary_witness"] != TARGET_WITNESS or not pair["same_retained_witness"]):
        raise ValueError("The verified prior 71 book/trade witness input changed")
    for raw_path, expected in prior["dependency_sha256"].items():
        if digest(Path(raw_path).read_bytes()) != expected:
            raise ValueError("The prior bounded projection dependency changed")
    begin, finish = (pair["records"][kind] for kind in ("book", "last_trade_price"))
    if ((datetime.fromisoformat(begin["collector_received_at_utc"]), datetime.fromisoformat(finish["collector_received_at_utc"]))
            != (EXPECTED_START, EXPECTED_END) or begin["archive_part"] != finish["archive_part"]
            or begin["archive_part"] != "2026-11-24T11.crypto.bitcoin.parquet"
            or begin["source_witness"] != TARGET_WITNESS or finish["source_witness"] != TARGET_WITNESS):
        raise ValueError("The fixed Nov24 witness and clock interval changed")
    roster_source = pair["point"]
    binding = {"condition_id": roster_source["condition_id"], "asset_id": roster_source["asset_id"],
               "start_book_ordinal": begin["row_ordinal"], "end_trade_ordinal": finish["row_ordinal"],
               "start_book_sequence": begin["sequence"], "end_trade_sequence": finish["sequence"]}
    return prior, pair["opened_parts"][begin["archive_part"]], binding, {
        str(prior_path): digest(prior_raw), str(pair_path): digest(pair_raw)}


def includes(statistics, key):
    return statistics is None or not statistics.has_min_max or statistics.min <= key <= statistics.max


def possible_groups(metadata, condition, asset):
    selected = []
    for index in range(metadata.num_row_groups):
        group = metadata.row_group(index)
        columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        if not includes(columns["market"].statistics, condition) or not includes(columns["asset_id"].statistics, asset):
            continue
        clocks, lags = columns["timestamp"].statistics, columns["recv_lag_ms"].statistics
        if clocks is not None and clocks.has_min_max and lags is not None and lags.has_min_max:
            first = clocks.min + timedelta(milliseconds=lags.min)
            last = clocks.max + timedelta(milliseconds=lags.max)
            if last < EXPECTED_START or first > EXPECTED_END:
                continue
        kind = columns["event_type"].statistics
        if kind is None or not kind.has_min_max:
            raise ValueError(f"Potential bracket row group {index} lacks event-type statistics")
        if not any(kind.min <= name <= kind.max for name in EVENT_TYPES):
            continue
        if kind.min != kind.max or kind.min not in EVENT_TYPES:
            raise ValueError(f"Potential bracket row group {index} mixes event types {kind.min!r} through {kind.max!r}")
        selected.append(index)
    if not selected:
        raise NoPotentialGroups("Footer metadata excludes every relevant group in the pinned Bitcoin lean file")
    return selected


def side_label(event_type, label):
    if event_type == "price_change":
        return {"BUY": "bid", "SELL": "ask"}.get(label, "unknown_price_change_side")
    if event_type == "best_bid_ask":
        return "quote_message_changed_side_unknown"
    return "book_snapshot_changed_side_unknown"


def exact_candidates(table, condition, asset, anchor_ordinals):
    match = pc.and_(pc.equal(table["market"].cast(pa.binary()), pa.scalar(condition, type=pa.binary())),
                    pc.equal(table["asset_id"].cast(pa.binary()), pa.scalar(asset, type=pa.binary())))
    updates, clock_rejects = {}, Counter()
    for row in table.filter(match).to_pylist():
        kind, ordinal = row["event_type"], row["row_ordinal"]
        if kind not in EVENT_TYPES or type(ordinal) is not int or ordinal < 0:
            raise ValueError("Unexpected event type or ordinal in the exact update projection")
        if ordinal in anchor_ordinals:
            continue
        venue, lag = row["timestamp"], row["recv_lag_ms"]
        if venue is None or type(lag) is not int:
            clock_rejects["unplaceable_same_token_rows_in_projected_groups"] += 1
            continue
        collector = venue + timedelta(milliseconds=lag)
        if not EXPECTED_START <= collector <= EXPECTED_END:
            continue
        if ordinal in updates:
            raise ValueError("Duplicate target ordinal in the lean projection")
        boundary = ("start_millisecond_tie" if collector == EXPECTED_START else
                    "end_millisecond_tie" if collector == EXPECTED_END else "strict_interior")
        if collector < venue:
            clock_rejects["negative_collector_lag_in_interval"] += 1
        updates[ordinal] = {"row_ordinal": ordinal, "event_type": kind, "update_side": side_label(kind, row["side"]),
                            "venue_at_utc": venue.isoformat(timespec="milliseconds"),
                            "collector_received_at_utc": collector.isoformat(timespec="milliseconds"),
                            "clock_window": boundary, "nonnegative_collector_lag": collector >= venue}
    return updates, dict(clock_rejects)


def join_witness(updates, provenance):
    rows = []
    for ordinal, update in updates.items():
        row = provenance[ordinal]
        witness = row["source_witness"]
        members = (row["witness_set"] or "").strip("|").split("|")
        if (not witness or witness not in members or type(row["is_primary_copy"]) is not bool
                or row["is_primary_copy"] != (witness == TARGET_WITNESS)):
            raise ValueError(f"Target update ordinal {ordinal} has inconsistent witness provenance")
        rows.append({**update, **row})
    return sorted(rows, key=lambda row: (row["collector_received_at_utc"], row["row_ordinal"]))


def scan(prior, source, binding, reader, report):
    manifest_url = prior["manifest_url"]
    raw, _ = SOURCE["get"](manifest_url, 1_000_000)
    manifest = json.loads(raw)
    if (digest(raw) != prior["manifest_sha256"] or manifest["generation"] != prior["manifest_generation"]
            or manifest["primary_witness"] != TARGET_WITNESS):
        raise ValueError("The published archive no longer matches the verified 71 generation and primary witness")
    entries = {entry["file"]: entry for entry in manifest["files"]}
    lean_url, provenance_url = source["url"], source["provenance_url"]
    lean, provenance = (entries[url.rsplit("/", 1)[-1]] for url in (lean_url, provenance_url))
    if (lean["role"] != "lean" or provenance["role"] != "provenance"
            or any(lean.get(key) != provenance.get(key) for key in ("category", "sub_tag", "part"))):
        raise ValueError("The pinned lean file and witness companion no longer match")
    lean_head = SOURCE["archive_head"](lean_url, lean)
    if lean_head != source["object_identity"]:
        raise ValueError("The lean archive object no longer matches the retained 71 point")
    condition = bytes.fromhex(binding["condition_id"][2:])
    asset = int(binding["asset_id"]).to_bytes(32, "big")
    report.update(manifest_url=manifest_url, manifest_sha256=digest(raw), manifest_generation=manifest["generation"],
                  archive_url=lean_url, provenance_url=provenance_url, lean_object_identity=lean_head)
    try:
        table, groups = WITNESS["projection"](reader, lean["file"], lean_url, lean_head, COLUMNS,
                                              lambda metadata: possible_groups(metadata, condition, asset))
    except NoPotentialGroups:
        updates, rejects, groups = {}, {}, []
    else:
        updates, rejects = exact_candidates(table, condition, asset, {binding["start_book_ordinal"], binding["end_trade_ordinal"]})
    report.update(lean_row_groups=groups, ordinal_candidates=len(updates), timing_rejects=rejects)
    rows = []
    if updates:
        provenance_head = SOURCE["archive_head"](provenance_url, provenance)
        if provenance_head != source["provenance_object_identity"]:
            raise ValueError("The provenance object no longer matches the retained 71 point")
        joined, provenance_groups = WITNESS["provenance_by_ordinal"](reader, provenance_url, provenance_head, set(updates))
        if SOURCE["archive_head"](provenance_url, provenance) != provenance_head:
            raise ValueError("The archive provenance object changed during the scoped read")
        rows = join_witness(updates, joined)
        report.update(provenance_row_groups=provenance_groups, provenance_object_identity=provenance_head)
    if SOURCE["archive_head"](lean_url, lean) != lean_head:
        raise ValueError("The lean archive object changed during the scoped read")
    return rows


def run(output):
    output.mkdir(parents=True, exist_ok=False)
    reader = WITNESS["BoundedRanges"]()
    rows = []
    report = {"status": "archive_interval_unverified", "development_only": True,
              "interval_utc": [EXPECTED_START.isoformat(timespec="milliseconds"), EXPECTED_END.isoformat(timespec="milliseconds")],
              "retained_witness": TARGET_WITNESS, "source_data_projection": COLUMNS,
              "maximum_range_bytes": WITNESS["BYTE_CAP"], "maximum_ranges": WITNESS["RANGE_CAP"],
              "counts": None, "price_or_size_columns_read": False, "settlement_fields_read": False,
              "orders_simulated": 0, "fill_eligibility_verified": False, "capture_continuity_verified": False,
              "limits": ["The interval covers the single pinned Bitcoin archive object used by the prior book and trade.",
                         "Endpoint-millisecond ties are reported separately without claiming an ordering within those milliseconds.",
                         "Other-witness records do not establish the time at which p saw an event, even if p is in the witness set.",
                         "A quote or snapshot message does not identify which side changed. Bid and ask counts use explicit price_change side fields only.",
                         "Archive filtering, merged records and unpublished collector gaps prevent continuity or counterfactual execution claims."]}
    try:
        prior, source, binding, input_hashes = bound_point()
        report.update(anchors=binding, input_files_sha256=input_hashes)
        rows = scan(prior, source, binding, reader, report)
        retained = [row for row in rows if row["source_witness"] == TARGET_WITNESS and row["nonnegative_collector_lag"]]
        interior = [row for row in retained if row["clock_window"] == "strict_interior"]
        counts = {"all_joined_archive_candidates": len(rows), "retained_p_strict_interior": len(interior),
                  "retained_p_start_millisecond_ties": sum(row["clock_window"] == "start_millisecond_tie" for row in retained),
                  "retained_p_end_millisecond_ties": sum(row["clock_window"] == "end_millisecond_tie" for row in retained),
                  "other_retained_witness_candidates": sum(row["source_witness"] != TARGET_WITNESS for row in rows),
                  "retained_p_interior_by_type": dict(Counter(row["event_type"] for row in interior)),
                  "retained_p_interior_by_side": dict(Counter(row["update_side"] for row in interior))}
        report.update(status="retained_p_updates_observed" if interior else "no_observed_retained_p_interior_updates", counts=counts)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, pa.ArrowException) as error:
        report["blocker"] = f"{type(error).__name__}: {error}"
    file = output / "interval_updates.json"
    SOURCE["write_json"](file, rows)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), range_reads=reader.reads,
                  range_bytes_requested=reader.bytes_requested,
                  parquet_bytes_received=sum(row.get("bytes_received", 0) for row in reader.reads),
                  runner_sha256=digest(Path(__file__).read_bytes()), runner_71_sha256=digest(PAIR_PATH.read_bytes()),
                  files_sha256={file.name: digest(file.read_bytes())})
    SOURCE["write_json"](output / "completion.json", report)
    return 0 if report["counts"] is not None else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_nov24_book_trade_interval_20261126")
    raise SystemExit(run(parser.parse_args().output))
