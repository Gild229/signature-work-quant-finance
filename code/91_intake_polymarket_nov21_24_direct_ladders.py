import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
LADDERS = ROOT / "polymarket_nov21_24_later_direct_ladders_20261126"
STATIC = ROOT / "polymarket_post_fee_threshold_identity_20261126"
COMMON = ROOT / "polymarket_nov21_24_shared_development_events_20261126"
CATALOG = ROOT / "polymarket_nov21_25_v31_manifest_20261126"
OUTPUT = ROOT / "polymarket_nov21_24_direct_ladder_intake_20261126"
BOOK_CODE = HERE / "47_intake_polymarket_direct_books.py"
PAPER_CODE = HERE / "45_rehearse_polymarket_paper_execution.py"
RAW_FILE = "direct_ladders.jsonl"
INDEX_FILE = "source_key_index.jsonl"
DAYS = tuple(f"2026-11-{day}" for day in range(21, 25))
VALID = "valid_uncrossed_two_sided_depth"
INTAKE = runpy.run_path(str(BOOK_CODE))
KEY_FIELDS = ("event_date_et", "condition_id", "asset_id", "outcome_token_side", "venue_at_utc", "received_at_utc",
              "recv_lag_ms", "manifest_generation", "row_ordinal", "source_archive_sha256", "source_file", "state")


def digest(body):
    return sha256(body).hexdigest()


def bound(directory, name, bindings):
    receipt, resource = directory / "completion.json", directory / name
    claim, body = receipt.read_bytes(), resource.read_bytes()
    spec = json.loads(claim)
    if digest(body) != spec["files_sha256"][name]:
        raise ValueError(f"Retained input SHA mismatch: {resource}")
    bindings.update({str(receipt): digest(claim), str(resource): digest(body)})
    return body, spec


def keyed(rows, key):
    entries = {key(row): row for row in rows}
    if len(entries) != len(rows):
        raise ValueError("Duplicate identity in a bound input")
    return entries


def check_intake_code(bindings):
    intake_receipt = ROOT / "polymarket_direct_book_intake_20261126/completion.json"
    paper_receipt = ROOT / "polymarket_paired_execution_rehearsal_20261126/completion.json"
    intake, paper = intake_receipt.read_bytes(), paper_receipt.read_bytes()
    if (json.loads(intake)["runner_sha256"] != digest(BOOK_CODE.read_bytes())
            or json.loads(paper)["libraries_sha256"][str(PAPER_CODE)] != digest(PAPER_CODE.read_bytes())):
        raise ValueError("The existing 47 to 45 conversion no longer matches its prior receipts")
    bindings.update({str(intake_receipt): digest(intake), str(paper_receipt): digest(paper)})


