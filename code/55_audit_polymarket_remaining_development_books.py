import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess
import tempfile

import duckdb


HERE = Path(__file__).resolve().parent
DEPTH_SCRIPT = HERE / "43_audit_polymarket_post_cutoff_depth.py"
QUOTE_SCRIPT = HERE / "26_audit_polymarket_cutoff_quotes.py"
DEPTH = runpy.run_path(str(DEPTH_SCRIPT))
AUDIT = DEPTH["audit"]
PREVIOUS_DATES = {"2026-04-30", "2026-05-06", "2026-05-12"}
WINDOW_SECONDS = tuple(seconds for seconds in DEPTH["WINDOW_SECONDS"] if seconds <= 900)
MINUTE_BINS = 15
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def digest(body):
    return sha256(body).hexdigest()


def source_identity(url):
    response = subprocess.run(["curl", "-sSI", "--proto", "=https", "--max-time", "12", url],
                              capture_output=True, text=True, check=True)
    headers = {}
    for line in response.stdout.splitlines():
        if line.startswith("HTTP/"):
            headers = {"status": int(line.split()[1])}
        elif ":" in line:
            name, value = line.split(":", 1)
            headers[name.casefold()] = value.strip()
    if headers.get("status") != 200:
        raise ValueError(f"Archive HTTP status {headers.get('status')}")
    if not headers.get("etag") or headers.get("accept-ranges") != "bytes":
        raise ValueError("Archive object lacks an ETag or byte-range access")
    return {key: headers[key] for key in ("etag", "content-length", "last-modified", "accept-ranges")}


def bound(source, filename, bindings):
    entry = source / filename
    receipt = source / "completion.json"
    payload, metadata = entry.read_bytes(), receipt.read_bytes()
    if json.loads(metadata)["files_sha256"][filename] != digest(payload):
        raise ValueError("Input differs from its completion record")
    bindings.update({str(entry): digest(payload), str(receipt): digest(metadata)})
    return json.loads(payload)


def window_input(root, bindings):
    manifest = bound(root / "polymarket_shared_benchmark_inputs_20261125", "local_pairing_manifest.json", bindings)
    prior = bound(root / "polymarket_net_return_execution_audit_20261126", "post_cutoff_depth_15min.json", bindings)
    if ({event["date_et"] for event in prior["events"]} != PREVIOUS_DATES or prior["horizon_seconds"] != 900
            or manifest["evaluation_split_selected"] or manifest["outcome_files_read"]):
        raise ValueError("Unexpected development scope")
    events = []
    for item in manifest["events"]:
        conditions = sorted(set(item["case_to_condition"].values()))
        cutoff = datetime.fromisoformat(item["decision_time_utc"])
        if (len(conditions) != item["cases"] or item["cases"] != 11 or len(item["case_to_condition"]) != 11
                or any(not re.fullmatch(r"0x[0-9a-f]{64}", condition) for condition in conditions)
                or cutoff != datetime.fromisoformat(item["event_date_et"] + "T10:00:00+00:00")):
            raise ValueError("Unexpected event identity or historical cutoff")
        events.append((item["event_date_et"], item["event_group"], cutoff, conditions))
    if (len(events) != 14 or len({event[0] for event in events}) != 14 or len({event[1] for event in events}) != 14
            or len({condition for event in events for condition in event[3]}) != 154):
        raise ValueError("Use the exact 14-event common development cohort")
    return sorted(event for event in events if event[0] not in PREVIOUS_DATES), prior


