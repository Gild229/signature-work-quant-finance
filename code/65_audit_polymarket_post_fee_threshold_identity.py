import argparse
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from time import sleep
from zoneinfo import ZoneInfo


FIRST = date(2026, 11, 21)
DAYS = tuple(FIRST + timedelta(days=offset) for offset in range(5))
EFFECTIVE = datetime(2026, 11, 20, 23, 59, tzinfo=UTC)
RULE = "377a7fcdbfbde7f03601631b19ae532d9bc8c438876202a478458dd944fc6db5"
NY = ZoneInfo("America/New_York")
ALLOW = {"slug", "markets", "id", "conditionId", "clobTokenIds", "outcomes", "groupItemTitle", "description", "negRisk",
         "startDate", "endDate", "acceptingOrdersTimestamp", "feesEnabled", "feeSchedule", "rate", "exponent", "takerOnly",
         "rebateRate", "orderPriceMinTickSize", "orderMinSize"}


def digest(data):
    return sha256(data).hexdigest()


def allowed(obj):
    return {key: value for key, value in obj.items() if key in ALLOW}


def present_number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(number.normalize(), "f") if number.is_finite() and number >= 0 else None


def market_schedule(market):
    raw = market.get("feeSchedule")
    return {"fees_enabled": market.get("feesEnabled"), "rate": present_number(raw.get("rate")) if isinstance(raw, dict) else None,
            "exponent": present_number(raw.get("exponent")) if isinstance(raw, dict) else None,
            "taker_only": raw.get("takerOnly") if isinstance(raw, dict) else None,
            "market_level_rebate_rate": present_number(raw.get("rebateRate")) if isinstance(raw, dict) else None}


def iso_utc(stamp):
    if not isinstance(stamp, str):
        return None
    parsed = datetime.fromisoformat(stamp)
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def map_event(payload, slug, cutoff, reference):
    data = json.loads(payload, object_hook=allowed)
    if data["slug"] != slug or len(data["markets"]) != 11:
        raise ValueError("The venue did not return the expected threshold roster")
    contracts, used = [], set()
    for row in data["markets"]:
        condition = row["conditionId"]
        tokens, outcomes = json.loads(row["clobTokenIds"]), json.loads(row["outcomes"])
        text = " ".join(row["description"].partition("\n\n")[0].split())
        strike = present_number(str(row["groupItemTitle"]).replace(",", ""))
        if (not re.fullmatch(r"0x[0-9a-f]{64}", condition) or outcomes != ["Yes", "No"] or len(tokens) != 2
                or tokens[0] == tokens[1] or strike is None or Decimal(strike) <= 0
                or row.get("negRisk") is not False or digest(text.encode()) != RULE
                or not all(isinstance(token, str) and token.isdecimal() and 0 < int(token) < 2**256 for token in tokens)
                or used.intersection(tokens)):
            raise ValueError("Invalid binary threshold metadata or different operative clause")
        used.update(tokens)
        listed = iso_utc(row.get("startDate"))
        accepting = iso_utc(row.get("acceptingOrdersTimestamp"))
        planned = iso_utc(row.get("endDate"))
        contracts.append({"condition_id": condition, "yes_asset_id": tokens[0], "no_asset_id": tokens[1], "market_slug": row["slug"],
                          "market_id": str(row["id"]), "strike_usdt": strike,
                          "listing_metadata_utc": listed.isoformat() if listed else None,
                          "accepting_orders_metadata_utc": accepting.isoformat() if accepting else None,
                          "planned_end_metadata_utc": planned.isoformat() if planned else None,
                          "listing_precedes_diagnostic_cutoff": bool(listed and listed < cutoff),
                          "accepting_timestamp_precedes_diagnostic_cutoff": bool(accepting and accepting < cutoff),
                          "planned_end_matches_noon_reference": planned == reference,
                          "observed_current_fee": market_schedule(row),
                          "observed_current_min_tick": present_number(row.get("orderPriceMinTickSize")),
                          "observed_current_min_order": present_number(row.get("orderMinSize"))})
    if len({row["condition_id"] for row in contracts}) != 11 or len({row["strike_usdt"] for row in contracts}) != 11:
        raise ValueError("Duplicate condition IDs or strikes")
    return sorted(contracts, key=lambda row: Decimal(row["strike_usdt"]))


def get(url):
    response = subprocess.run(["curl", "-sS", "--proto", "=https", "--max-time", "12", "--max-filesize", "2000000",
                               "--write-out", "\n%{http_code}", url], capture_output=True, check=False)
    body, _, status = response.stdout.rpartition(b"\n")
    status = int(status) if status.isdigit() else None
    if response.returncode:
        return None, status, f"transport_exit_{response.returncode}"
    return body if status == 200 else None, status, None


