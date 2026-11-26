from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy


SCHEMA = "polymarket_execution_term_admission_v1"
PURPOSES = {"historical_development", "prospective_development", "artificial_fixture"}
IDENTITY = ("condition_id", "asset_id", "exchange_route", "order_side", "time_in_force")
SOURCE_CLASSES = {
    "minimum_order": "authenticated_venue_order_constraint",
    "price_tick": "authenticated_venue_order_constraint",
    "share_lot": "authenticated_venue_order_constraint",
    "taker_fee_descriptor": "authenticated_venue_taker_fee_schedule",
    "taker_fee_arithmetic": "authenticated_venue_taker_fee_arithmetic",
}
PROOF_HASHES = ("source_evidence_sha256", "availability_evidence_sha256", "effective_interval_evidence_sha256")
SOURCE_FIELDS = (*PROOF_HASHES, "source_class", "available_at_utc", "effective_from_utc", "effective_until_utc")
RECEIPT_MAX_BYTES = 1024 * 1024
EXACT_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
FEE = runpy.run_path(str(Path(__file__).with_name("104_check_polymarket_fee_arithmetic.py")))


class Rejected(ValueError):
    def __init__(self, code, term=None):
        self.result = {"code": code, "term": term}


def require(condition, code, term=None):
    if not condition:
        raise Rejected(code, term)


def shape(value, names, code, term=None):
    require(isinstance(value, Mapping) and set(value) == set(names), code, term)


def unique_keys(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), "duplicate_receipt_json_key")
    return result


def utc(value, term=None):
    require(isinstance(value, str) and EXACT_UTC.fullmatch(value), "invalid_utc_timestamp", term)
    try:
        time = datetime.fromisoformat(value)
    except ValueError:
        raise Rejected("invalid_utc_timestamp", term) from None
    require(time.utcoffset() == timedelta(0), "invalid_utc_timestamp", term)
    return time


def identity(row):
    require(isinstance(row["condition_id"], str) and re.fullmatch(r"0x[0-9a-f]{64}", row["condition_id"])
            and isinstance(row["asset_id"], str) and re.fullmatch(r"[1-9][0-9]{0,77}", row["asset_id"])
            and int(row["asset_id"]) < 2**256, "invalid_condition_or_asset_identity")
    require(isinstance(row["exchange_route"], str) and re.fullmatch(r"[a-zA-Z0-9:_.-]{1,100}", row["exchange_route"])
            and row["order_side"] in ("buy", "sell") and row["time_in_force"] in ("GTC", "GTD", "FOK", "FAK"),
            "invalid_route_or_order_scope")
    return tuple(row[key] for key in IDENTITY)


def exact_decimal(value, term):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,18})?", value),
            "require_exact_nonnegative_decimal_spelling", term)
    return Decimal(value)


def read_value(name, entry, purpose, arrival):
    shape(entry, ("value", "source"), "invalid_term_entry", name)
    source = entry["source"]
    shape(source, SOURCE_FIELDS, "missing_source_or_time_evidence", name)
    expected = "artificial_fixture" if purpose == "artificial_fixture" else SOURCE_CLASSES[name]
    require(source["source_class"] == expected, "source_class_not_admitted_for_term", name)
    require(all(isinstance(source[key], str) and re.fullmatch(r"[0-9a-f]{64}", source[key]) for key in PROOF_HASHES),
            "missing_or_invalid_source_availability_or_interval_digest", name)
    available = utc(source["available_at_utc"], name)
    start, end = (utc(source[key], name) for key in ("effective_from_utc", "effective_until_utc"))
    require(available < arrival, "source_not_available_before_arrival", name)
    require(start <= arrival < end, "arrival_outside_authenticated_effective_interval", name)
    return entry["value"]


def quantity(values, name, units):
    value = values[name]
    shape(value, ("amount", "unit"), "missing_amount_or_unit", name)
    require(value["unit"] in units, "unsupported_or_unverified_unit", name)
    amount = exact_decimal(value["amount"], name)
    require(amount > 0, "amount_must_be_positive", name)
    return amount


