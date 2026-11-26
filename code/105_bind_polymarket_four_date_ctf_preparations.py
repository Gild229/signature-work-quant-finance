from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
from subprocess import TimeoutExpired


HERE = Path(__file__).resolve().parent
PRIMARY_PATH = HERE / "98_check_polymarket_condition_preparation_alternative.py"
LOCATOR_PATH = HERE / "97_check_polymarket_condition_preparation_locator.py"
IDENTITY_PATH = HERE / "101_bind_polymarket_ctf_position_slots.py"
PRIMARY = runpy.run_path(str(PRIMARY_PATH))
LOCATOR = runpy.run_path(str(LOCATOR_PATH))
IDENTITY = runpy.run_path(str(IDENTITY_PATH))
ROOT = LOCATOR["ROOT"]
OUTPUT = ROOT / "polymarket_nov21_24_ctf_preparation_bindings_20261126"
SOURCE_ROOT = ROOT / "polymarket_post_fee_threshold_identity_20261126"
ANCHOR_ROOT = ROOT / "polymarket_condition_preparation_alternative_20261126"
DAYS = tuple(f"2026-11-{day}" for day in range(21, 25))
CTF = LOCATOR["CTF"]
KECCAK = IDENTITY["KECCAK"]
TOPIC = "0x" + KECCAK(b"ConditionPreparation(bytes32,address,bytes32,uint256)").hex()


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != UTC.utcoffset(stamp):
        raise ValueError("Expected an explicitly UTC metadata clock")
    return stamp.astimezone(UTC)


def header_call(number, key):
    return {"jsonrpc": "2.0", "id": key, "method": "eth_getBlockByNumber", "params": [hex(number), False]}


def header_result(raw, number):
    if not isinstance(raw, dict) or int(raw["number"], 16) != number:
        raise ValueError("Unexpected historical block header")
    IDENTITY["sized_hex"](raw["hash"], 32)
    return {key: raw[key] for key in ("number", "hash", "timestamp")}


def creation_window(anchor, attempts):
    index = LOCATOR["request"](f"https://coins.llama.fi/block/polygon/{anchor}", None, attempts)
    if not isinstance(index, dict) or set(index) != {"height", "timestamp"} or abs(int(index["timestamp"]) - anchor) > 60:
        raise ValueError("Timestamp service did not return a nearby block")
    center = int(index["height"])
    heights = (center - 200, center, center + 200)
    payload = [{"jsonrpc": "2.0", "id": 0, "method": "eth_chainId", "params": []}]
    payload.extend(header_call(height, index) for index, height in enumerate(heights, 1))
    reply = PRIMARY["request"](payload, attempts)
    if set(reply) != {0, 1, 2, 3} or int(reply[0], 16) != 137:
        raise ValueError("Unexpected public chain or missing verified window header")
    headers = [header_result(reply[index], height) for index, height in enumerate(heights, 1)]
    seconds = [int(header["timestamp"], 16) for header in headers]
    if (not seconds[0] <= seconds[1] <= seconds[2] or not seconds[0] < anchor < seconds[2]
            or any(abs(stamp - anchor) > 900 for stamp in seconds) or abs(seconds[1] - anchor) > 60):
        raise ValueError("Canonical historical header times do not bracket the metadata anchor narrowly")
    return (heights[0], heights[-1]), headers, index


def decode_bounded(targets, block_range, raw):
    if not isinstance(raw, list) or len(raw) > len(targets):
        raise ValueError("Unexpected count of exact condition-preparation records")
    decoded = {}
    for entry in raw:
        condition = entry["topics"][1].lower()
        if condition not in targets or condition in decoded:
            raise ValueError("Unexpected or repeated prepared condition in the indexed projection")
        item = LOCATOR["decode_log"](entry, condition, None, TOPIC, KECCAK)
        if item["outcome_slot_count"] != 2 or not block_range[0] <= item["block_number"] <= block_range[-1]:
            raise ValueError("Unexpected slot count or timing on a bound preparation event")
        item["matches_gamma_question_id"] = None
        decoded[condition] = item
    return decoded


