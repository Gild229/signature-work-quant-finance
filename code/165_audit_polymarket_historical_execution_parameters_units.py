from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PRIOR = HERE / "123_audit_polymarket_historical_execution_parameters.py"
BASE = runpy.run_path(str(PRIOR))
ROOT = BASE["ROOT"]
OUTPUT = ROOT / "polymarket_nov21_24_execution_parameter_units_20261126"
GAMMA_SOURCE = "https://docs.polymarket.com/market-data/market-details#trading-constraints"
CLOB_SOURCE = "https://docs.polymarket.com/trading/place-orders#place-a-limit-order"
LEGACY_MINIMUM = "minimum_order_size_shares_reported"
LEGACY_LEVEL_COUNT = "displayed_levels_with_quantity_below_current_reported_minimum"
LEGACY_AGGREGATE = "displayed_levels_below_current_reported_minimum"


def current_minimum(metadata, gamma_minimum):
    if metadata[LEGACY_MINIMUM] != gamma_minimum or metadata["historical_parameter_record"]:
        raise ValueError("The legacy point and its retained Gamma minimum differ in value or provenance")
    return {**{key: value for key, value in metadata.items() if key != LEGACY_MINIMUM},
            "minimum_order_size_reported": {"field": "orderMinSize", "raw_value": gamma_minimum,
                                            "documented_unit": "USDC_notional_per_order",
                                            "field_documentation": GAMMA_SOURCE,
                                            "equivalent_to_clob_book_share_minimum_verified": False}}


def without_share_minimum_comparison(quote):
    corrected = {}
    diagnostics = quote["native_level_diagnostics"]
    if set(diagnostics) != set(BASE["SIDES"]):
        raise ValueError("Expected both native ladder tokens")
    for token, data in diagnostics.items():
        if not {"bids", "asks"} <= data.keys():
            raise ValueError("Expected both sides of the displayed ladder")
        corrected[token] = dict(data)
        for side in ("bids", "asks"):
            old = data[side]
            if LEGACY_LEVEL_COUNT not in old:
                raise ValueError("Expected an uncorrected legacy unit diagnostic")
            corrected[token][side] = {key: value for key, value in old.items() if key != LEGACY_LEVEL_COUNT}
    return {**quote, "native_level_diagnostics": corrected}


def require_admission_unchanged(before, after):
    unchanged = ("historical_parameters", "status", "missing_historical_minimum", "missing_active_tick",
                 "missing_historical_fee", "missing_historical_rounding", "quote_parameters_admitted_for_execution")
    if (any(before[key] != after[key] for key in unchanged)
            or set(after["historical_parameters"]) != set(BASE["PARAMS"])
            or any(value is not None for value in after["historical_parameters"].values())
            or after["quote_parameters_admitted_for_execution"] is not False):
        raise ValueError("This correction cannot change or admit a historical execution parameter")


def evaluate():
    bindings = {}
    legacy = BASE["OUTPUT"]
    report, conditions = BASE["sealed"](legacy, "condition_parameter_status.json", bindings)
    _, quotes = BASE["sealed"](legacy, "paired_quote_parameter_admission.jsonl", bindings)
    _, points = BASE["sealed"](legacy, "observed_parameter_points.json", bindings)
    _, events = BASE["sealed"](BASE["STATIC"], "event_rosters.json", bindings)
    BASE["checked_runner"](report, PRIOR.name, bindings)
    gamma_conditions = [(event["event_date_et"], row, event)
                        for event in events if event["event_date_et"] in BASE["DAYS"] for row in event["contracts"]]
    markets = BASE["keyed"](gamma_conditions, lambda entry: (entry[0], entry[1]["condition_id"]))
    if (markets.keys() != BASE["keyed"](conditions, BASE["condition_key"]).keys()
            or len(conditions) != report["conditions"]
            or len(quotes) != report["paired_archive_quote_coordinates"]
            or report["quote_coordinates_with_admissible_execution_parameters"] != 0):
        raise ValueError("Legacy evidence coverage or historical admission changed")
    conditions_new = []
    for row in conditions:
        _, market, event = markets[BASE["condition_key"](row)]
        metadata = row["current_metadata_only"]
        if (event["identity_source"] != metadata["source"]
                or BASE["utc"](event["observed_at_utc"]) != BASE["utc"](metadata["observation_utc"])
                or any(row[field] != market[field] for field in ("yes_asset_id", "no_asset_id", "strike_usdt"))):
            raise ValueError("Gamma metadata does not match the original date, condition and token identity")
        corrected = {**row, "current_metadata_only": current_minimum(metadata, market["observed_current_min_order"])}
        require_admission_unchanged(row, corrected)
        conditions_new.append(corrected)
    quotes_new = [without_share_minimum_comparison(row) for row in quotes]
    for before, after in zip(quotes, quotes_new, strict=True):
        require_admission_unchanged(before, after)
    return conditions_new, quotes_new, points, report, bindings


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    conditions, quotes, _, before, bindings = evaluate()
    legacy = BASE["OUTPUT"]
    with TemporaryDirectory(dir=ROOT) as stage:
        directory = Path(stage) / OUTPUT.name
        directory.mkdir()
        hashes = {}
        for name, rows in (("condition_parameter_status.json", conditions),
                           ("paired_quote_parameter_admission.jsonl", quotes)):
            body = ("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows) if name.endswith(".jsonl")
                    else json.dumps(rows, indent=2, sort_keys=True) + "\n").encode()
            (directory / name).write_bytes(body)
            hashes[name] = BASE["sha"](body)
        inherited = {key: value for key, value in before.items() if key.startswith("quote_coordinates_with_")}
        report = {"status": "legacy_gamma_minimum_unit_corrected_no_eligible_historical_quote",
                  "recorded_at_utc": datetime.now(UTC).isoformat(), "conditions": len(conditions),
                  "paired_archive_quote_coordinates": len(quotes), **inherited, "historical_admissions_changed": 0,
                  "removed_level_comparison_field": LEGACY_LEVEL_COUNT,
                  "removed_aggregate_comparison_field": LEGACY_AGGREGATE,
                  "legacy_completion_receipt": str(legacy / "completion.json"),
                  "unchanged_observed_parameter_points": str(legacy / "observed_parameter_points.json"),
                  "gamma_unit_source": GAMMA_SOURCE, "clob_share_unit_source": CLOB_SOURCE,
                  "quote_or_minimum_quantity_comparisons_recomputed": False, "network_requests": 0,
                  "net_returns_computed": False, "model_calls": 0, "orders_simulated": 0,
                  "settlement_outcomes_read": False, "runner_sha256": BASE["sha"](Path(__file__).read_bytes()),
                  "input_files_sha256": bindings, "files_sha256": hashes,
                  "limits": ["The raw Gamma minimum is a later market lookup of orderMinSize.",
                             "The Gamma guide describes it in USDC notional and Place Orders describes native "
                             "CLOB book min_order_size in shares. Equivalent values and historical applicability "
                             "were not established.",
                             "Display level quantity is not a submitted order's quantity or cash amount."]}
        (directory / "completion.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        directory.rename(OUTPUT)
    print(f"conditions={len(conditions)} quotes={len(quotes)} historical_admissions_changed=0")


if __name__ == "__main__":
    main()