def check_artificial():
    source = {"rate": 0.01, "takerOnly": True, "unapprovedFeeField": "drop"}
    encoded = json.dumps({"slug": "fixture", "outcomePrices": ["1", "0"], "feeSchedule": source})
    projected = json.loads(encoded, object_hook=allowed)
    assert projected == {"slug": "fixture", "feeSchedule": {"rate": 0.01, "takerOnly": True}}
    assert market_schedule(projected) == {"fees_enabled": None, "rate": "0.01", "exponent": None,
                                          "taker_only": True, "market_level_rebate_rate": None}
    assert market_schedule({"feeSchedule": None})["rate"] is None
    return ["only_static_and_current_fee_projection", "fee_absence_does_not_become_zero"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.evidence_root.resolve()
    archive = root / "polymarket_nov21_25_v31_manifest_20261126"
    catalog, catalog_receipt = archive / "date_coverage.jsonl", archive / "completion.json"
    incoming = catalog.read_bytes()
    if digest(incoming) != json.loads(catalog_receipt.read_bytes())["files_sha256"][catalog.name]:
        raise ValueError("Manifest inventory hash mismatch")
    reference = {item["event_date_et"]: item for item in map(json.loads, incoming.splitlines())}
    if set(reference) != {day.isoformat() for day in DAYS}:
        raise ValueError("Check the full fixed Nov21–25 diagnostic scope")
    checks = check_artificial()
    args.output.mkdir()
    output, blocked = [], False
    for day in DAYS:
        day_key = day.isoformat()
        cutoff = datetime.combine(day, time(6), NY).astimezone(UTC)
        noon = datetime.combine(day, time(12), NY).astimezone(UTC)
        if cutoff <= EFFECTIVE or iso_utc(reference[day_key]["diagnostic_cutoff_utc"]) != cutoff:
            raise ValueError("Unexpected archive time or fee epoch")
        slug = f"bitcoin-above-on-november-{day.day}-2026"
        url = "https://gamma-api.polymarket.com/events/slug/" + slug
        row = {"event_date_et": day_key, "event_slug": slug, "diagnostic_cutoff_utc": cutoff.isoformat(),
               "diagnostic_end_utc": (cutoff+timedelta(minutes=15)).isoformat(), "metadata_noon_reference_utc": noon.isoformat(),
               "noon_binance_candle_key_verified": False, "identity_source": url, "contracts": [],
               "archive_manifest_status": reference[day_key]["manifest_state"]}
        if not blocked:
            payload, status, transport = get(url)
            row.update(http_status=status, transport_status=transport, observed_at_utc=datetime.now(UTC).isoformat())
            blocked = status in (401, 403, 429)
            if payload is not None:
                try:
                    contracts = map_event(payload, slug, cutoff, noon)
                    row.update(rule_status="exact_later_rule", operative_clause_sha256=RULE, contracts=contracts,
                               static_projection_sha256=digest(json.dumps(contracts, sort_keys=True).encode()),
                               diagnostic_middle_strike_condition=contracts[5]["condition_id"])
                except (ValueError, TypeError, KeyError) as error:
                    row.update(rule_status="identity_or_rule_unverified", metadata_reason=str(error)[:350])
            else:
                row.update(rule_status="public_metadata_unavailable")
            if not blocked and day != DAYS[-1]:
                sleep(1)
        else:
            row.update(rule_status="not_attempted_after_access_limit")
        output.append(row)
        print(day_key, row["rule_status"], len(row["contracts"]), flush=True)
    contracts = [row for event in output for row in event["contracts"]]
    if len({row["condition_id"] for row in contracts}) != len(contracts) or len({row[key] for row in contracts
            for key in ("yes_asset_id", "no_asset_id")}) != 2 * len(contracts):
        raise ValueError("Duplicate cross-event identities")
    ledger = args.output / "event_rosters.json"
    ledger.write_text(json.dumps(output, indent=2, allow_nan=False) + "\n")
    receipt = {"state": "post_fee_epoch_threshold_static_evidence_audited", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "runner": str(Path(__file__).resolve()), "runner_sha256": digest(Path(__file__).read_bytes()),
               "files_sha256": {ledger.name: digest(ledger.read_bytes())},
               "input_files_sha256": {str(path): digest(path.read_bytes()) for path in (catalog, catalog_receipt)},
               "official_fee_epoch_reference_utc": EFFECTIVE.isoformat(), "operative_clause_sha256": RULE,
               "event_status_counts": dict(Counter(item["rule_status"] for item in output)), "conditions": len(contracts),
               "current_reported_fee_coefficients": dict(Counter(row["observed_current_fee"]["rate"] or "unknown" for row in contracts)),
               "current_reported_taker_only_count": sum(row["observed_current_fee"]["taker_only"] is True for row in contracts),
               "listing_precedes_cutoff_count": sum(row["listing_precedes_diagnostic_cutoff"] for row in contracts),
               "accepting_metadata_precedes_cutoff_count": sum(row["accepting_timestamp_precedes_diagnostic_cutoff"] for row in contracts),
               "planned_end_matches_noon_count": sum(row["planned_end_matches_noon_reference"] for row in contracts),
               "artificial_checks": checks, "historical_taking_fee_verified": False, "historical_market_exchange_verified": False,
               "binance_candle_key_verified": False, "formal_evaluation_cohort_selected": False,
               "settlement_label_fields_projected": False, "paid_api_calls": 0, "brokerage_orders": 0,
               "sources": ["https://docs.polymarket.com/changelog/predictions#defi-fee-and-rebate-changes",
                           "https://docs.polymarket.com/market-data/market-details#trading-fees"],
               "limits": "Fee fields are venue-reported at lookup. They do not encode the effective historical interval. Listing and planned times are metadata, not records of market operability or when labels became observable."}
    (args.output / "completion.json").write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
