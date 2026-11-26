import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess


HERE = Path(__file__).resolve().parent
HELPER_PATH = HERE / "93_verify_polymarket_settlement_rule_locator.py"
CHAIN_PATH = HERE / "97_check_polymarket_condition_preparation_locator.py"
HELPER = runpy.run_path(str(HELPER_PATH))
CHAIN = runpy.run_path(str(CHAIN_PATH))
ROOT = CHAIN["ROOT"]
OUTPUT = ROOT / "polymarket_ctf_position_slot_bindings_20261126"
ROSTER = ROOT / "polymarket_post_fee_threshold_identity_20261126"
ANCHOR = ROOT / "polymarket_condition_preparation_locator_20261126"
P = 21888242871839275222246405745257275088696311157297823662689037894645226208583
CTF = CHAIN["CTF"]
COLLATERALS = {"USDC.e": "0x2791bca1f2de4661ed88a30c99a7a9449aa84174",
               "pUSD": "0xc011a7e12a19f7b1f670d46f03b03f3342e82dfb"}
SOURCE_HELPER = "https://raw.githubusercontent.com/Polymarket/conditional-tokens-contracts/a927b5a52cf9ace712bf1b5fe1d92bf76399e692/contracts/CTHelpers.sol"
KECCAK = HELPER["keccak256"]


def hash_bytes(raw):
    return sha256(raw).hexdigest()


def bound(directory, filename, bindings):
    receipt, path = directory / "completion.json", directory / filename
    receipt_data, data = receipt.read_bytes(), path.read_bytes()
    if json.loads(receipt_data)["files_sha256"][filename] != hash_bytes(data):
        raise ValueError("Retained source evidence does not match its receipt")
    bindings.update({str(receipt): hash_bytes(receipt_data), str(path): hash_bytes(data)})
    return json.loads(data)


def sized_hex(value, width):
    if not isinstance(value, str) or re.fullmatch(f"0x[0-9a-fA-F]{{{2 * width}}}", value) is None:
        raise ValueError(f"Expected a {width}-byte hexadecimal field")
    return bytes.fromhex(value[2:])


