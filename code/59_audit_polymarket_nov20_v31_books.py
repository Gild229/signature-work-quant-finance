import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryFile

import pyarrow as pa
import pyarrow.parquet as pq


SLUG = "bitcoin-above-on-november-20-2026"
GAMMA = f"https://gamma-api.polymarket.com/events/slug/{SLUG}"
HOUR = "2026-11-20T11"
BASE = "https://dl.pendulumflow.com/v3.1/2026-11-20/11"
MANIFEST = f"{BASE}/{HOUR}.manifest.json"
AUDIT = "https://archive.pendulumflow.com/audit/hour/v3.1/2026-11-20/11"
FORMAT = "https://archive.pendulumflow.com/formats/v3.1"
START = datetime(2026, 11, 20, 11, tzinfo=UTC)
END = START + timedelta(minutes=15)
MAX_RANGE_BYTES = 4 * 1024 * 1024
COLUMNS = ("event_type", "market", "asset_id", "timestamp", "recv_lag_ms")
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"


def digest(data):
    return sha256(data).hexdigest()


def get(url, limit, byte_range=None, headers_only=False):
    command = ["curl", "--fail", "--silent", "--show-error", "--max-time", "18",
               "--max-filesize", str(limit)]
    if headers_only:
        command += ["--head"]
    else:
        command += ["--dump-header", "/dev/stderr"]
    if byte_range:
        command += ["--range", f"{byte_range[0]}-{byte_range[1]}"]
    result = subprocess.run([*command, url], capture_output=True, check=True)
    headers = {}
    report = result.stdout if headers_only else result.stderr
    for line in report.decode("iso-8859-1").splitlines():
        if line.startswith("HTTP/"):
            headers = {"status": int(line.split()[1])}
        elif ":" in line:
            name, value = line.split(":", 1)
            headers[name.casefold()] = value.strip()
    return (b"" if headers_only else result.stdout), headers


def audit_roster():
    payload, headers = get(GAMMA, 2_000_000)
    if headers.get("status") != 200:
        raise ValueError("Unexpected Gamma HTTP status")
    event = json.loads(payload)
    if event["slug"] != SLUG:
        raise ValueError("Unexpected Gamma event")
    rows = []
    rules = set()
    for market in event["markets"]:
        rule = " ".join(market["description"].split())
        rules.add(rule)
        condition = market["conditionId"]
        assets = json.loads(market["clobTokenIds"])
        sides = json.loads(market["outcomes"])
        if (not re.fullmatch(r"0x[0-9a-f]{64}", condition) or sides != ["Yes", "No"]
                or len(assets) != 2
                or any(not a.isdecimal() or not 0 < int(a) < 2**256 for a in assets)):
            raise ValueError("Unexpected condition or binary asset metadata")
        rows.append({"market_slug": market["slug"], "condition_id": condition,
                     "yes_asset_id": assets[0], "no_asset_id": assets[1]})
    if (len(rows) != 11 or len({row["condition_id"] for row in rows}) != 11
            or len({row[key] for row in rows for key in ("yes_asset_id", "no_asset_id")}) != 22
            or len(rules) != 1):
        raise ValueError("Unexpected BTC threshold roster")
    rule = rules.pop()
    anchors = ("Binance 1 minute candle for BTC/USDT", "closing at 12:00 in the ET timezone",
               'final "Close" price higher than the price specified in the title')
    if not all(anchor in rule for anchor in anchors):
        raise ValueError("The operative threshold rule changed")
    return {"source": GAMMA, "event_slug": SLUG, "normalized_rule_sha256": digest(rule.encode()),
            "operative_rule": "Compare the final Close of the Binance BTC/USDT one-minute candle identified by noon ET strictly against the strike. The venue text describes this candle as closing at noon ET.",
            "rule_reference_utc": "2026-11-20T17:00:00+00:00",
            "candle_timing_limit": "The rule reference is neither a verified Binance opening key nor a close-publication or settlement timestamp. Candle-key and availability mapping were not checked.",
            "markets": sorted(rows, key=lambda row: row["condition_id"])}


