import argparse
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode
from zoneinfo import ZoneInfo


ENDPOINT = "https://data-api.binance.vision/api/v3/klines"
DATES = tuple(date(2026, 11, 20) + timedelta(days=i) for i in range(6))
NY = ZoneInfo("America/New_York")
DEFAULT_OUTPUT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009/polymarket_later_binance_candle_clock_20261126"
STRING = rb'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
INTEGER = rb"(?:0|[1-9][0-9]*)"
FIELDS = [rb"(?P<opened>" + INTEGER + rb")"] + [STRING] * 5 + [rb"(?P<closed>" + INTEGER + rb")", STRING, INTEGER] + [STRING] * 3
ROW = re.compile(rb"\[\s*" + rb"\s*,\s*".join(FIELDS) + rb"\s*\]")


def digest(data):
    return sha256(data).hexdigest()


def utc_now():
    return datetime.now(UTC).isoformat()


def encoded(value):
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()


def clock_plan(day):
    noon = datetime.combine(day, time(12), NY).astimezone(UTC)
    reference = int(noon.timestamp()) * 1000
    return {"date": day.isoformat(), "noon_et": noon.astimezone(NY).isoformat(),
            "noon_utc": noon.isoformat(), "reference_ms": reference,
            "candidate_open_ms": [reference - 60000, reference],
            "expected_candidate_close_ms": [reference - 1, reference + 59999]}


def project_clock_fields(payload):
    body = payload.strip()
    if not body.startswith(b"[") or not body.endswith(b"]"):
        raise ValueError("Expected top-level kline array")
    position = 1
    rows = []
    while True:
        while position < len(body) and body[position:position + 1] in b" \t\n\r":
            position += 1
        if position == len(body) - 1:
            break
        match = ROW.match(body, position)
        if match is None or len(rows) >= 2:
            raise ValueError("Unexpected kline row schema or more than two rows")
        rows.append({"open_time_ms": int(match.group("opened")), "close_time_ms": int(match.group("closed"))})
        position = match.end()
        while position < len(body) and body[position:position + 1] in b" \t\n\r":
            position += 1
        if position == len(body) - 1:
            break
        if body[position:position + 1] != b",":
            raise ValueError("Unexpected kline array separator")
        position += 1
        if not body[position:].strip().startswith(b"["):
            raise ValueError("Trailing kline array separator")
    return rows


def validate_clock_rows(rows, plan):
    if len(rows) != 2:
        raise ValueError("Exactly two candidate klines were required")
    if [row["open_time_ms"] for row in rows] != plan["candidate_open_ms"]:
        raise ValueError("Returned opening keys differ from the two requested candidates")
    if [row["close_time_ms"] for row in rows] != plan["expected_candidate_close_ms"]:
        raise ValueError("Returned closing keys differ from expected one-minute intervals")
    output = []
    for index, row in enumerate(rows):
        opened = datetime.fromtimestamp(row["open_time_ms"] / 1000, UTC)
        closed = datetime.fromtimestamp(row["close_time_ms"] / 1000, UTC)
        boundary = datetime.fromtimestamp((row["close_time_ms"] + 1) / 1000, UTC)
        output.append({**row, "date": plan["date"],
                       "candidate": "minute_ending_at_noon_boundary" if index == 0 else "minute_opening_at_noon",
                       "open_time_utc": opened.isoformat(timespec="milliseconds"),
                       "close_time_utc_inclusive_ms": closed.isoformat(timespec="milliseconds"),
                       "interval_end_exclusive_utc": boundary.isoformat(timespec="milliseconds"),
                       "open_time_et": opened.astimezone(NY).isoformat(timespec="milliseconds"),
                       "close_time_et_inclusive_ms": closed.astimezone(NY).isoformat(timespec="milliseconds"),
                       "polymarket_operational_selection_authenticated": False,
                       "historical_publication_or_receipt_time_authenticated": False})
    return output


