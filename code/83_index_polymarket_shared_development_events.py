import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy


HERE = Path(__file__).resolve().parent
SHARED_RUNNER = HERE / "78_export_polymarket_nov24_shared_input.py"
SHARED = runpy.run_path(str(SHARED_RUNNER))
ROOT = SHARED["ROOT"]
OUTPUT = ROOT / "polymarket_nov21_24_shared_development_events_20261126"
ROSTER = "polymarket_post_fee_threshold_identity_20261126"
ARCHIVE = "polymarket_nov21_23_precutoff_trade_inputs_20261126"
CATALOG = "polymarket_nov21_23_precutoff_manifest_20261126"
DEPTH = "polymarket_nov21_24_v31_depth_20261126"
NOV24 = "polymarket_nov24_shared_input_20261126"
ARCHIVE_RUNNER = HERE / "81_audit_polymarket_nov21_23_precutoff_trade_inputs.py"
DATES = tuple(f"2026-11-{day}" for day in range(21, 25))
NEED_DATES = set(DATES[:3])
HOUR = timedelta(hours=1)
CONDITION_FIELDS = SHARED["CONDITION_FIELDS"]
OBSERVATION_FIELDS = SHARED["OBSERVATION_FIELDS"]
PACKET_FIELDS = {"schema", "event_date_et", "event_group", "start_inclusive_utc",
                 "decision_time_utc", "conditions", "observations"}
PACKET_SCHEMA = "polymarket_shared_market_input_v1"
PRICE = re.compile(r"[01]\.\d{4}")
SIZE = re.compile(r"(?:0|[1-9]\d*)\.\d{6}")


def digest(data):
    return sha256(data).hexdigest()


def index_unique(rows, key, expected=None):
    index = {key(row): row for row in rows}
    if len(index) != len(rows) or (expected is not None and index.keys() != expected):
        raise ValueError("Unexpected or repeated source keys")
    return index


def check_receipt_links(receipt, field, bindings):
    for path, expected in receipt[field].items():
        if path not in bindings:
            bindings[path] = digest(Path(path).read_bytes())
        if bindings[path] != expected:
            raise ValueError(f"Cross-receipt input mismatch: {path}")


def parse_jsonl(raw):
    return [json.loads(line) for line in raw.splitlines()]


def load_sources(bindings):
    read_bound = SHARED["read_bound"]
    roster_receipt, (roster_bytes,) = read_bound(ROSTER, ("event_rosters.json",), bindings)
    archive_receipt, (rows, conditions, days, parts, hours) = read_bound(
        ARCHIVE, ("archive_trade_rows.jsonl", "condition_trade_coverage.json", "date_trade_coverage.json",
                  "part_receipts.json", "hour_checks.json"), bindings,
    )
    _, (catalog,) = read_bound(CATALOG, ("hour_coverage.jsonl",), bindings)
    depth_receipt, (depth_days, depth_rows) = read_bound(
        DEPTH, ("date_depth_summary.json", "snapshot_depth_summary.json"), bindings,
    )
    prior_receipt, (prior_packet,) = read_bound(NOV24, ("common_market_input.json",), bindings)
    cases = (
        roster_receipt["settlement_label_fields_projected"], roster_receipt["formal_evaluation_cohort_selected"],
        archive_receipt["settlement_outcomes_read"], archive_receipt["strategy_runs"], archive_receipt["orders_placed"],
        depth_receipt["settlement_labels_read"], depth_receipt["orders_simulated"], depth_receipt["returns_calculated"],
        depth_receipt["formal_evaluation_cohort_selected"], prior_receipt["outcome_fields_read"],
        prior_receipt["models_run"], prior_receipt["orders_placed"], prior_receipt["returns_computed"],
    )
    if (any(cases) or not archive_receipt["development_only"] or not prior_receipt["development_only"]
            or prior_receipt["formal_evaluation_selected"] or not archive_receipt["fixed_dates_et"] == list(DATES[:3])
            or archive_receipt["status"] not in {"completed", "partial"}):
        raise ValueError("Upstream receipts exceed or differ from this development-only scope")
    for receipt, field in ((archive_receipt, "input_files_sha256"), (depth_receipt, "input_files_sha256"),
                           (prior_receipt, "source_files_sha256")):
        check_receipt_links(receipt, field, bindings)
    for path, expected in ((ARCHIVE_RUNNER, archive_receipt["runner_sha256"]),
                           (SHARED_RUNNER, prior_receipt["runner_sha256"])):
        bindings[str(path)] = digest(path.read_bytes())
        if bindings[str(path)] != expected:
            raise ValueError(f"Producer script differs from receipt: {path.name}")
    if prior_receipt["packet_sha256"] != digest(prior_packet) or prior_receipt["packet_bytes"] != len(prior_packet):
        raise ValueError("Nov24 packet does not match its canonical receipt")
    raw_rows = parse_jsonl(rows)
    checked_hours, checked_parts = json.loads(hours), json.loads(parts)
    if (archive_receipt["eligible_trade_messages"] != len(raw_rows)
            or archive_receipt["requested_hours"] != len(checked_hours)
            or archive_receipt["verified_hours"] != sum(row["projection_complete"] for row in checked_hours)
            or archive_receipt["part_states"] != dict(Counter(row["state"] for row in checked_parts))
            or any(row["event_date_et"] not in NEED_DATES for row in raw_rows + checked_hours + checked_parts)):
        raise ValueError("Archive aggregate counts or scope do not reconcile")
    return (json.loads(roster_bytes), archive_receipt, raw_rows, json.loads(conditions), json.loads(days), checked_parts,
            checked_hours, parse_jsonl(catalog), json.loads(depth_days), json.loads(depth_rows), prior_receipt, prior_packet)