def inputs():
    bindings = {}
    check_intake_code(bindings)
    raw, receipt = bound(LADDERS, RAW_FILE, bindings)
    coverage, _ = bound(LADDERS, "coverage_by_event.json", bindings)
    static, static_receipt = bound(STATIC, "event_rosters.json", bindings)
    common, common_receipt = bound(COMMON, "event_index.json", bindings)
    common_conditions, _ = bound(COMMON, "condition_coverage.json", bindings)
    catalog, _ = bound(CATALOG, "date_coverage.jsonl", bindings)
    if (receipt["runner_sha256"] != digest((HERE / "88_capture_polymarket_later_direct_book_ladders.py").read_bytes())
            or tuple(receipt["event_dates_et"]) != DAYS or not receipt["observed_direct_ladders_only"]
            or receipt["arrival_state_verified"] or receipt["continuity_verified"] or not common_receipt["development_only"]
            or common_receipt["formal_evaluation_selected"]):
        raise ValueError("Unexpected upstream scope, code identity or approval state")
    for path, expected in receipt["input_files_sha256"].items():
        if digest(Path(path).read_bytes()) != expected:
            raise ValueError("The 88 upstream receipt does not bind to the retained archive and roster inputs")
        bindings[path] = expected
    if common_receipt["source_files_sha256"].get(str(STATIC / "event_rosters.json")) != digest(static):
        raise ValueError("The common event index does not bind to the same static identity table")
    shared = keyed(json.loads(common)["events"], lambda row: row["event_date_et"])
    dates = keyed(json.loads(coverage), lambda row: row["event_date_et"])
    known = keyed([json.loads(line) for line in catalog.splitlines()], lambda row: row["event_date_et"])
    roster = keyed(json.loads(static), lambda row: row["event_date_et"])
    conditions = keyed(json.loads(common_conditions), lambda row: (row["event_date_et"], row["condition_id"]))
    if set(shared) != set(dates) or set(dates) != set(DAYS) or set(DAYS) - set(known) or set(DAYS) - set(roster):
        raise ValueError("The four bound development event lists do not match")
    links, token_events = {}, []
    for day in DAYS:
        event, cov, static_event, manifest = shared[day], dates[day], roster[day], known[day]
        cutoff = INTAKE["utc"](static_event["diagnostic_cutoff_utc"])
        start, end = (INTAKE["utc"](cov[field]) for field in ("window_start_inclusive_utc", "window_end_exclusive_utc"))
        contracts = static_event["contracts"]
        if (event["decision_time_utc"] != cutoff.isoformat() or manifest["diagnostic_cutoff_utc"] != cutoff.isoformat()
                or event["event_group"] != static_event["event_slug"] or event["condition_count"] != len(contracts) or len(contracts) != 11
                or static_event["rule_status"] != "exact_later_rule"
                or static_event["operative_clause_sha256"] != static_receipt["operative_clause_sha256"]
                or manifest["manifest_state"] != "published_crypto_pair" or not manifest["manifest_generation"]
                or start != cutoff + timedelta(minutes=15) or end != cutoff + timedelta(hours=1)):
            raise ValueError(f"The diagnostic archive hour, static roster and common event do not match on {day}")
        for contract in contracts:
            same = conditions[day, contract["condition_id"]]
            if any(same[key] != contract[key] for key in ("yes_asset_id", "no_asset_id", "strike_usdt")):
                raise ValueError("Static identity or strike differs from common development input")
        if len([key for key in conditions if key[0] == day]) != len(contracts):
            raise ValueError("Unexpected additional common conditions")
        published = {row["file"]: row["sha256"] for row in manifest["crypto_files"] if row["role"] == "lean"}
        known_parts = {}
        for part in cov["parts"]:
            if part["state"] == "projected":
                archive_sha = part["identity"]["x-bz-info-sha256"]
                if published.get(part["file"]) != archive_sha:
                    raise ValueError("The projected ladder archive does not match the manifest")
                known_parts[part["file"]] = archive_sha
        if cov["projection_complete"] and set(known_parts) != set(published):
            raise ValueError("A complete projection must cover the full bound lean file set")
        links[day] = {"event": event["event_group"], "generation": manifest["manifest_generation"], "parts": known_parts,
                      "cutoff": cutoff, "start": start, "end": end, "coverage": cov,
                      "common_packet_sha256": event["packet_sha256"]}
        token_events.append({"event_date_et": day, "conditions": contracts})
    return raw, INTAKE["binding"]({"events": token_events}), links, receipt, bindings


def convert(row, line_sha, tokens):
    raw = {key: row[key] for key in ("condition_id", "asset_id", "record_type", "venue_at_utc", "bids", "asks")}
    raw.update(captured_at_utc=row["received_at_utc"], source_record_sha256=line_sha)
    snapshot = INTAKE["organize_snapshot"](raw, tokens)
    book = INTAKE["to_paper_book"](snapshot)
    expected = {side: tuple((Decimal(price), Decimal(amount)) for price, amount in row[side]) for side in ("bids", "asks")}
    if (book.bids != expected["bids"] or book.asks != expected["asks"] or book.asset != row["asset_id"]
            or book.captured_at != INTAKE["utc"](row["received_at_utc"]) or book.venue_at != INTAKE["utc"](row["venue_at_utc"])
            or book.evidence_id != line_sha or snapshot["outcome"] != row["outcome_token_side"]
            or snapshot["event_date_et"] != row["event_date_et"]):
        raise ValueError("The original source ladder differs from the normalized 47/45 book")
    return book


