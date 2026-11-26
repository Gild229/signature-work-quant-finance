import argparse
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess


HERE = Path(__file__).resolve().parent
PRIMARY_PATH = HERE / "98_check_polymarket_condition_preparation_alternative.py"
CTF_PATH = HERE / "105_bind_polymarket_four_date_ctf_preparations.py"
ROSTER_PATH = HERE / "65_audit_polymarket_post_fee_threshold_identity.py"
PRIMARY = runpy.run_path(str(PRIMARY_PATH))
ROOT = PRIMARY["ROOT"]
ROSTER_SOURCE = ROOT / "polymarket_post_fee_threshold_identity_20261126"
CTF_SOURCE = ROOT / "polymarket_nov21_24_ctf_preparation_bindings_20261126"
OUTPUT = ROOT / "polymarket_nov21_24_original_rule_clauses_20261126"
DAYS = tuple(f"2026-11-{day}" for day in range(21, 25))
SIGNATURE = b"QuestionInitialized(bytes32,uint256,address,bytes,address,uint256,uint256)"
HEX_32 = re.compile(r"0x[0-9a-f]{64}")
DESCRIPTION = re.compile(r"^\s*q\s*:\s*title\s*:\s*(?P<title>.+?)\s*(?:,\s*|\r?\n\s*)description\s*:\s*", re.DOTALL)
TITLE = re.compile(r"Will the price of Bitcoin be above \$(?P<strike>[0-9][0-9,]*(?:\.[0-9]+)?) on "
                   r"(?P<month>[A-Za-z]+) (?P<day>[0-9]{1,2})(?:, (?P<year>[0-9]{4}))?\?")
PARAGRAPH = re.compile(r"\r?\n[ \t]*\r?\n")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False) + "\n").encode()


def read_bound(folder, name, bindings):
    receipt, path = folder / "completion.json", folder / name
    claim, body = receipt.read_bytes(), path.read_bytes()
    meta = json.loads(claim)
    require(meta["files_sha256"][name] == digest(body), f"Pinned evidence changed: {path.name}")
    bindings.update({str(receipt): digest(claim), str(path): digest(body)})
    return meta, json.loads(body)