def event_rosters(all_rosters):
    rosters = index_unique([row for row in all_rosters if row["event_date_et"] in DATES],
                           lambda row: row["event_date_et"], set(DATES))
    condition_ids, asset_ids = set(), set()
    for date, event in rosters.items():
        cutoff = datetime.fromisoformat(f"{date}T11:00:00+00:00")
        expected_slug = f"bitcoin-above-on-november-{int(date[-2:])}-2026"
        contracts = [{key: row[key] for key in CONDITION_FIELDS} for row in event["contracts"]]
        event_conditions = {row["condition_id"] for row in contracts}
        assets = {row[key] for row in contracts for key in ("yes_asset_id", "no_asset_id")}
        if (event["rule_status"] != "exact_later_rule" or event["event_slug"] != expected_slug
                or event["diagnostic_cutoff_utc"] != cutoff.isoformat() or len(contracts) != 11
                or len(event_conditions) != 11 or len(assets) != 22 or condition_ids & event_conditions
                or asset_ids & assets or any(not SHARED["HASH"].fullmatch(value) for value in event_conditions)
                or any(not SHARED["TOKEN"].fullmatch(token) or int(token) >= 2**256 for token in assets)
                or any(not SHARED["STRIKE"].fullmatch(row["strike_usdt"]) for row in contracts)
                or len({Decimal(row["strike_usdt"]) for row in contracts}) != 11):
            raise ValueError(f"Missing or inconsistent event roster for {date}")
        condition_ids.update(event_conditions)
        asset_ids.update(assets)
        event["common_contracts"] = sorted(contracts, key=lambda row: Decimal(row["strike_usdt"]))
    return rosters