def touches(book):
    return {"bid_levels": len(book.bids), "ask_levels": len(book.asks),
            "best_bid": str(book.bids[0][0]), "best_bid_size": str(book.bids[0][1]),
            "best_ask": str(book.asks[0][0]), "best_ask_size": str(book.asks[0][1]),
            "total_displayed_bid_size": str(sum(size for _, size in book.bids)),
            "total_displayed_ask_size": str(sum(size for _, size in book.asks))}


def index_record(row, line, number, offset, tokens, dates):
    link = dates[row["event_date_et"]]
    token = tokens[row["condition_id"], row["asset_id"]]
    venue, received = (INTAKE["utc"](row[name]) for name in ("venue_at_utc", "received_at_utc"))
    if (token["event_date_et"] != row["event_date_et"] or token["outcome"] != row["outcome_token_side"]
            or row["manifest_generation"] != link["generation"] or link["parts"].get(row["source_file"]) != row["source_archive_sha256"]
            or not re.fullmatch(r"[0-9a-f]{64}", row["source_archive_sha256"])
            or type(row["row_ordinal"]) is not int or row["row_ordinal"] < 0 or type(row["recv_lag_ms"]) is not int
            or not link["start"] <= received < link["end"] or venue > received
            or received - venue != timedelta(milliseconds=row["recv_lag_ms"])):
        raise ValueError("Ladder identity, generation, source hash or archival clocks do not match the bounds")
    line_sha = digest(line)
    fields = {key: row[key] for key in KEY_FIELDS}
    fields.update(source_ledger_line_number=number, source_ledger_byte_offset=offset, source_ledger_line_bytes=len(line),
                  source_record_sha256=line_sha, venue_before_diagnostic_window=venue < link["start"],
                  venue_before_diagnostic_cutoff=venue < link["cutoff"], intake_status="source_invalid_no_book_conversion")
    if row["state"] == VALID:
        fields.update(touches(convert(row, line_sha, tokens)), intake_status="direct_ladder_converted")
    else:
        if "bids" in row or "asks" in row:
            raise ValueError("Invalid source record unexpectedly has retained full level arrays")
        fields.update(bid_levels=row.get("bid_levels"), ask_levels=row.get("ask_levels"))
    return fields


class ObservedLadderLedger:
    def __init__(self, raw, index, tokens):
        self.raw = raw
        self.index = keyed(index, lambda row: (row["manifest_generation"], row["row_ordinal"]))
        self.tokens = tokens

    def book(self, manifest_generation, row_ordinal):
        index = self.index[manifest_generation, row_ordinal]
        if index["intake_status"] != "direct_ladder_converted":
            raise ValueError(f"No full two-sided ladder was retained for this source key: {index['state']}")
        offset, size = index["source_ledger_byte_offset"], index["source_ledger_line_bytes"]
        line = self.raw[offset:offset + size]
        if len(line) != size or digest(line) != index["source_record_sha256"]:
            raise ValueError("Original ladder bytes changed at the stored index offset")
        row = json.loads(line)
        book = convert(row, index["source_record_sha256"], self.tokens)
        if (any(row[key] != index[key] for key in KEY_FIELDS)
                or any(index[key] != value for key, value in touches(book).items())):
            raise ValueError("The loaded ladder does not reconcile to its retained index")
        return book


def load_intake(output=OUTPUT):
    raw, tokens, _, _, bindings = inputs()
    joined, receipt = bound(Path(output), INDEX_FILE, {})
    if (receipt["input_files_sha256"] != bindings or receipt["raw_ledger_sha256"] != digest(raw)
            or receipt["runner_sha256"] != digest(Path(__file__).read_bytes())):
        raise ValueError("The ladder index and source or loader identities do not match")
    return ObservedLadderLedger(raw, [json.loads(line) for line in joined.splitlines()], tokens)