def check_arithmetic(values):
    minimum = quantity(values, "minimum_order", ("shares", "pUSD_notional"))
    tick = quantity(values, "price_tick", ("pUSD_per_share",))
    lot = quantity(values, "share_lot", ("shares",))
    require(tick < 1, "price_tick_outside_binary_price_scale", "price_tick")
    descriptor, arithmetic = (values[key] for key in ("taker_fee_descriptor", "taker_fee_arithmetic"))
    shape(descriptor, ("rate", "exponent", "basis", "taker_charge_status"), "incomplete_fee_descriptor",
          "taker_fee_descriptor")
    shape(arithmetic, ("rounding", "rounding_decimal_places", "aggregation", "share_decimals", "collateral_decimals"),
          "incomplete_fee_rounding_aggregation_or_atom_precision", "taker_fee_arithmetic")
    rate = exact_decimal(descriptor["rate"], "taker_fee_descriptor")
    require(descriptor["basis"] == "shares_times_rate_times_binary_price_curvature"
            and descriptor["taker_charge_status"] == ("positive_taker_fee" if rate > 0 else "explicit_no_taker_fee"),
            "fee_basis_or_explicit_zero_not_established", "taker_fee_descriptor")
    try:
        convention = FEE["FeeConvention"](rate=rate, exponent=descriptor["exponent"], **arithmetic)
        shares = 10**convention.share_decimals if type(convention.share_decimals) is int and (
            0 <= convention.share_decimals <= 18) else 1
        collateral = 10**convention.collateral_decimals if type(convention.collateral_decimals) is int and (
            0 <= convention.collateral_decimals <= 18) else 1
        FEE["estimate_fee"]((FEE["FillAtoms"](2 * shares, collateral),), convention)
    except (ValueError, TypeError):
        raise Rejected("arithmetic_convention_not_supported", "taker_fee_arithmetic") from None
    minimum_unit = values["minimum_order"]["unit"]
    minimum_precision = shares if minimum_unit == "shares" else collateral
    require((Fraction(minimum) * minimum_precision).denominator == 1,
            "amount_not_representable_in_declared_units", "minimum_order")
    require((Fraction(lot) * shares).denominator == 1, "amount_not_representable_in_declared_units", "share_lot")
    lot_tick_cash = Fraction(lot) * Fraction(tick) * collateral
    supported_aggregate = convention.aggregation != "aggregate_vwap" or convention.exponent in (0, 1)
    return (minimum_unit == "shares" and convention.share_decimals == convention.collateral_decimals == 6
            and lot_tick_cash.denominator == 1 and supported_aggregate)


def preflight_execution_terms(request, admission_receipt_bytes=None, *, trusted_admissions=None):
    result = {"status": "unavailable_execution_terms", "receipt_bound": False, "receipt_sha256": None,
              "arithmetic_terms_eligible": False, "current_shares_ledger_compatible": False,
              "formal_execution_authorized": False, "scope": None, "terms": None, "term_evidence": None, "failures": [],
              "trust_boundary": "external_admission_seal_binding_only"}
    try:
        shape(request, (*IDENTITY, "purpose", "arrival_at_utc"), "invalid_execution_request")
        purpose = request["purpose"]
        require(purpose in tuple(PURPOSES), "invalid_execution_purpose")
        key, arrival = identity(request), utc(request["arrival_at_utc"])
        result["scope"] = dict(request)
        require(admission_receipt_bytes is not None, "admission_receipt_missing")
        require(type(admission_receipt_bytes) is bytes and 0 < len(admission_receipt_bytes) <= RECEIPT_MAX_BYTES,
                "invalid_admission_receipt_bytes")
        digest = sha256(admission_receipt_bytes).hexdigest()
        result["receipt_sha256"] = digest
        require(isinstance(trusted_admissions, Mapping) and digest in trusted_admissions,
                "independent_admission_seal_missing")
        pin = trusted_admissions[digest]
        shape(pin, ("issuer", "purpose"), "invalid_independent_admission_seal")
        require(isinstance(pin["issuer"], str) and pin["issuer"] and pin["purpose"] == purpose,
                "independent_seal_wrong_purpose_or_issuer")
        try:
            receipt = json.loads(admission_receipt_bytes, object_pairs_hook=unique_keys)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise Rejected("invalid_admission_receipt_json") from None
        shape(receipt, ("schema", "issuer", "purpose", "records"), "invalid_admission_receipt_envelope")
        require(receipt["schema"] == SCHEMA and receipt["issuer"] == pin["issuer"] and receipt["purpose"] == purpose,
                "admission_receipt_outside_trusted_issuer_or_purpose")
        result["receipt_bound"] = True
        require(isinstance(receipt["records"], list), "invalid_admission_receipt_records")
        selected = []
        for row in receipt["records"]:
            shape(row, (*IDENTITY, "terms"), "invalid_admission_record")
            if identity(row) == key:
                selected.append(row)
        require(len(selected) == 1, "exact_term_record_missing_or_ambiguous")
        terms = selected[0]["terms"]
        shape(terms, SOURCE_CLASSES, "required_execution_term_missing_or_unknown")
        values = {name: read_value(name, entry, purpose, arrival) for name, entry in terms.items()}
        amounts_compatible = check_arithmetic(values)
        compatible = amounts_compatible and request["order_side"] == "buy" and request["time_in_force"] in ("FAK", "FOK")
        result.update(status="arithmetic_terms_eligible", arithmetic_terms_eligible=True,
                      current_shares_ledger_compatible=compatible, terms=values,
                      term_evidence={name: entry["source"] for name, entry in terms.items()})
    except Rejected as rejected:
        result["failures"].append(rejected.result)
    return result