def verify_hours(event, start, cutoff, catalog, checks, scans):
    hours = {(start + offset * HOUR).strftime("%Y-%m-%dT%H"): start + offset * HOUR for offset in range(6)}
    manifest_by_hour = index_unique(catalog, lambda row: row["hour_utc"], hours.keys())
    checks_by_hour = index_unique(checks, lambda row: row["hour_utc"], hours.keys())
    parts_by_hour = defaultdict(list)
    for scan in scans:
        if scan["hour_utc"] not in hours:
            raise ValueError("Unexpected archive part hour")
        parts_by_hour[scan["hour_utc"]].append(scan)
    verified, verified_parts, part_row_counts = [], {}, Counter()
    for hour, hour_start in hours.items():
        check, manifest = checks_by_hour[hour], manifest_by_hour[hour]
        shared_keys = ("event_date_et", "hour_start_utc", "hour_end_utc", "manifest_generation",
                       "manifest_sha256", "manifest_state", "capture_metadata")
        if (any(check[key] != manifest[key] for key in shared_keys) or manifest["event_slug"] != event["event_slug"]
                or manifest["diagnostic_cutoff_utc"] != cutoff.isoformat()
                or manifest["hour_start_utc"] != hour_start.isoformat()
                or manifest["hour_end_utc"] != (hour_start + HOUR).isoformat()):
            raise ValueError("Archive hour checks differ from the published manifest")
        published = manifest["manifest_state"] == "published_crypto_pair"
        expected = [part for part in manifest["crypto_files"] if published and part["role"] == "lean"]
        expected_parts = index_unique(expected, lambda row: row["file"])
        checked_parts = index_unique(parts_by_hour[hour], lambda row: row["file"], expected_parts.keys())
        if check["part_states"] != dict(Counter(part["state"] for part in checked_parts.values())):
            raise ValueError("Archive hour check states differ from individual scans")
        for name, part in checked_parts.items():
            object_hash = expected_parts[name]["sha256"]
            if (part["source_sha256"] != object_hash or part["manifest_generation"] != manifest["manifest_generation"]
                    or part["manifest_sha256"] != manifest["manifest_sha256"]):
                raise ValueError("Archive part differs from its manifest")
            if part["state"] != "verified_projection":
                continue
            identity = part["object_identity"]
            if (identity["x-bz-info-sha256"] != object_hash or not identity.get("x-bz-file-id")
                    or int(identity["content-length"]) != expected_parts[name]["bytes"]):
                raise ValueError("Verified archive object has inconsistent identity")
            verified_parts[hour, name] = (manifest["manifest_generation"], object_hash)
            part_row_counts[hour, name] = part["counts"].get("eligible", 0)
        complete = bool(checked_parts) and all((hour, name) in verified_parts for name in checked_parts)
        if check["projection_complete"] is not complete:
            raise ValueError("Archive hour state does not match every manifest-listed part")
        if complete:
            verified.append(hour)
    return verified, sorted(hours.keys() - set(verified)), verified_parts, part_row_counts


def validate_observations(rows, contracts, start, cutoff, parts=None):
    by_condition = index_unique(contracts, lambda row: row["condition_id"])
    source_counts, ordinals = Counter(), Counter()
    checked = []
    for row in rows:
        field_set = OBSERVATION_FIELDS if parts is None else OBSERVATION_FIELDS | {"event_date_et", "archive_object_sha256"}
        if set(row) != field_set:
            raise ValueError("Unexpected observation fields")
        condition = by_condition[row["condition_id"]]
        hour = datetime.strptime(row["hour_utc"], "%Y-%m-%dT%H").replace(tzinfo=UTC)
        venue = datetime.fromisoformat(row["venue_at_utc"])
        receive = datetime.fromisoformat(row["received_at_utc"])
        lag = row["recv_lag_ms"]
        key = (row["hour_utc"], row["archive_file"])
        if parts is not None and parts.get(key) != (row["manifest_generation"], row["archive_object_sha256"]):
            raise ValueError("Observation does not belong to a verified pinned archive part")
        side = row["token_side"]
        if (side not in {"yes", "no"} or row["asset_id"] != condition[f"{side}_asset_id"]
                or row["strike_usdt"] != condition["strike_usdt"] or not SHARED["HASH"].fullmatch(row["transaction_hash"])
                or int(row["transaction_hash"], 16) == 0 or row["reported_side"] not in {"BUY", "SELL"}
                or type(row["row_ordinal"]) is not int or row["row_ordinal"] < 0
                or not PRICE.fullmatch(row["reported_token_price"]) or not 0 < Decimal(row["reported_token_price"]) < 1
                or not SIZE.fullmatch(row["reported_token_size"]) or Decimal(row["reported_token_size"]) <= 0
                or type(lag) is not int or venue.utcoffset() != timedelta(0) or receive.utcoffset() != timedelta(0)
                or venue + timedelta(milliseconds=lag) != receive or not start <= venue <= receive < cutoff
                or not hour <= receive < hour + HOUR):
            raise ValueError("Invalid archived print, native ID, physical ordinal, or pre-decision UTC clock")
        source_counts[key] += 1
        ordinals[row["hour_utc"], row["row_ordinal"]] += 1
        checked.append({field: row[field] for field in OBSERVATION_FIELDS})
    order = lambda row: (datetime.fromisoformat(row["received_at_utc"]), row["hour_utc"], row["row_ordinal"],
                         row["archive_file"])
    return sorted(checked, key=order), source_counts, sum(value - 1 for value in ordinals.values())