def read_inputs():
    bindings = {}
    roster_receipt, rosters = read_bound(ROSTER_SOURCE, "event_rosters.json", bindings)
    preparation, ctf_rows = read_bound(CTF_SOURCE, "condition_preparations.json", bindings)
    previous, anchor = read_bound(PRIMARY["OUT"], "alternative_lookup.json", bindings)
    for path, expected in ((PRIMARY_PATH, previous["runner_sha256"]), (CTF_PATH, preparation["runner_sha256"]),
                           (ROSTER_PATH, roster_receipt["runner_sha256"])):
        bindings[str(path)] = digest(path.read_bytes())
        require(bindings[str(path)] == expected, f"Upstream runner changed: {path.name}")
    require(preparation["verified_prepared_conditions"] == preparation["conditions"] == len(ctf_rows) == 44
            and not preparation["settlement_outcomes_read"] and previous["initialization_metadata_rows"] == 1
            and not roster_receipt["settlement_label_fields_projected"], "Unexpected 105/98/65 scope")
    require(all(preparation["input_files_sha256"].get(path) == bindings[path] for path in (
        str(ROSTER_SOURCE / "completion.json"), str(ROSTER_SOURCE / "event_rosters.json"),
        str(PRIMARY["OUT"] / "completion.json"), str(PRIMARY["OUT"] / "alternative_lookup.json")
    )), "105 binds different roster or anchor receipts")
    reference, = anchor["initialization_metadata"]
    known_header = anchor["preparation_block_header"]
    selected = {row["event_date_et"]: row for row in rosters if row["event_date_et"] in DAYS}
    require(set(selected) == set(DAYS) and all(
        row["operative_clause_sha256"] == roster_receipt["operative_clause_sha256"] and row["rule_status"] == "exact_later_rule"
        for row in selected.values()
    ), "Unexpected exact operative rule version")
    conditions = {(day, contract["condition_id"]): (market, contract)
                  for day, market in selected.items() for contract in market["contracts"]}
    transactions, question_ids, seen_conditions = defaultdict(list), set(), set()
    for row in ctf_rows:
        key = (row["event_date_et"], row["condition_id"])
        market, contract = conditions[key]
        event = row["verified_ctf_preparation"]
        header, tx, question = (event[field] for field in ("verified_header", "transaction_hash", "question_id"))
        posted = datetime.fromtimestamp(int(header["timestamp"], 16), UTC)
        cutoff = datetime.fromisoformat(market["diagnostic_cutoff_utc"])
        require(row["status"] == "verified_exact_preparation" and event["ctf_preimage_verified"]
                and event["condition_id"] == row["condition_id"] and event["outcome_slot_count"] == 2
                and event["oracle"] == reference["oracle"] and row["strike_usdt"] == contract["strike_usdt"]
                and HEX_32.fullmatch(tx) and HEX_32.fullmatch(question) and question not in question_ids
                and key not in seen_conditions and posted < cutoff and posted.isoformat() == event["block_time_utc"]
                and header["hash"] == event["block_hash"] and int(header["number"], 16) == event["block_number"],
                "Preparation does not bind the exact static condition, native oracle, question and pre-cutoff block")
        question_ids.add(question)
        seen_conditions.add(key)
        transactions[tx].append({"event_date_et": row["event_date_et"], "event_group": market["event_slug"],
                                 "condition_id": row["condition_id"], "strike_usdt": row["strike_usdt"],
                                 "question_id": question, "transaction_hash": tx, "oracle": event["oracle"],
                                 "block_hash": event["block_hash"], "block_number": event["block_number"],
                                 "block_time_utc": event["block_time_utc"], "cutoff_utc": cutoff.isoformat()})
    require(seen_conditions == conditions.keys() and len(transactions) == 8 and dict(Counter(
        rows[0]["event_date_et"] for rows in transactions.values()
    )) == dict.fromkeys(DAYS, 2), "Archive scope is not exactly two initialization transactions per date")
    for grouped in transactions.values():
        require(len({(item["event_date_et"], item["oracle"], item["block_hash"], item["block_number"])
                     for item in grouped}) == 1, "One selected receipt cannot bind different blocks or event days")
    known, = [item for item in transactions[reference["transaction_hash"]] if item["question_id"] == reference["question_id"]]
    require(known["block_hash"] == known_header["hash"] == reference["block_hash"]
            and known["block_number"] == int(known_header["number"], 16)
            and int(known_header["timestamp"], 16) == reference["block_timestamp"],
            "Retained 98 reference block differs from 105")
    return transactions, known, reference, roster_receipt["operative_clause_sha256"], bindings


