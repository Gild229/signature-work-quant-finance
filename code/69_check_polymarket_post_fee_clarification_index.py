import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from urllib.parse import urlencode


FIELDS = {"id", "marketId", "eventId", "state", "txHash", "txTimestamp", "clearBook"}
ENDPOINT = "https://gamma-api.polymarket.com/market-clarifications"
DOCS = "https://docs.polymarket.com/api-reference/markets/list-market-clarifications"


def digest(value):
    return sha256(value).hexdigest()


def project(item):
    return {key: value for key, value in item.items() if key in FIELDS}


def check_response(body, market_ids):
    rows = json.loads(body, object_hook=project)
    if type(rows) is not list:
        raise ValueError("Unexpected index response shape")
    if any(str(row.get("marketId")) not in market_ids for row in rows):
        raise ValueError("Index response contains an out-of-roster market; do not interpret it")
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--identity-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    source = args.identity_dir / "event_rosters.json"
    reference = args.identity_dir / "completion.json"
    payload = source.read_bytes()
    if digest(payload) != json.loads(reference.read_bytes())["files_sha256"][source.name]:
        raise ValueError("Condition roster differs from the completed static audit")
    market_ids = {row["market_id"]: event["event_date_et"] for event in json.loads(payload) for row in event["contracts"]}
    if len(market_ids) != 55 or any(not value.isdecimal() for value in market_ids):
        raise ValueError("Require exactly the known 55 market identities")
    if check_response(b'[{"marketId":123,"content":"fixture content"}]', {"123"}) != [{"marketId":123}]:
        raise AssertionError("Clarification content reached the index output")
    url = ENDPOINT + "?" + urlencode([("limit", 100), *(("market_id", market) for market in sorted(market_ids, key=int))])
    args.output.mkdir()
    response = subprocess.run(["curl", "-sS", "--proto", "=https", "--max-time", "12", "--max-filesize", "256000",
                               "--write-out", "\n%{http_code}", url], capture_output=True, check=False)
    body, _, status = response.stdout.rpartition(b"\n")
    status = int(status) if status.isdigit() else None
    rows, state = None, "unverified_index_response"
    if response.returncode == 0 and status == 200:
        try:
            rows = check_response(body, market_ids)
            state = "market_index_scope_checked"
        except (ValueError, TypeError, AttributeError):
            pass
    index = {"market_count": len(market_ids), "http_status": status, "projection": sorted(FIELDS), "items": rows,
             "returned_item_count": len(rows) if rows is not None else None,
             "possible_truncation": len(rows) >= 100 if rows is not None else None,
             "counts_by_event_date": dict(Counter(market_ids[str(row["marketId"])] for row in rows)) if rows is not None else None}
    record = args.output / "market_clarification_index.json"
    record.write_text(json.dumps(index, indent=2, allow_nan=False) + "\n")
    result = {"state": state, "recorded_at_utc": datetime.now(UTC).isoformat(), "runner": str(Path(__file__).resolve()),
              "runner_sha256": digest(Path(__file__).read_bytes()), "files_sha256": {record.name: digest(record.read_bytes())},
              "input_files_sha256": {str(path): digest(path.read_bytes()) for path in (source, reference)},
              "request_url": url, "source_docs": DOCS, "cursor_requests": 0, "content_fields_projected": False,
              "settlement_outcomes_read": False, "binance_candle_key_verified": False,
              "limits": "One public market-ID lookup only. Empty market-keyed results do not exclude event-level, question-level, unindexed or off-platform clarifications."}
    (args.output / "completion.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(state, status, index["returned_item_count"], flush=True)


if __name__ == "__main__":
    main()