def capture_event(event, reference, identity):
    day = event["event_date_et"]
    target = {row["condition_id"]: row for row in event["contracts"]}
    if len(target) != 11 or any(condition not in identity for condition in target):
        raise ValueError("The event roster is not bound to 11 distinct binary CTF token identities")
    attempts = []
    verified = {}
    report = {"event_date_et": day, "attempts": attempts, "scope_targets": len(target)}
    try:
        if reference["condition_id"] in target:
            window, headers = reference["block_range"], reference["verified_window_headers"]
            verified[reference["condition_id"]] = reference["preparation"]
            report["reused_reference_condition"] = reference["condition_id"]
        else:
            anchor = min(int(utc(record["listing_metadata_utc"]).timestamp()) for record in target.values())
            window, headers, indexed = creation_window(anchor, attempts)
            report.update(listing_metadata_anchor_utc=datetime.fromtimestamp(anchor, UTC).isoformat(),
                          timestamp_index_response=indexed)
        if window[-1] - window[0] != 400:
            raise ValueError("Exact metadata audit must retain the same 401-block breadth")
        report.update(block_range=window, canonical_window_headers=headers)
        expected = set(target) - set(verified)
        rpc_params = {"address": CTF, "fromBlock": hex(window[0]), "toBlock": hex(window[-1]),
                      "topics": [TOPIC, sorted(expected)]}
        response = PRIMARY["request"]({"jsonrpc": "2.0", "id": 20, "method": "eth_getLogs", "params": [rpc_params]}, attempts)
        if set(response) != {20}:
            raise ValueError("Wrong exact-filter response identity")
        decoded = decode_bounded(expected, window, response[20])
        if decoded:
            blocks = sorted({row["block_number"] for row in decoded.values()})
            responses = PRIMARY["request"]([header_call(height, height) for height in blocks], attempts)
            if set(responses) != set(blocks):
                raise ValueError("The condition event headers are incompletely verified")
            for row in decoded.values():
                header = header_result(responses[row["block_number"]], row["block_number"])
                stamp = datetime.fromtimestamp(int(header["timestamp"], 16), UTC)
                if header["hash"] != row["block_hash"] or not stamp < utc(event["diagnostic_cutoff_utc"]):
                    raise ValueError("Creation log hash mismatch or late initialization")
                row["verified_header"] = header
                row["block_time_utc"] = stamp.isoformat()
            verified.update(decoded)
    except (ValueError, KeyError, TypeError, IndexError, TimeoutExpired) as exc:
        report.update(scope_query_status="partly_or_entirely_unverified", stop_reason=str(exc))
    else:
        report["scope_query_status"] = "exact_preparation_search_completed"
    rows = [{"event_date_et": day, "condition_id": condition, "strike_usdt": row["strike_usdt"],
             "verified_ctf_preparation": verified.get(condition),
             "status": "verified_exact_preparation" if condition in verified else "creation_not_verified_in_bounded_probe"}
            for condition, row in target.items()]
    report["preparations_verified"] = len(verified)
    print(f"{day} condition-preparation bindings verified={len(verified)}/{len(target)}", flush=True)
    return rows, report


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    bindings = {}
    seasons = IDENTITY["bound"](SOURCE_ROOT, "event_rosters.json", bindings)
    evidence = IDENTITY["bound"](ANCHOR_ROOT, "alternative_lookup.json", bindings)
    anchor = IDENTITY["bound"](LOCATOR["OUT"], "bounded_lookup.json", bindings)
    positions = IDENTITY["bound"](IDENTITY["OUTPUT"], "position_slot_bindings.json", bindings)
    if not evidence["decoded_preparations"]:
        raise ValueError("Expected the already-authenticated one-condition reference")
    reference, = evidence["decoded_preparations"]
    if not reference["ctf_preimage_verified"] or reference["condition_id"] != anchor["condition_id"]:
        raise ValueError("Prior preparation and verified window do not bind to one condition")
    prior_header = header_result(evidence["preparation_block_header"], reference["block_number"])
    if prior_header["hash"] != reference["block_hash"]:
        raise ValueError("Prior actual creation event and header disagree")
    reference = {**reference, "verified_header": prior_header,
                 "block_time_utc": datetime.fromtimestamp(int(prior_header["timestamp"], 16), UTC).isoformat()}
    parent = {"condition_id": reference["condition_id"], "preparation": reference, "block_range": anchor["block_range"],
              "verified_window_headers": anchor["header_projection"]}
    ids = {row["condition_id"]: row for row in positions if row["status"] == "unique_root_ctf_position_id_match"}
    events = [row for row in seasons if row["event_date_et"] in DAYS]
    if tuple(row["event_date_et"] for row in events) != DAYS:
        raise ValueError("Bound development events differ from the declared scope")
    rows, checks = [], []
    for event in events:
        group, check = capture_event(event, parent, ids)
        rows.extend(group)
        checks.append(check)
    OUTPUT.mkdir()
    result, logs = (OUTPUT / filename for filename in ("condition_preparations.json", "bounded_scope_checks.json"))
    result.write_text(json.dumps(rows, indent=2, sort_keys=True) + "\n")
    logs.write_text(json.dumps(checks, indent=2, sort_keys=True) + "\n")
    verified = [row["verified_ctf_preparation"] for row in rows if row["verified_ctf_preparation"]]
    digest = lambda path: sha256(path.read_bytes()).hexdigest()
    receipt = {"status": "four_date_bounded_initialization_metadata_audit_completed",
               "recorded_at_utc": datetime.now(UTC).isoformat(), "conditions": len(rows),
               "verified_prepared_conditions": len(verified), "verified_preparation_oracle_counts": dict(Counter(
                   row["oracle"] for row in verified)), "input_files_sha256": bindings,
               "files_sha256": {path.name: digest(path) for path in (result, logs)},
               "runner_sha256": digest(Path(__file__)), "dependency_sha256": {
                 str(path): digest(path) for path in (IDENTITY_PATH, LOCATOR_PATH, PRIMARY_PATH)},
               "settlement_outcomes_read": False, "model_calls": 0, "orders_sent": 0,
               "limits": "Four already examined development events, exact prepared condition topics only. Unverified or empty windows are not proof of absence. Creation proof does not identify settlement prices or payoffs."}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