def summarize(index, links):
    output = []
    for day, link in links.items():
        rows = [row for row in index if row["event_date_et"] == day]
        valid = [row for row in rows if row["intake_status"] == "direct_ladder_converted"]
        cov = link["coverage"]
        observed = {(row["condition_id"], row["outcome_token_side"]) for row in valid}
        if len(rows) != cov["recorded_books"] or len(valid) != cov["valid_full_ladders"] or len({c for c, _ in observed}) != cov["conditions_with_valid_ladders"]:
            raise ValueError(f"The direct-ladder intake totals differ from the pinned 88 receipt on {day}")
        output.append({"event_date_et": day, "event_group": link["event"], "window_start_inclusive_utc": link["start"].isoformat(),
                       "window_end_exclusive_utc": link["end"].isoformat(), "archive_projection_complete": cov["projection_complete"],
                       "manifest_generation": link["generation"], "common_packet_sha256": link["common_packet_sha256"],
                       "source_records": len(rows), "full_ladders_converted": len(valid), "invalid_source_records": len(rows) - len(valid),
                       "records_by_source_state": dict(Counter(row["state"] for row in rows)),
                       "valid_ladders_by_outcome_token": dict(Counter(row["outcome_token_side"] for row in valid)),
                       "condition_token_pairs_with_a_valid_ladder": len(observed),
                       "conditions_with_valid_ladders": len({c for c, _ in observed}),
                       "conditions_with_valid_ladders_on_both_tokens_somewhere":
                           sum({(c, "yes"), (c, "no")} <= observed for c in {k for k, _ in observed}),
                       "valid_ladders_venue_before_window": sum(row["venue_before_diagnostic_window"] for row in valid),
                       "valid_ladders_venue_before_cutoff": sum(row["venue_before_diagnostic_cutoff"] for row in valid)})
    return output


def run(output):
    raw, tokens, dates, source, bindings = inputs()
    index, offset = [], 0
    for number, line in enumerate(raw.splitlines(keepends=True), start=1):
        index.append(index_record(json.loads(line), line, number, offset, tokens, dates))
        offset += len(line)
    if offset != len(raw) or len(index) != source["total_records"]:
        raise ValueError("The byte index does not cover all source records")
    ledger = ObservedLadderLedger(raw, index, tokens)
    valid = [row for row in index if row["intake_status"] == "direct_ladder_converted"]
    if len(valid) != source["valid_full_ladders"]:
        raise ValueError("The number of converted source ladders changed")
    for row in valid:
        ledger.book(row["manifest_generation"], row["row_ordinal"])
    daily = summarize(index, dates)
    output.mkdir(parents=True, exist_ok=False)
    index_path, daily_path = output / INDEX_FILE, output / "intake_by_date.json"
    index_path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in index))
    daily_path.write_text(json.dumps(daily, sort_keys=True, indent=2) + "\n")
    report = {"recorded_at_utc": datetime.now(UTC).isoformat(), "status": "offline_observed_direct_ladder_intake_verified",
              "fixed_dates_et": DAYS, "source_records_indexed": len(index), "full_ladders_converted_and_reloaded": len(valid),
              "invalid_source_records_preserved": len(index) - len(valid), "raw_ledger_path": str(LADDERS / RAW_FILE),
              "raw_ledger_sha256": digest(raw), "runner_sha256": digest(Path(__file__).read_bytes()),
              "intake_47_sha256": digest(BOOK_CODE.read_bytes()), "paper_structure_45_sha256": digest(PAPER_CODE.read_bytes()),
              "input_files_sha256": bindings, "files_sha256": {path.name: digest(path.read_bytes()) for path in (index_path, daily_path)},
              "network_calls": 0, "archive_arrival_book_verified": False, "capture_continuity_verified": False,
              "settlement_outcomes_read": False, "model_runs": 0, "orders_simulated": 0, "returns_calculated": False,
              "limits": ["These were already captured direct ladders in fixed post-cutoff archival intervals, without an arrival time, freshness rule or fill model.",
                         "The source-record digest hashes the exact retained 88 JSONL line, including the line terminator; the separate source archive hash names its provider object.",
                         "Venue timestamps and nominal archive receipt timestamps are preserved as recorded. The latter are not authenticated local or order arrival.",
                         "The index stores touch/size summaries and references, without copying complete ladders."]}
    (output / "completion.json").write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    run(parser.parse_args().output)