def collection_id_at_root(condition, index_set):
    if type(index_set) is not int or index_set not in {1, 2}:
        raise ValueError("Only singleton indexes for root binary CTF positions are supported")
    x = int.from_bytes(KECCAK(sized_hex(condition, 32) + index_set.to_bytes(32, "big")), "big")
    parity = x >> 255
    while True:
        x = (x + 1) % P
        square = (pow(x, 3, P) + 3) % P
        y = pow(square, (P + 1) // 4, P)
        if pow(y, 2, P) == square:
            break
    if parity != y % 2:
        y = P - y
    return (x ^ ((y % 2) << 254)).to_bytes(32, "big")


def position_id(collateral, collection):
    if len(collection) != 32:
        raise ValueError("Expected a 32-byte collection identity")
    return str(int.from_bytes(KECCAK(sized_hex(collateral, 20) + collection), "big"))


def identities(events):
    rows = []
    for event in events:
        if event["rule_status"] != "exact_later_rule":
            raise ValueError("Unexpected market rule family in the retained roster")
        for market in event["contracts"]:
            condition = market["condition_id"]
            expected = (market["yes_asset_id"], market["no_asset_id"])
            if len(set(expected)) != 2 or any(not token.isdecimal() or not 0 < int(token) < 2**256 for token in expected):
                raise ValueError("Unexpected token IDs in the bound roster")
            collections = tuple(collection_id_at_root(condition, mask) for mask in (1, 2))
            candidates = {name: tuple(position_id(address, collection) for collection in collections)
                          for name, address in COLLATERALS.items()}
            mappings = [(name, index) for name, pair in candidates.items() for index in (0, 1)
                        if expected == (pair[index], pair[1 - index])]
            result = {"event_date_et": event["event_date_et"], "condition_id": condition,
                      "strike_usdt": market["strike_usdt"], "candidate_names_checked": list(COLLATERALS),
                      "checked_position_ids_in_slot_order": candidates, "yes_asset_id": expected[0],
                      "no_asset_id": expected[1], "collection_ids_in_slot_order": ["0x" + c.hex() for c in collections]}
            if len(mappings) == 1:
                base, yes_slot = mappings[0]
                result.update(status="unique_root_ctf_position_id_match", collateral_symbol=base,
                              collateral_address=COLLATERALS[base], yes_payout_slot_index=yes_slot,
                              no_payout_slot_index=1 - yes_slot)
            else:
                result["status"] = "binding_not_unique_or_missing"
            rows.append(result)
    if (len({row["condition_id"] for row in rows}) != len(rows)
            or len({row[key] for row in rows for key in ("yes_asset_id", "no_asset_id")}) != 2 * len(rows)):
        raise ValueError("The retrospective roster repeats condition or token identities")
    return rows


def pure_view_plan(anchor, chosen):
    header = anchor["header_projection"][1]
    condition = sized_hex(chosen["condition_id"], 32)
    selectors = [KECCAK(signature)[:4] for signature in (b"getCollectionId(bytes32,bytes32,uint256)",
                                                       b"getPositionId(address,bytes32)")]
    collateral = sized_hex(chosen["collateral_address"], 20)
    batches = [{"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber", "params": [header["number"], False]}]
    expected = {}
    for slot, collection_hex in enumerate(chosen["collection_ids_in_slot_order"]):
        pos = chosen["checked_position_ids_in_slot_order"][chosen["collateral_symbol"]][slot]
        inputs = [selectors[0] + bytes(32) + condition + (slot + 1).to_bytes(32, "big"),
                  selectors[1] + bytes(12) + collateral + sized_hex(collection_hex, 32)]
        for data, result in zip(inputs, (collection_hex, "0x" + int(pos).to_bytes(32, "big").hex()), strict=True):
            origin = len(batches) + 1
            batches.append({"jsonrpc": "2.0", "id": origin, "method": "eth_call",
                            "params": [{"to": CTF, "data": "0x" + data.hex()}, header["number"]]})
            expected[origin] = result
    return header, batches, expected


def verify_pure_contract_views(anchor, chosen):
    header, batches, expected = pure_view_plan(anchor, chosen)
    attempts = []
    try:
        received = CHAIN["request"](CHAIN["RPC"], batches, attempts)
        replies = {row["id"]: row["result"] for row in received}
        returned = replies.pop(1)
        if any(returned[field] != header[field] for field in ("hash", "number", "timestamp")):
            raise ValueError("The RPC batch did not reproduce the pinned historical header")
        values = {key: "0x" + sized_hex(value, 32).hex() for key, value in replies.items()}
        if values != expected:
            raise ValueError("The public CTF views differ from the local derivation")
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        return {"status": "bounded_public_view_not_verified", "reason": str(exc), "requests": attempts,
                "condition_id": chosen["condition_id"], "retained_header": header}
    return {"status": "four_pure_ctf_identity_views_verified", "requests": attempts, "condition_id": chosen["condition_id"],
            "retained_header": header, "verified_view_results": values}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seal-existing", action="store_true")
    args = parser.parse_args()
    if OUTPUT.exists() and (not args.seal_existing or (OUTPUT / "completion.json").exists()):
        raise FileExistsError(OUTPUT)
    bindings = {}
    helper_path = ROOT / "polymarket_later_settlement_rule_locator_20261126" / "completion.json"
    if json.loads(helper_path.read_text())["runner_sha256"] != hash_bytes(HELPER_PATH.read_bytes()):
        raise ValueError("Pinned Keccak helper changed")
    anchor = bound(ANCHOR, "bounded_lookup.json", bindings)
    roster = bound(ROSTER, "event_rosters.json", bindings)
    bindings[str(helper_path)] = hash_bytes(helper_path.read_bytes())
    HELPER["fixture_checks"]()
    rows = identities(roster)
    matched = [row for row in rows if row["status"] == "unique_root_ctf_position_id_match"]
    chosen, = (row for row in matched if row["condition_id"] == anchor["condition_id"])
    table, check = (OUTPUT / name for name in ("position_slot_bindings.json", "pure_ctf_view_check.json"))
    table_bytes = (json.dumps(rows, indent=2, sort_keys=True) + "\n").encode()
    if args.seal_existing:
        anchored = json.loads(check.read_bytes())
        header, request, expected = pure_view_plan(anchor, chosen)
        capture, = anchored["requests"]
        if (table.read_bytes() != table_bytes or anchored["retained_header"] != header
                or anchored["condition_id"] != chosen["condition_id"] or capture["request_json"] != request
                or capture["url"] != CHAIN["RPC"] or capture["retry_count"] != 0
                or anchored["status"] != "four_pure_ctf_identity_views_verified"
                or capture["http_status"] != "200"
                or anchored["verified_view_results"] != {str(key): value for key, value in expected.items()}):
            raise ValueError("Previously staged identity evidence does not reproduce the exact validated capture")
    else:
        anchored = verify_pure_contract_views(anchor, chosen)
        OUTPUT.mkdir()
        table.write_bytes(table_bytes)
        check.write_text(json.dumps(anchored, indent=2, sort_keys=True) + "\n")
    receipt = {"status": "exact_position_slot_reconciliation_completed", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "roster_conditions": len(rows), "exact_both_token_matches": len(matched),
               "counts_by_collateral": dict(Counter(row["collateral_symbol"] for row in matched)),
               "yes_slot_index_counts": dict(Counter(row["yes_payout_slot_index"] for row in matched)),
               "anchored_public_view_check_status": anchored["status"], "wallet_redemptions_read": False,
               "settlement_outcomes_read": False, "model_calls": 0, "orders_sent": 0,
               "input_files_sha256": bindings, "files_sha256": {path.name: hash_bytes(path.read_bytes()) for path in (table, check)},
               "runner_sha256": hash_bytes(Path(__file__).read_bytes()),
               "dependency_sha256": {str(path): hash_bytes(path.read_bytes()) for path in (HELPER_PATH, CHAIN_PATH)},
               "sources": [SOURCE_HELPER, "https://docs.polymarket.com/resources/contracts",
                           "https://github.com/Polymarket/ctf-exchange-v2",
                           "https://help.circle.com/support/en/end-of-life-for-bridged-usdc-on-polygon-pos-in-circle-mint?id=support_article_view&sysparm_article=KB0010647"],
               "limits": "Identifier proof for exact zero-parent binary positions under two collateral candidates. No oracle, settlement vector, redemption or cash account funds are inferred."}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    print(f"positions_bound={len(matched)}/{len(rows)} public_view={anchored['status']}", flush=True)


if __name__ == "__main__":
    main()