def select_window(connection, source, conditions, lower, upper):
    markets = ",".join("?" for _ in conditions)
    predicate = f"market IN ({markets}) AND timestamp_received >= ? AND timestamp_received < ?"
    arguments = [source, *(condition.encode() for condition in conditions), lower, upper]
    statement = f"""
      SELECT CAST(market AS VARCHAR), asset_id, event_type,
             CASE WHEN event_type = 'book' THEN file_row_number END AS book_row,
             CASE WHEN event_type = 'book' THEN epoch_ms(timestamp_received) END AS received_ms,
             CASE WHEN event_type = 'book' THEN epoch_ms(timestamp) END AS venue_ms,
             floor(epoch(timestamp_received)/60)::BIGINT AS receive_minute, count(*)
      FROM read_parquet(?, file_row_number=true)
      WHERE {predicate} AND event_type IN ('book', 'price_change')
      GROUP BY ALL
    """
    projected = connection.execute(statement, arguments).fetchall()
    activity, minute_counts, clocks, rejected = Counter(), Counter(), {}, Counter()
    prior_ms = (lower - EPOCH) // timedelta(milliseconds=1)
    end_ms = (upper - EPOCH) // timedelta(milliseconds=1)
    for condition, token, kind, index, received_ms, venue_ms, minute, count in projected:
        if condition not in conditions or not isinstance(token, str) or not token.isdecimal():
            raise ValueError("Unbound archive record identity")
        activity[(condition, token, kind)] += count
        minute_counts[minute - prior_ms // 60000] += count
        if kind != "book":
            continue
        if index is None or count != 1 or index in clocks or not prior_ms <= received_ms < end_ms:
            raise ValueError("The physical snapshot row identity differs from the archive projection")
        if venue_ms is None or venue_ms < prior_ms or venue_ms > received_ms:
            rejected["missing_or_out_of_window_venue_clock" if venue_ms is None or venue_ms < prior_ms
                     else "negative_collector_delay"] += 1
            continue
        clocks[index] = condition, token, received_ms, venue_ms

    candidates = {}
    if clocks:
        indices = ",".join("?" for _ in clocks)
        details = connection.execute(f"""
          SELECT file_row_number, CAST(market AS VARCHAR), asset_id,
                 epoch_ms(timestamp_received), epoch_ms(timestamp), bids, asks
          FROM read_parquet(?, file_row_number=true)
          WHERE {predicate} AND event_type = 'book' AND file_row_number IN ({indices})
        """, [*arguments, *clocks]).fetchall()
        for index, condition, token, received_ms, venue_ms, bids, asks in details:
            if index in candidates or clocks.get(index) != (condition, token, received_ms, venue_ms):
                raise ValueError("The depth payload did not match the first-pass identity and clocks")
            if bids is None or asks is None:
                candidates[index] = None
                rejected["null_book_arrays"] += 1
                continue
            row = (condition, token, "book", EPOCH + timedelta(milliseconds=received_ms),
                   EPOCH + timedelta(milliseconds=venue_ms), bids, asks)
            candidates[index], reason = DEPTH["verify_book"](row, lower)
            if reason:
                rejected[reason] += 1
        if candidates.keys() != clocks.keys():
            raise ValueError("The second pass did not reconcile every admissible snapshot")

    snapshots = [row for row in candidates.values() if row is not None]
    snapshot_messages = sum(value for (_, _, type_), value in activity.items() if type_ == "book")
    if snapshot_messages != len(snapshots) + sum(rejected.values()):
        raise ValueError("Snapshot breakdown does not reconcile")
    return {
        "observed_condition_token_pairs_any_activity": len({(c, token) for c, token, _ in activity}),
        "price_change_messages": sum(value for (_, _, type_), value in activity.items() if type_ == "price_change"),
        "book_messages": snapshot_messages, "rejected_book_messages": dict(rejected),
        "matched_activity_by_receive_minute": {str(index): minute_counts[index] for index in range(MINUTE_BINS)},
        "snapshots": sorted(snapshots, key=lambda row: (row["collector_received_ms_after_cutoff"], row["condition_id"], row["asset_id"])),
        "by_window": [DEPTH["summarize_window"](snapshots, seconds) for seconds in WINDOW_SECONDS],
        "independently_verified_outcome_token_coverage": None,
    }


def artificial():
    cutoff = datetime(2000, 1, 1, 10, tzinfo=UTC)
    end = cutoff + timedelta(minutes=15)
    asset = "123"
    cond = "0x" + "a" * 64
    yes = '[{"price":"0.44","size":"2"}]'
    no = '[{"price":"0.55","size":"3"}]'
    with tempfile.TemporaryDirectory() as folder, duckdb.connect() as connection:
        connection.execute('CREATE TABLE fixture(market BLOB, asset_id VARCHAR, event_type VARCHAR, '
                           'timestamp_received TIMESTAMPTZ, "timestamp" TIMESTAMPTZ, bids VARCHAR, asks VARCHAR)')
        same = cutoff + timedelta(seconds=1)
        connection.executemany("INSERT INTO fixture VALUES (?, ?, ?, ?, ?, ?, ?)", [
            (cond.encode(), asset, "book", same, cutoff, yes, no),
            (cond.encode(), asset, "book", same, cutoff - timedelta(seconds=1), yes, no),
            (cond.encode(), asset, "book", same, same + timedelta(seconds=1), yes, no),
            (cond.encode(), asset, "book", same, cutoff, None, "[]"),
            (cond.encode(), asset, "book", same, cutoff, "[]", no),
            (cond.encode(), asset, "book", same, cutoff, no, yes),
            (cond.encode(), asset, "book", end, end, yes, no),
            (cond.encode(), asset, "price_change", cutoff, cutoff, None, None),
            (("0x" + "b" * 64).encode(), asset, "book", same, cutoff, yes, no),
        ])
        fixture = str(Path(folder) / "fixture.parquet")
        connection.execute("COPY fixture TO ?", [fixture])
        report = select_window(connection, fixture, [cond], cutoff, end)
        assert report["book_messages"] == 6 and report["price_change_messages"] == 1
        assert len(report["snapshots"]) == 1 and report["snapshots"][0]["asset_id"] == asset
        assert report["rejected_book_messages"] == {"negative_collector_delay": 1, "missing_or_out_of_window_venue_clock": 1,
                                                    "null_book_arrays": 1, "missing_book_side": 1, "locked_or_crossed": 1}
        assert report["by_window"][0]["qualifying_direct_snapshots"] == 0
        assert report["by_window"][1]["qualifying_direct_snapshots"] == 1
        assert report["matched_activity_by_receive_minute"]["0"] == 7
        assert report["independently_verified_outcome_token_coverage"] is None
    return ["exact_binary_condition_and_receive_window", "separate_price_change_counts", "bind_qualified_snapshot_payloads",
            "reject_missing_empty_crossed_and_invalid_clocks_separately", "exclusive_checkpoint", "retain_receive_activity_counts",
            "no_unverified_outcome_mapping"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", type=Path, required=True)
    parser.add_argument("--extension", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    bindings = {}
    events, prior = window_input(args.evidence_root.resolve(), bindings)
    checks = artificial()
    args.output.mkdir()
    events_checked, blocked = [], False
    with duckdb.connect(config={"threads": 1}) as connection:
        connection.execute("LOAD '" + str(args.extension.resolve()).replace("'", "''") + "'")
        connection.execute("SET http_timeout=25")
        connection.execute("SET http_retries=0")
        for day, group, cutoff, conditions in events:
            end = cutoff + timedelta(minutes=15)
            url = AUDIT["URL_TEMPLATE"].format(hour=cutoff.strftime("%Y-%m-%dT%H"))
            row = {"date_et": day, "event_group": group, "cutoff_utc": cutoff.isoformat(),
                   "end_utc_exclusive": end.isoformat(), "roster_conditions": len(conditions), "archive_url": url}
            if blocked:
                row.update(status="not_attempted_after_access_limit", observation=None)
            else:
                try:
                    identity = source_identity(url)
                    result = select_window(connection, url, conditions, cutoff, end)
                    if source_identity(url) != identity:
                        raise ValueError("The archive object changed during the bounded read")
                    row.update(status="bounded_window_read", source_headers=identity, observation=result)
                except (ValueError, duckdb.Error, subprocess.SubprocessError, OSError, TypeError, KeyError) as error:
                    detail = str(error)
                    blocked = bool(re.search(r"(?:HTTP|status|error)\D{0,16}(?:401|403|429)\b", detail, flags=re.I))
                    row.update(status="archive_access_failed", observation=None, reason=detail[:550])
            events_checked.append(row)
            print(day, row["status"], (row["observation"] or {}).get("book_messages"), flush=True)
    ledger_path = args.output / "post_cutoff_remaining_windows.json"
    ledger_path.write_text(json.dumps(events_checked, indent=2, allow_nan=False) + "\n")
    scanned = [row for row in events_checked if row["status"] == "bounded_window_read"]
    checkpoint = {}
    for horizon in WINDOW_SECONDS:
        prior_snapshots = sum(next(view["qualifying_direct_snapshots"] for view in event["by_window"]
                                   if view["window_seconds_exclusive"] == horizon) for event in prior["events"])
        new_snapshots = sum(next(view["qualifying_direct_snapshots"] for view in row["observation"]["by_window"]
                                 if view["window_seconds_exclusive"] == horizon) for row in scanned)
        checkpoint[str(horizon)] = {"prior_snapshot_count": prior_snapshots, "new_snapshot_count": new_snapshots,
                                    "complete_observed_windows": len(scanned) + len(prior["events"])}
    completion = {
        "state": "remaining_development_post_cutoff_archive_windows_audited", "recorded_at_utc": datetime.now(UTC).isoformat(),
        "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__).read_bytes()),
        "libraries_sha256": {str(path): digest(path.read_bytes()) for path in (DEPTH_SCRIPT, QUOTE_SCRIPT, args.extension)},
        "duckdb_version": duckdb.__version__, "input_files_sha256": bindings,
        "files_sha256": {ledger_path.name: digest(ledger_path.read_bytes())}, "artificial_checks": checks,
        "windows_requested": len(events), "windows_read": len(scanned), "windows_unknown": len(events) - len(scanned),
        "status_counts": dict(Counter(row["status"] for row in events_checked)), "checkpoint_counts": checkpoint,
        "settlement_labels_read": False, "method_outputs_read": False, "market_orders_simulated": 0,
        "formal_protocol_frozen": False, "returns_calculated": False,
        "limits": ["Only previously used development events and fixed post-cutoff diagnostic windows were queried.",
                   "Displayed size is snapshot evidence. The public PMXT source does not prove continuous coverage or fills.",
                   "Two observed token identifiers are not independently authenticated Yes/No mappings on the added dates.",
                   "A complete successful query with no snapshot is absence from these scoped archive records. Failures are unknown."],
    }
    (args.output / "completion.json").write_text(json.dumps(completion, indent=2, allow_nan=False) + "\n")
    print(json.dumps(checkpoint), flush=True)


if __name__ == "__main__":
    main()