def archive_head(url, entry):
    _, headers = get(url, entry["size"], headers_only=True)
    if (headers.get("status") != 200 or headers.get("accept-ranges") != "bytes"
            or headers.get("x-bz-info-sha256") != entry["sha256"]
            or int(headers.get("content-length", "0")) != entry["size"]
            or not headers.get("x-bz-file-id")):
        raise ValueError("The source object did not match its manifest or advertised range access")
    return {key: headers[key] for key in ("x-bz-file-id", "x-bz-info-sha256", "content-length")}


class ArchiveRanges:
    def __init__(self, url, identity):
        self.url = url
        self.identity = identity
        self.size = int(identity["content-length"])
        self.reads = []
        self.bytes = 0

    def read(self, offset, length, purpose):
        end = offset + length - 1
        if not 0 <= offset <= end < self.size or self.bytes + length > MAX_RANGE_BYTES:
            raise ValueError("Range lies outside object or remaining byte budget")
        data, headers = get(self.url, length, (offset, end))
        expected = f"bytes {offset}-{end}/{self.size}"
        if (headers.get("status") != 206 or headers.get("content-range") != expected
                or any(headers.get(key) != self.identity[key]
                       for key in ("x-bz-file-id", "x-bz-info-sha256")) or len(data) != length):
            raise ValueError("Range returned unexpected bytes or source identity")
        self.reads.append({"offset": offset, "bytes": length, "purpose": purpose})
        self.bytes += length
        return data


def find_book_groups(metadata, conditions):
    groups = []
    for number in range(metadata.num_row_groups):
        group = metadata.row_group(number)
        columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        kind = columns["event_type"].statistics
        if kind is None or not kind.has_min_max:
            raise ValueError("Cannot prove book-only row groups from Parquet statistics")
        if not kind.min <= "book" <= kind.max:
            continue
        if kind.min != "book" or kind.max != "book":
            raise ValueError("Book rows share a group with other event types")
        market = columns["market"].statistics
        if market is not None and market.has_min_max:
            if not any(market.min <= condition <= market.max for condition in conditions):
                continue
        groups.append((number, {name: columns[name] for name in COLUMNS}))
    return groups