def check_artificial_cases():
    plan = clock_plan(DATES[0])
    fake = [[plan["candidate_open_ms"][i], "unused", "unused", "unused", "unused", "unused",
             plan["expected_candidate_close_ms"][i], "unused", 0, "unused", "unused", "unused"] for i in range(2)]
    sample = json.dumps(fake).encode()
    rows = project_clock_fields(sample)
    checks = [{"name": "only_two_clock_fields_are_materialized", "passed": all(set(row) == {"open_time_ms", "close_time_ms"} for row in rows)},
              {"name": "two_candidates_preserve_distinct_intervals", "passed": len(validate_clock_rows(rows, plan)) == 2},
              {"name": "november_dates_map_noon_et_to_1700_utc", "passed": all(clock_plan(day)["noon_utc"].endswith("T17:00:00+00:00") for day in DATES)},
              {"name": "timezone_handles_dst_boundary", "passed": clock_plan(date(2026, 10, 31))["noon_utc"].endswith("T16:00:00+00:00") and clock_plan(date(2026, 11, 1))["noon_utc"].endswith("T17:00:00+00:00")}]
    for name, bad in [("unexpected_column_rejected", json.dumps([fake[0] + ["extra"], fake[1]]).encode()),
                      ("extra_row_rejected", json.dumps(fake + [fake[1]]).encode()),
                      ("trailing_separator_rejected", sample[:-1] + b",]")]:
        try:
            project_clock_fields(bad)
        except ValueError:
            checks.append({"name": name, "passed": True})
        else:
            checks.append({"name": name, "passed": False})
    changed = [dict(row) for row in rows]
    changed[0]["close_time_ms"] += 1
    try:
        validate_clock_rows(changed, plan)
    except ValueError:
        checks.append({"name": "one_millisecond_boundary_error_rejected", "passed": True})
    else:
        checks.append({"name": "one_millisecond_boundary_error_rejected", "passed": False})
    if not all(check["passed"] for check in checks):
        raise ValueError("Artificial clock checks failed")
    return checks