def fixture():
    request = {"condition_id": "0x" + "61" * 32, "asset_id": "17", "exchange_route": "artificial.route",
               "order_side": "buy", "time_in_force": "FAK", "purpose": "artificial_fixture",
               "arrival_at_utc": "2000-01-01T00:00:03+00:00"}
    values = {"minimum_order": {"amount": "2", "unit": "shares"}, "price_tick": {"amount": "0.01", "unit": "pUSD_per_share"},
              "share_lot": {"amount": "0.01", "unit": "shares"},
              "taker_fee_descriptor": {"rate": "0.01", "exponent": 1, "basis": "shares_times_rate_times_binary_price_curvature",
                                       "taker_charge_status": "positive_taker_fee"},
              "taker_fee_arithmetic": {"rounding": "floor", "rounding_decimal_places": 5,
                                       "aggregation": "aggregate_vwap", "share_decimals": 6, "collateral_decimals": 6}}
    proof = {"source_class": "artificial_fixture", "available_at_utc": "2000-01-01T00:00:02+00:00",
             "effective_from_utc": "2000-01-01T00:00:03+00:00", "effective_until_utc": "2000-01-01T00:01:00+00:00"}
    proof.update({name: sha256(f"artificial {name}".encode()).hexdigest() for name in PROOF_HASHES})
    terms = {name: {"value": value, "source": dict(proof)} for name, value in values.items()}
    receipt = {"schema": SCHEMA, "issuer": "artificial reviewer", "purpose": request["purpose"],
               "records": [{**{name: request[name] for name in IDENTITY}, "terms": terms}]}
    return request, receipt