def read_projected_books(source, conditions):
    trailer = source.read(source.size - 8, 8, "Parquet trailer")
    footer_size = int.from_bytes(trailer[:4], "little")
    if trailer[4:] != b"PAR1" or not 0 < footer_size <= 1024 * 1024:
        raise ValueError("Unexpected Parquet trailer or oversized footer")
    footer_offset = source.size - 8 - footer_size
    footer = source.read(footer_offset, footer_size, "Parquet footer")
    with TemporaryFile() as handle:
        handle.write(b"PAR1")
        handle.seek(footer_offset)
        handle.write(footer + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        groups = find_book_groups(parquet.metadata, conditions)
        for number, columns in groups:
            for name, column in columns.items():
                offset = column.dictionary_page_offset if column.has_dictionary_page else column.data_page_offset
                length = column.total_compressed_size
                if not 4 <= offset < offset + length <= footer_offset:
                    raise ValueError("Projected column chunk lies outside Parquet data area")
                handle.seek(offset)
                handle.write(source.read(offset, length, f"group {number} {name}"))
        handle.flush()
        group_ids = [number for number, _ in groups]
        result = parquet.read_row_groups(group_ids, columns=COLUMNS, use_threads=False)
        return result, group_ids, parquet.metadata.num_row_groups


def summarize(rows, roster):
    legal_assets = {bytes.fromhex(market["condition_id"][2:]):
                    {int(market[key]).to_bytes(32, "big"): market[key]
                     for key in ("yes_asset_id", "no_asset_id")} for market in roster["markets"]}
    coverage = Counter()
    selected = []
    for row in rows:
        if row["event_type"] != "book":
            raise ValueError("Projected data includes a non-book event")
        condition = row["market"]
        if condition not in legal_assets:
            continue
        venue, lag = row["timestamp"], row["recv_lag_ms"]
        if venue is None or lag is None:
            coverage["roster_book_without_both_clocks_in_hour"] += 1
            continue
        received = venue + timedelta(milliseconds=lag)
        if not START <= received < END:
            continue
        asset = legal_assets[condition].get(row["asset_id"])
        if asset is None:
            coverage["in_window_book_with_unbound_asset"] += 1
            continue
        if venue < START:
            coverage["venue_stamped_before_cutoff"] += 1
        if lag < 0:
            coverage["negative_collector_minus_venue_delay"] += 1
        selected.append({"condition_id": "0x" + condition.hex(), "asset_id": asset,
                         "venue_time_utc": venue.isoformat(timespec="milliseconds"),
                         "collector_time_utc": received.isoformat(timespec="milliseconds")})
    matches = Counter((row["condition_id"], row["asset_id"]) for row in selected)
    coverage.update({"stored_book_rows": len(selected), "observed_condition_token_pairs": len(matches),
                     "conditions_with_a_book_row": len({condition for condition, _ in matches}),
                     "conditions_with_both_outcome_tokens_observed":
                         sum(sum(key[0] == market["condition_id"] for key in matches) == 2
                             for market in roster["markets"])})
    selected.sort(key=lambda row: (row["collector_time_utc"], row["venue_time_utc"],
                                   row["condition_id"], row["asset_id"]))
    return selected, dict(coverage)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def run(output):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "blocked", "scope": "November 20, 2026 exposed development date only",
              "window_utc": [START.isoformat(), END.isoformat()], "window_end_exclusive": True,
              "primary_endpoint_evaluated": False, "orders_simulated": False, "projected_columns": COLUMNS,
              "source_docs": [FORMAT, AUDIT], "max_market_parquet_bytes": MAX_RANGE_BYTES,
              "published_hour_audit": {"recorders": ["p", "s", "t", "u"], "primary": "p",
                                       "verification": "sampled", "gap_check_completed": False},
              "limits": ["Only stored lean book rows are counted. The publisher may omit mirrored or repeated rows.",
                         "The provider published sampled integrity checks, not a capture completeness verdict.",
                         "Collector arrival is a third-party clock. This scan does not read row-level recorder provenance.",
                         "Book identity/time do not establish displayed depth, valid two-sided quotes or simulated execution.",
                         "The venue results page for this date was exposed during source review."]}
    source = None
    try:
        roster = audit_roster()
        write_json(output / "roster.json", roster)
        payload, _ = get(MANIFEST, 1_000_000)
        manifest = json.loads(payload)
        entries = [entry for entry in manifest["files"] if entry.get("category") == "crypto"
                   and entry.get("role") == "lean"]
        if len(entries) != 1 or entries[0]["file"] != f"{HOUR}.crypto.parquet":
            raise ValueError("Expected one crypto lean file in hour manifest")
        entry = entries[0]
        url = f"{BASE}/{entry['file']}"
        identity = archive_head(url, entry)
        source = ArchiveRanges(url, identity)
        report.update(archive_url=url, source_object_metadata=identity, manifest_url=MANIFEST,
                      manifest_sha256=digest(payload), manifest_generation=manifest["generation"],
                      arrow_version=pa.__version__)
        conditions = [bytes.fromhex(row["condition_id"][2:]) for row in roster["markets"]]
        rows, group_ids, group_count = read_projected_books(source, conditions)
        if archive_head(url, entry) != identity or digest(get(MANIFEST, 1_000_000)[0]) != digest(payload):
            raise ValueError("The source changed during the projected scan")
        books, coverage = summarize(rows.to_pylist(), roster)
        (output / "book_identity_times.jsonl").write_text(
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in books))
        report.update(status="completed", observation_counts=coverage, book_row_groups=group_ids,
                      parquet_row_groups=group_count, book_only_projected_rows=rows.num_rows,
                      roster_conditions=11, roster_outcome_tokens=22)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        report["failure"] = f"{type(error).__name__}: {error}"
    finally:
        if source is not None:
            report.update(range_reads=source.reads, market_parquet_bytes=source.bytes)
        report["recorded_at_utc"] = datetime.now(UTC).isoformat()
        report["runner_sha256"] = digest(Path(__file__).read_bytes())
        report["files_sha256"] = {path.name: digest(path.read_bytes()) for path in output.iterdir()}
        write_json(output / "completion.json", report)
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_later_v31_coverage_20261126")
    raise SystemExit(run(parser.parse_args().output))