def request_pair(plan):
    query = {"symbol": "BTCUSDT", "interval": "1m", "startTime": plan["candidate_open_ms"][0],
             "endTime": plan["expected_candidate_close_ms"][1], "timeZone": "0", "limit": 2}
    url = ENDPOINT + "?" + urlencode(query)
    started = utc_now()
    result = subprocess.run(["curl", "--silent", "--show-error", "--max-time", "20", "--connect-timeout", "8",
                             "--max-filesize", "16384", "--retry", "0", "--proto", "=https", "--dump-header", "/dev/stderr", url],
                            capture_output=True, check=False)
    headers = {}
    for line in result.stderr.decode("iso-8859-1").splitlines():
        if line.startswith("HTTP/"):
            headers = {"status": int(line.split()[1])}
        elif ":" in line:
            key, value = line.split(":", 1)
            if key.lower() in {"date", "content-type", "content-length", "retry-after", "x-mbx-used-weight-1m"}:
                headers[key.lower()] = value.strip()
    receipt = {"date": plan["date"], "url": url, "request_started_utc": started, "request_finished_utc": utc_now(),
               "query": query, "curl_returncode": result.returncode, "headers": headers,
               "transport_body_bytes": len(result.stdout), "transport_body_sha256": digest(result.stdout),
               "raw_body_saved": False, "only_response_columns_materialized": [0, 6]}
    if result.returncode != 0 or headers.get("status") != 200:
        receipt["status"] = "unavailable_stopped_without_retry"
        receipt["failure"] = "curl transport failure" if result.returncode else "non-200 HTTP response"
        return receipt, []
    try:
        rows = validate_clock_rows(project_clock_fields(result.stdout), plan)
    except ValueError as error:
        receipt["status"] = "schema_or_clock_mismatch_stopped_without_retry"
        receipt["failure"] = str(error)
        return receipt, []
    receipt["status"] = "two_clock_rows_verified"
    return receipt, rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()
    checks = check_artificial_cases()
    if not args.run:
        print(json.dumps({"artificial_checks_passed": len(checks), "network_requests": 0}))
        return
    if args.output.exists():
        raise SystemExit("Output directory already exists; refusing overwrite or implicit repeated network audit")
    started = utc_now()
    plans, requests, rows = [clock_plan(day) for day in DATES], [], []
    blocked = False
    for plan in plans:
        if blocked:
            requests.append({"date": plan["date"], "status": "not_attempted_after_previous_failure"})
            continue
        receipt, pair = request_pair(plan)
        requests.append(receipt)
        rows.extend(pair)
        blocked = receipt["status"] != "two_clock_rows_verified"
    sources = {"reviewed_utc": started,
               "public_endpoint_authority": "https://developers.binance.com/en/docs/products/spot/faqs/market_data_only",
               "kline_schema_authority": "https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market#klinecandlestick-data",
               "facts": ["data-api.binance.vision serves public market data without authentication and supports GET /api/v3/klines.",
                         "Klines have twelve fields; field 0 is open time and field 6 is close time. Opening time identifies the kline.",
                         "The one-minute interval is supported. startTime/endTime are UTC even when timeZone is supplied.",
                         "This audit independently converts noon America/New_York to UTC and keeps both adjacent candidate keys.",
                         "The schema and observed boundary clocks do not authenticate Polymarket's operational selection or historical publication latency."],
               "raw_document_bodies_saved": False}
    args.output.mkdir(parents=True)
    artifacts = {}
    for name, value in [("clock_plans.json", plans), ("request_receipts.json", requests), ("candle_clock_rows.json", rows),
                        ("official_schema_facts.json", sources), ("artificial_checks.json", checks)]:
        data = encoded(value)
        (args.output / name).write_bytes(data)
        artifacts[name] = {"sha256": digest(data), "bytes": len(data)}
    completion = {"schema_version": 1, "started_utc": started, "completed_utc": utc_now(),
                  "status": "completed_timestamp_only" if not blocked else "partial_or_blocked_timestamp_only",
                  "scope": "Six specified dates, BTCUSDT spot, two one-minute keys around noon ET; only opening and closing timestamps projected.",
                  "script": {"path": str(Path(__file__).resolve()), "sha256": digest(Path(__file__).read_bytes())},
                  "requested_dates": len(plans), "actual_requests": sum("url" in receipt for receipt in requests),
                  "successful_dates": sum(receipt["status"] == "two_clock_rows_verified" for receipt in requests),
                  "retained_timestamp_rows": len(rows), "artificial_checks_passed": len(checks), "artifacts": artifacts,
                  "boundaries": {"raw_response_contains_unretained_market_values_in_transport_memory": True,
                                 "price_size_trade_count_values_materialized_or_saved": False,
                                 "outcomes_or_settlement_payloads_requested": False,
                                 "formal_reference_key_selected": False,
                                 "historical_publication_timing_authenticated": False,
                                 "polymarket_operational_minute_key_authenticated": False,
                                 "strategy_evaluation_performed": False},
                  "limitations": ["Receipt times reflect this later retrieval, not when a historical candle first became available.",
                                  "The literal ending-at-noon candidate ends at 11:59:59.999 ET; noon opening key ends at 12:00:59.999 ET.",
                                  "A venue clarification or independent operational provenance is still required to authenticate the Polymarket reference key.",
                                  "No policy, evaluation dates, outcome values, trading strategy or fee parameter was selected."]}
    data = encoded(completion)
    (args.output / "completion.json").write_bytes(data)
    print(json.dumps({"status": completion["status"], "actual_requests": completion["actual_requests"],
                      "successful_dates": completion["successful_dates"], "retained_timestamp_rows": len(rows),
                      "artificial_checks_passed": len(checks), "completion_sha256": digest(data)}))


if __name__ == "__main__":
    main()