def describe_depth(event, cutoff, summary, depth_rows):
    valid_statuses = {"bounded_book_rows_checked", "bounded_book_rows_checked_reused"}
    if (summary["status"] not in valid_statuses or summary["event_slug"] != event["event_slug"]
            or summary["window_start_utc"] != cutoff.isoformat()
            or summary["roster_conditions"] != 11 or summary["roster_outcome_tokens"] != 22):
        raise ValueError("Unexpected post-cutoff diagnostic book scope")
    end = datetime.fromisoformat(summary["window_end_utc"])
    if end != cutoff + timedelta(minutes=15):
        raise ValueError("Unexpected post-cutoff diagnostic endpoint")
    identities = index_unique(event["common_contracts"], lambda row: row["condition_id"])
    sides, matches, statuses = defaultdict(set), defaultdict(set), Counter()
    for row in depth_rows:
        condition, side = row["condition_id"], row["outcome_token_side"]
        if side not in {"yes", "no"} or row["asset_id"] != identities[condition][f"{side}_asset_id"]:
            raise ValueError("Archive direct snapshot has a mismatched native token ID")
        receive = datetime.fromisoformat(row["collector_time_utc"])
        venue = datetime.fromisoformat(row["venue_time_utc"])
        if (not cutoff <= receive < end or not cutoff <= venue <= receive
                or receive.utcoffset() != timedelta(0) or venue.utcoffset() != timedelta(0)):
            raise ValueError("Archive direct snapshot has an invalid diagnostic clock")
        statuses[row["result"]] += 1
        if row["result"] == "valid_uncrossed_two_sided_depth":
            sides[condition].add(side)
            matches[condition, row["collector_time_utc"]].add(side)
    pairs = {condition for (condition, _), values in matches.items() if len(values) == 2}
    counts = summary["counts"]
    if (counts["matched_book_records"] != len(depth_rows) or counts["records_by_status"] != dict(statuses)
            or counts["conditions_with_either_token_valid"] != len(sides)
            or counts["conditions_with_both_tokens_valid_somewhere"] != sum(len(value) == 2 for value in sides.values())
            or counts["conditions_with_both_tokens_valid_at_same_collector_ms"] != len(pairs)
            or counts["condition_collector_ms_pairs_both_tokens_valid"] != sum(len(value) == 2 for value in matches.values())):
        raise ValueError("Book snapshot identities or statuses do not reconcile")
    return sides, pairs


def condition_coverage(event, rows, complete, depth_sides, depth_pairs, upstream):
    by_condition = defaultdict(Counter)
    for row in rows:
        by_condition[row["condition_id"]][row["token_side"]] += 1
    result = []
    for condition in event["common_contracts"]:
        identity = condition["condition_id"]
        sides = by_condition[identity]
        if upstream is not None:
            source = upstream[identity]
            if (source["strike_usdt"] != condition["strike_usdt"] or source["hour_coverage_complete"] is not complete
                    or source["eligible_rows"] != sum(sides.values()) or source["eligible_rows_by_token"] != dict(sides)):
                raise ValueError("Independently counted pre-cutoff rows differ from upstream condition coverage")
        history_status = "observed_in_complete_projection" if sides else "zero_rows_in_complete_projection"
        if not complete:
            history_status = "observed_in_partial_projection" if sides else "unknown_due_to_partial_projection"
        result.append({**condition, "event_date_et": event["event_date_et"],
                       "precutoff_history_status": history_status, "observed_trade_rows": sum(sides.values()),
                       "observed_trade_rows_by_token": dict(sides),
                       "post_cutoff_valid_direct_book_tokens": sorted(depth_sides.get(identity, set())),
                       "post_cutoff_valid_both_tokens_at_same_archive_millisecond": identity in depth_pairs})
    return result


def same_date(rows, date):
    return [row for row in rows if row["event_date_et"] == date]