def self_checks():
    request, receipt = fixture()

    def check(replacement=receipt, query=request, *, pinned=True, trust_purpose="artificial_fixture"):
        body = json.dumps(replacement, sort_keys=True).encode()
        digest = sha256(body).hexdigest()
        trust = {digest: {"issuer": receipt["issuer"], "purpose": trust_purpose}} if pinned else {}
        return preflight_execution_terms(query, body, trusted_admissions=trust)

    def mutation(term, key, value, *, part="source"):
        changed = deepcopy(receipt)
        changed["records"][0]["terms"][term][part][key] = value
        return changed

    positive = check()
    notional = check(mutation("minimum_order", "unit", "pUSD_notional", part="value"))
    fractional_principal = check(mutation("price_tick", "amount", "0.0000001", part="value"))
    unsupported_aggregate = check(mutation("taker_fee_descriptor", "exponent", 2, part="value"))
    zero = mutation("taker_fee_descriptor", "rate", "0", part="value")
    zero["records"][0]["terms"]["taker_fee_descriptor"]["value"]["taker_charge_status"] = "explicit_no_taker_fee"
    explicit_zero = check(zero)
    historical_request = {**request, "purpose": "historical_development"}
    historical_shape_fixture = deepcopy(receipt)
    historical_shape_fixture["purpose"] = historical_request["purpose"]
    for name, term in historical_shape_fixture["records"][0]["terms"].items():
        term["source"]["source_class"] = SOURCE_CLASSES[name]
    historical_shape_positive = check(historical_shape_fixture, historical_request, trust_purpose="historical_development")
    historical_wrong_source = deepcopy(historical_shape_fixture)
    historical_wrong_source["records"][0]["terms"]["minimum_order"]["source"]["source_class"] = "gamma_market_metadata"
    no_aggregate = deepcopy(receipt)
    del no_aggregate["records"][0]["terms"]["taker_fee_arithmetic"]["value"]["aggregation"]
    other_order_modes = []
    for key, value in (("order_side", "sell"), ("time_in_force", "GTC")):
        other = deepcopy(receipt)
        other["records"][0][key] = value
        other_order_modes.append(check(other, {**request, key: value}))
    missing = preflight_execution_terms(request, trusted_admissions={})
    scenarios = (
        (missing, "admission_receipt_missing"),
        (check(pinned=False), "independent_admission_seal_missing"),
        (check(query={**request, "purpose": "historical_development"}), "independent_seal_wrong_purpose_or_issuer"),
        (check(query={**request, "asset_id": "18"}), "exact_term_record_missing_or_ambiguous"),
        (check(query={**request, "condition_id": "0x" + "62" * 32}), "exact_term_record_missing_or_ambiguous"),
        (check(query={**request, "exchange_route": "elsewhere.route"}), "exact_term_record_missing_or_ambiguous"),
        (check(query={**request, "time_in_force": "FOK"}), "exact_term_record_missing_or_ambiguous"),
        (check(mutation("minimum_order", "source_class", "gamma_market_metadata")), "source_class_not_admitted_for_term"),
        (check(mutation("minimum_order", "unit", "USDC_unreconciled", part="value")), "unsupported_or_unverified_unit"),
        (check(mutation("price_tick", "source_class", "local_live_book_point")), "source_class_not_admitted_for_term"),
        (check(mutation("share_lot", "effective_until_utc", request["arrival_at_utc"])), "arrival_outside_authenticated_effective_interval"),
        (check(mutation("share_lot", "effective_from_utc", "2000-01-01T00:00:04+00:00")), "arrival_outside_authenticated_effective_interval"),
        (check(mutation("share_lot", "effective_from_utc", "2000-01-01T00:00:03.0000001+00:00")), "invalid_utc_timestamp"),
        (check(mutation("taker_fee_descriptor", "available_at_utc", request["arrival_at_utc"])), "source_not_available_before_arrival"),
        (check(mutation("taker_fee_descriptor", "available_at_utc", "2000-01-01T00:00:04+00:00")), "source_not_available_before_arrival"),
        (check(mutation("taker_fee_descriptor", "source_class", "observed_single_fee_print")), "source_class_not_admitted_for_term"),
        (check(mutation("taker_fee_descriptor", "source_class", "disabled_exchange_fee_cap")), "source_class_not_admitted_for_term"),
        (check(mutation("taker_fee_descriptor", "rate", "0", part="value")), "fee_basis_or_explicit_zero_not_established"),
        (check(mutation("taker_fee_arithmetic", "rounding", None, part="value")), "arithmetic_convention_not_supported"),
        (check(mutation("taker_fee_arithmetic", "effective_interval_evidence_sha256", None)), "missing_or_invalid_source_availability_or_interval_digest"),
        (check(no_aggregate), "incomplete_fee_rounding_aggregation_or_atom_precision"),
        (check(historical_wrong_source, historical_request, trust_purpose="historical_development"),
         "source_class_not_admitted_for_term"),
    )
    if not (positive["arithmetic_terms_eligible"] and positive["current_shares_ledger_compatible"]
            and not positive["formal_execution_authorized"] and notional["arithmetic_terms_eligible"]
            and not notional["current_shares_ledger_compatible"] and explicit_zero["arithmetic_terms_eligible"]
            and all(result["arithmetic_terms_eligible"] and not result["current_shares_ledger_compatible"]
                    for result in (fractional_principal, unsupported_aggregate, *other_order_modes))
            and historical_shape_positive["arithmetic_terms_eligible"]
            and not historical_shape_positive["formal_execution_authorized"]):
        raise AssertionError("Explicit artificial terms do not admit the expected arithmetic only")
    for result, code in scenarios:
        if (result["failures"][0]["code"] != code or result["arithmetic_terms_eligible"]
                or result["formal_execution_authorized"] or result["terms"] is not None):
            raise AssertionError(f"Unsupported admission was accepted: {code}")
    return {"artificial_positive_cases": 6 + len(other_order_modes), "artificial_rejection_cases": len(scenarios),
            "formal_execution_authorized": False, "market_reads_or_runs": 0}


if __name__ == "__main__":
    print(json.dumps(self_checks(), sort_keys=True))