def hex_bytes(value):
    require(isinstance(value, str) and re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", value), "Malformed hexadecimal payload")
    return bytes.fromhex(value[2:])


def parse_original(ancillary, target, author, request_timestamp, keccak, expected_clause_hash):
    require("0x" + keccak(ancillary).hex() == target["question_id"], "Ancillary Keccak does not reproduce oracle question ID")
    text = ancillary.decode("utf-8")
    field = DESCRIPTION.match(text)
    require(field is not None, "No recognized title-to-description field separator")
    title = " ".join(field["title"].split())
    item = TITLE.fullmatch(title)
    require(item is not None, "Could not bind original question title to a BTC date and strike")
    day = date.fromisoformat(target["event_date_et"])
    require(item["month"] == day.strftime("%B") and int(item["day"]) == day.day
            and (item["year"] is None or int(item["year"]) == day.year)
            and Decimal(item["strike"].replace(",", "")) == Decimal(target["strike_usdt"]),
            "Original question title date or strike differs from the bound roster")
    paragraph = PARAGRAPH.split(text[field.end():], maxsplit=1)
    require(len(paragraph) == 2 and paragraph[0].strip(), "Could not separate the operative rule from other ancillary fields")
    original = paragraph[0]
    normalized = " ".join(original.split())
    initializer = re.search(r"(?:,|\s)initializer\s*:\s*(?:0x)?([0-9a-fA-F]{40})\s*$", text)
    if initializer is not None:
        require("0x" + initializer[1].lower() == author, "Indexed creator disagrees with ancillary initializer")
    posted = datetime.fromisoformat(target["block_time_utc"])
    request_time = datetime.fromtimestamp(request_timestamp, UTC)
    cutoff = datetime.fromisoformat(target["cutoff_utc"])
    require(request_time <= posted < cutoff, "Original oracle timestamps do not establish pre-cutoff initialization")
    clause_hash = digest(normalized.encode())
    return {"ancillary_sha256": digest(ancillary), "ancillary_bytes": len(ancillary),
            "question_id_recomputed": True, "original_question_title": title, "original_operative_clause": original,
            "original_operative_clause_sha256": digest(original.encode()), "normalized_operative_clause_sha256": clause_hash,
            "normalized_operative_clause_matches_65": clause_hash == expected_clause_hash,
            "original_rule_creator_address": author, "initializer_suffix_matches_indexed_address": initializer is not None,
            "oracle_request_timestamp_utc": request_time.isoformat(), "canonical_block_posted_utc": posted.isoformat(),
            "posting_before_diagnostic_cutoff": True, "exact_binance_candle_open_key_selected": None,
            "historical_public_observation_verified": False}


def oracle_projection(log, target, topic, receipt_index, keccak, rule):
    topics = log["topics"]
    require(len(topics) == 4 and topics[:2] == [topic, target["question_id"]]
            and all(HEX_32.fullmatch(value) for value in topics) and topics[3][2:26] == "0" * 24
            and log["address"].lower() == target["oracle"] and log.get("removed") is False
            and log["transactionHash"].lower() == target["transaction_hash"] and log["blockHash"].lower() == target["block_hash"]
            and int(log["blockNumber"], 16) == target["block_number"] and log["transactionIndex"] == receipt_index,
            "QuestionInitialized topic or canonical receipt identity differs")
    payload = hex_bytes(log["data"])
    offset = int.from_bytes(payload[:32], "big")
    require(offset == 128 and len(payload) >= 160, "Invalid original ancillary data ABI offset")
    length = int.from_bytes(payload[offset:offset + 32], "big")
    start, padded = offset + 32, ((length + 31) // 32) * 32
    require(0 < length <= 16000 and len(payload) == start + padded
            and not any(payload[start + length:]), "Invalid ancillary byte length or padding")
    ancillary = payload[start:start + length]
    creator = "0x" + topics[3][-40:]
    return {**parse_original(ancillary, target, creator, int(topics[2], 16), keccak, rule),
            "initialization_log_index": int(log["logIndex"], 16)}


def from_reference(target, reference, keccak, rule):
    ancillary = hex_bytes(reference["ancillary_data_hex"])
    require(reference["question_hash_verified"] and reference["ancillary_text"].encode("utf-8") == ancillary
            and all(reference[key] == target[key] for key in ("transaction_hash", "block_hash", "oracle", "question_id")),
            "Retained 98 ancillary bytes and exact question coordinate do not match")
    return {**parse_original(ancillary, target, reference["creator"], reference["request_timestamp"], keccak, rule),
            "initialization_log_index": reference["log_index"]}


def batch_projection(transactions, known, reference, rule, keccak, attempts):
    topic = "0x" + keccak(SIGNATURE).hex()
    ordered = sorted(transactions)
    calls = [{"jsonrpc": "2.0", "id": 0, "method": "eth_chainId", "params": []}]
    calls.extend({"jsonrpc": "2.0", "id": index, "method": "eth_getTransactionReceipt", "params": [tx]}
                 for index, tx in enumerate(ordered, start=1))
    values = PRIMARY["request"](calls, attempts)
    require(values.get(0) is not None and int(values[0], 16) == 137
            and set(values) <= set(range(9)), "Receipt provider chain or batch scope differs")
    results, anchor_reconfirmed = [], False
    for index, tx in enumerate(ordered, start=1):
        targets = transactions[tx]
        receipt = values.get(index)
        permits = {target["question_id"] for target in targets}
        try:
            require(receipt is not None and receipt["transactionHash"].lower() == tx and receipt["status"] == "0x1"
                    and receipt["blockHash"].lower() == targets[0]["block_hash"]
                    and int(receipt["blockNumber"], 16) == targets[0]["block_number"]
                    and isinstance(receipt["logs"], list), "Missing or mismatched canonical initialization receipt")
        except (KeyError, TypeError, AttributeError, ValueError):
            results.extend({**row, "status": "canonical_initialization_receipt_unverified"} for row in targets)
            continue
        selected = defaultdict(list)
        for log in receipt["logs"]:
            topics = log.get("topics", [])
            if (log["address"].lower() == targets[0]["oracle"] and len(topics) >= 2
                    and topics[0] == topic and topics[1] in permits):
                selected[topics[1]].append(log)
        for target in targets:
            entries = selected[target["question_id"]]
            if len(entries) != 1:
                results.append({**target, "status": "exact_initialization_event_missing_or_ambiguous",
                                "matching_events": len(entries)})
                continue
            try:
                projected = oracle_projection(entries[0], target, topic, receipt["transactionIndex"], keccak, rule)
                source = "exact_new_initialization_receipt_projection"
                if target["question_id"] == known["question_id"]:
                    require(projected == reference, "Previously authenticated 98 row differs in re-observed receipt")
                    projected, source = reference, "retained_98_projection_reconfirmed"
                    anchor_reconfirmed = True
                results.append({**target, **projected, "projection_source": source,
                                "status": ("exact_rule_fingerprint_match" if projected["normalized_operative_clause_matches_65"]
                                           else "original_rule_fingerprint_differs")})
            except (ValueError, KeyError, TypeError, OverflowError, UnicodeError) as error:
                results.append({**target, "status": "exact_initialization_projection_unverified", "reason": str(error)})
    return results, anchor_reconfirmed


def artificial_checks(anchor, reference, keccak, rule):
    raw_clause = reference["original_operative_clause"]
    build = lambda sep, clause: f"q: title: {reference['original_question_title']}{sep}description: {clause}\n\nSource paragraph.".encode()
    def parse(value):
        selected = {**anchor, "question_id": "0x" + keccak(value).hex()}
        return parse_original(value, selected, reference["original_rule_creator_address"],
                              int(datetime.fromisoformat(reference["oracle_request_timestamp_utc"]).timestamp()), keccak, rule)
    canonical_fixture = parse(build(", ", raw_clause))
    normalized_fixture = parse(build("\n", " ".join(raw_clause.split()).replace(" closing ", "  closing \t", 1)))
    changed_fixture = parse(build(", ", raw_clause.replace("higher than", "at least", 1)))
    result = {"original_anchor_rule_sha_matches_65": canonical_fixture["normalized_operative_clause_matches_65"],
              "separator_and_whitespace_change_preserves_normalized_rule": normalized_fixture["normalized_operative_clause_matches_65"],
              "whitespace_changes_exact_rule_hash": normalized_fixture["original_operative_clause_sha256"]
              != canonical_fixture["original_operative_clause_sha256"],
              "changed_strict_comparison_differs": not changed_fixture["normalized_operative_clause_matches_65"],
              "candle_open_key_not_derived_from_noon_close": canonical_fixture["exact_binance_candle_open_key_selected"] is None}
    require(all(result.values()), "An artificial rule grammar check failed")
    return result


def execute(output):
    require(not output.exists(), f"Refusing to overwrite {output}")
    transactions, known, retained, rule, bindings = read_inputs()
    locator = PRIMARY["load_module"](PRIMARY["HELPER"], "bound_locator_97")
    codec = PRIMARY["load_module"](locator.HELPER, "bound_codec_93")
    for path, expected in {str(PRIMARY["HELPER"]): PRIMARY["PINS"][str(PRIMARY["HELPER"])],
                           str(locator.HELPER): locator.PINS[str(locator.HELPER)]}.items():
        bindings[path] = digest(Path(path).read_bytes())
        require(bindings[path] == expected, "Pinned Ethereum event codec differs")
    keccak = codec.keccak256
    retained_projection = from_reference(known, retained, keccak, rule)
    artificial = artificial_checks(known, retained_projection, keccak, rule)
    output.mkdir(parents=True, exist_ok=False)
    plan = {"transaction_targets": transactions, "reference_question_id": known["question_id"],
            "reference_from_pinned_98_projection": True, "official_roster_fingerprint": rule,
            "maximum_batch_requests": 1, "maximum_selected_receipts": 8, "retries": 0}
    (output / "capture_scope.json").write_bytes(canonical(plan))
    attempts, failure, reconfirmed = [], None, False
    try:
        rows, reconfirmed = batch_projection(transactions, known, retained_projection, rule, keccak, attempts)
    except (KeyError, TypeError, ValueError, AttributeError, subprocess.SubprocessError) as error:
        failure = str(error)
        rows = [{**row, "status": "new_receipt_capture_unavailable"} for group in transactions.values() for row in group]
    if not reconfirmed:
        rows = [{**known, **retained_projection, "status": "retained_98_rule_fingerprint_only_not_reconfirmed",
                 "projection_source": "retained_98_projection"} if row["question_id"] == known["question_id"] else row
                for row in rows]
    rows.sort(key=lambda row: (row["event_date_et"], Decimal(row["strike_usdt"])))
    require(len(rows) == 44 and len({row["condition_id"] for row in rows}) == 44, "Projection does not preserve the 44 held development coordinates")
    data = {"oracle_rule_clause_by_condition.json": rows, "artificial_checks.json": artificial}
    for name, value in data.items():
        (output / name).write_bytes(canonical(value))
    outcomes = Counter(row["status"] for row in rows)
    report = {"state": "all_development_original_rule_clauses_match" if outcomes["exact_rule_fingerprint_match"] == 44
              else "development_original_rule_clause_audit_partial_or_disagrees",
              "recorded_at_utc": datetime.now(UTC).isoformat(), "development_only": True,
              "event_dates_et": DAYS, "condition_rows": len(rows), "canonical_initialization_transactions_targeted": len(transactions),
              "exact_rule_matches_65": sum(row.get("normalized_operative_clause_matches_65", False) for row in rows),
              "distinct_retained_raw_operative_clause_hashes": sorted({row["original_operative_clause_sha256"]
                                                                        for row in rows if "original_operative_clause_sha256" in row}),
              "normalized_expected_hash": rule, "matches_by_date": {day: sum(
                  row["event_date_et"] == day and row.get("normalized_operative_clause_matches_65", False) for row in rows
              ) for day in DAYS}, "projection_status_counts": dict(outcomes), "original_98_projection_reconfirmed": reconfirmed,
              "network_attempts": attempts, "network_failure": failure, "retry_count": 0,
              "actual_candle_open_key_selected": None, "outcome_or_answer_fields_projected": False, "candle_prices_read": False,
              "models_run": 0, "orders_placed": 0, "returns_computed": False,
              "source_files_sha256": bindings, "runner_sha256": digest(Path(__file__).read_bytes()),
              "files_sha256": {path.name: digest(path.read_bytes()) for path in output.iterdir()},
              "limitations": ["Only original QuestionInitialized event fields are projected from the exact pre-cutoff known receipts. Other receipt logs and ancillary fields are not retained.",
                              "On-chain block inclusion and an indexed oracle request timestamp do not prove historical consumer receipt or available trading information.",
                              "Whitespace-normalized comparison reproduces 65's first-paragraph hash. Exact raw clause and full native ancillary hashes are recorded separately.",
                              "The rule phrases the Binance one-minute candle by its closing time. No Binance opening key, verdict or subsequent updates are inferred."]}
    (output / "completion.json").write_bytes(canonical(report))
    print(f"{report['exact_rule_matches_65']}/44 original rule clauses match; {len(attempts)} bounded request; 98 corroborated {reconfirmed}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    execute(parser.parse_args().output)