def packet_index(path, packet_bytes, status, schema):
    return {"precutoff_status": status, "packet_path": str(path.resolve()) if path else None,
            "packet_sha256": digest(packet_bytes) if packet_bytes is not None else None, "packet_schema": schema,
            "packet_bytes": len(packet_bytes) if packet_bytes is not None else None}


def export(output):
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}")
    bindings = {}
    (raw_rosters, archive_receipt, raw_rows, upstream_conditions, upstream_dates, parts, checks, manifests, depth_dates,
     depth_rows, prior_receipt, prior_bytes) = load_sources(bindings)
    rosters = event_rosters(raw_rosters)
    dates = index_unique(upstream_dates, lambda row: row["event_date_et"], NEED_DATES)
    checked_depth = index_unique(depth_dates, lambda row: row["event_date_et"], set(DATES))
    if any(row["event_date_et"] not in NEED_DATES for row in upstream_conditions + manifests):
        raise ValueError("Trade coverage files contain dates outside the Nov21–23 scan")
    if any(row["event_date_et"] not in DATES for row in depth_rows):
        raise ValueError("Book coverage files contain dates outside the four-event development scope")
    packet_outputs, date_index, condition_index = {}, [], []
    prior = json.loads(prior_bytes)
    for date in DATES:
        event = rosters[date]
        start = datetime.fromisoformat(f"{date}T05:00:00+00:00")
        cutoff = datetime.fromisoformat(f"{date}T11:00:00+00:00")
        contracts = event["common_contracts"]
        scope = {"event_date_et": date, "event_group": event["event_slug"],
                 "start_inclusive_utc": start.isoformat(), "decision_time_utc": cutoff.isoformat()}
        depth_sides, depth_pairs = describe_depth(event, cutoff, checked_depth[date], same_date(depth_rows, date))
        if date == DATES[-1]:
            if (prior.get("schema") != SHARED["SCHEMA"] or set(prior) != PACKET_FIELDS
                    or any(prior[key] != value for key, value in scope.items()) or prior["conditions"] != contracts
                    or SHARED["canonical"](prior) != prior_bytes or prior_receipt["verified_archive_hours"] != 6):
                raise ValueError("Immutable Nov24 packet differs from the common input field contract")
            rows, _, collisions = validate_observations(prior["observations"], contracts, start, cutoff)
            if rows != prior["observations"] or collisions or len(rows) != prior_receipt["observation_count"]:
                raise ValueError("Immutable Nov24 rows differ from their source count or deterministic order")
            prior_path = ROOT / NOV24 / "common_market_input.json"
            available = packet_index(prior_path, prior_bytes, "complete_projection", prior["schema"])
            upstream, missing = None, []
            verified = [(start + offset * HOUR).strftime("%Y-%m-%dT%H") for offset in range(6)]
            complete = True
        else:
            verified, missing, scanned, expected_row_counts = verify_hours(
                event, start, cutoff, same_date(manifests, date), same_date(checks, date), same_date(parts, date),
            )
            rows, counts, collisions = validate_observations(same_date(raw_rows, date), contracts, start, cutoff, scanned)
            complete = not missing and collisions == 0
            upstream_date = dates[date]
            if (counts != expected_row_counts or upstream_date["hour_coverage_complete"] is not complete
                    or upstream_date["verified_hours"] != len(verified) or upstream_date["eligible_trade_messages"] != len(rows)
                    or upstream_date["repeated_hour_ordinal_rows"] != collisions
                    or upstream_date["start_inclusive_utc"] != start.isoformat()
                    or upstream_date["cutoff_exclusive_utc"] != cutoff.isoformat()):
                raise ValueError("Date inputs do not match upstream hour, part, or physical ordinal coverage")
            upstream = index_unique(same_date(upstream_conditions, date), lambda row: row["condition_id"],
                                    {row["condition_id"] for row in contracts})
            if complete:
                packet = {"schema": PACKET_SCHEMA, **scope, "conditions": contracts, "observations": rows}
                body = SHARED["canonical"](packet)
                name = f"common_market_input_{date}.json"
                packet_outputs[name] = body
                available = packet_index(output / name, body, "complete_projection", PACKET_SCHEMA)
            else:
                available = packet_index(None, None, "incomplete_projection", None)
        per_condition = condition_coverage(event, rows, complete, depth_sides, depth_pairs, upstream)
        with_history = {row["condition_id"] for row in per_condition if row["observed_trade_rows"]}
        both_history_tokens = sum(len(row["observed_trade_rows_by_token"]) == 2 for row in per_condition)
        if upstream is None:
            expected = (prior_receipt["conditions_with_observations"], prior_receipt["conditions_with_both_tokens_observed"])
        else:
            expected = (dates[date]["conditions_with_eligible_messages"], dates[date]["conditions_with_both_tokens_observed"])
        if (len(with_history), both_history_tokens) != expected:
            raise ValueError("Event condition coverage differs from its upstream receipt")
        date_index.append({**scope, **available, "condition_count": len(contracts), "verified_archive_hours": verified,
                           "incomplete_archive_hours": missing, "repeated_hour_ordinal_rows": collisions,
                           "observed_trade_rows": len(rows), "conditions_with_observed_trades": len(with_history),
                           "conditions_with_both_tokens_observed_in_trades": both_history_tokens,
                           "conditions_with_verified_zero_trade_rows": 11 - len(with_history) if complete else None,
                           "conditions_with_trade_history_unknown": 0 if complete else 11 - len(with_history),
                           "post_cutoff_direct_book_scan_status": checked_depth[date]["status"],
                           "post_cutoff_conditions_with_valid_direct_book": len(depth_sides),
                           "post_cutoff_conditions_with_valid_both_tokens_at_same_archive_millisecond": len(depth_pairs),
                           "observed_trade_and_direct_book_conditions": len(with_history & depth_sides.keys()),
                           "observed_trade_and_same_archive_millisecond_book_conditions": len(with_history & depth_pairs)})
        condition_index.extend(per_condition)
    completed_dates = [row["event_date_et"] for row in date_index if row["packet_path"]]
    if (archive_receipt["status"] == "completed") != (len(completed_dates) == len(DATES)):
        raise ValueError("Date completeness does not reconcile to the source receipt")
    outputs = {**packet_outputs,
               "condition_coverage.json": SHARED["canonical"](condition_index),
               "event_index.json": SHARED["canonical"]({
                   "schema": "polymarket_shared_development_event_index_v1", "development_only": True,
                   "packet_field_contract": {"top_level": sorted(PACKET_FIELDS), "conditions": sorted(CONDITION_FIELDS),
                                             "observations": sorted(OBSERVATION_FIELDS)},
                   "events": date_index,
               })}
    receipt = {
        "state": "four_event_index_exported" if len(completed_dates) == len(DATES) else "four_event_index_exported_partial",
        "recorded_at_utc": datetime.now(UTC).isoformat(), "development_only": True,
        "event_dates_et": DATES, "events": len(date_index), "conditions": len(condition_index),
        "complete_packet_dates_et": completed_dates, "unavailable_packet_dates_et": sorted(set(DATES) - set(completed_dates)),
        "source_files_sha256": bindings, "files_sha256": {name: digest(data) for name, data in outputs.items()},
        "runner_path": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__).read_bytes()),
        "network_calls": 0, "outcome_fields_read": False, "forecasts_generated": False, "models_run": 0,
        "orders_placed": 0, "returns_computed": False, "formal_evaluation_selected": False,
        "limitations": [
            "The packet represents retained archived trade observations and projection checks; it does not establish capture completeness.",
            "Collector receipt is the archive's reconstruction. Its tie order does not establish venue order.",
            "Archive-reported side is preserved without an authenticated taker-side inference.",
            "Post-cutoff book diagnostics are outside the model input packets. Overlap of observed trades and post-cutoff depth does not establish execution eligibility, joint venue sequencing, or simulated fills.",
            "Zero retained rows in a complete projection do not establish absent market activity. Partial windows only establish known positive history.",
        ],
    }
    output.mkdir(parents=True, exist_ok=False)
    for name, data in outputs.items():
        (output / name).write_bytes(data)
        if digest((output / name).read_bytes()) != receipt["files_sha256"][name]:
            raise ValueError(f"Exported artifact failed byte verification: {name}")
    (output / "completion.json").write_bytes(SHARED["canonical"](receipt))
    print(f"{len(date_index)} events, {len(condition_index)} conditions, {len(completed_dates)} available shared packets")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    export(parser.parse_args().output)
