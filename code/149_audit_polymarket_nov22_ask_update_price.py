from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.compute as pc


HERE = Path(__file__).resolve().parent
PRIOR = HERE / "148_audit_polymarket_nov22_reported_best_ask.py"
BEST = runpy.run_path(str(PRIOR))
ROOT, SOURCE, WITNESS, AUDIT = (BEST[name] for name in ("ROOT", "SOURCE", "WITNESS", "AUDIT"))
PART, ORDINALS, CAP = (BEST[name] for name in ("PART", "ORDINALS", "CAP"))
FIELDS = ("row_ordinal", "price")
OUTPUT = ROOT / "polymarket_nov22_ask_update_price_20261126"


def inputs(bindings):
    targets, interval, source, ask, _, _ = BEST["inputs"](bindings)
    folder = ROOT / "polymarket_nov22_reported_best_ask_20261126"
    receipt_file, result_file = (folder / name for name in ("completion.json", "exact_reported_best_asks.json"))
    receipt_bytes, output = receipt_file.read_bytes(), result_file.read_bytes()
    receipt = json.loads(receipt_bytes)
    previous_rows = {row["row_ordinal"]: row for row in json.loads(output)}
    digest = SOURCE["digest"]
    if not (receipt["runner_sha256"] == digest(PRIOR.read_bytes())
            and receipt["files_sha256"][result_file.name] == digest(output)
            and receipt["status"] == "completed_exact_best_ask_projection" and receipt["exact_updates"] == 2
            and receipt["source_object"] == source and receipt["selected_row_group"] == 10
            and receipt["manifest_generation"] == interval["manifest_generation"]
            and receipt["manifest_sha256"] == interval["manifest_sha256"]
            and receipt["comparison_direct_book_best_ask"] == str(ask)
            and previous_rows.keys() == targets.keys() == ORDINALS
            and all(row["reported_best_ask"] == str(ask) and not row["best_ask_differs_from_reference"]
                    and all(row[key] == value for key, value in targets[ordinal].items())
                    for ordinal, row in previous_rows.items())):
        raise ValueError("The verified best-ask receipt differs from the exact update scope")
    bindings.update({str(PRIOR): receipt["runner_sha256"], str(receipt_file): digest(receipt_bytes),
                     str(result_file): digest(output)})
    return previous_rows, interval, source, ask, receipt


def plan(metadata, interval, budget, report):
    groups = AUDIT["select_group"](metadata, interval, report)
    if groups != [10] or "price" not in report["fields_in_footer"]:
        raise ValueError("Both exact ordinals must be inside the pinned price-change row group")
    group = metadata.row_group(10)
    cols = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
    sizes = {name: cols[name].total_compressed_size for name in FIELDS}
    report.update(selected_row_group=10, compressed_chunk_bytes=sizes,
                  total_planned_bytes=budget.bytes_requested + sum(sizes.values()))
    if report["total_planned_bytes"] > CAP:
        raise ValueError("The exact two-column projection exceeds 4 MiB before any row data read")
    return groups


def projection(budget, interval, source, previous, report):
    pinned = {item["purpose"]: item for item in previous["range_reads"]}
    expected = {"Parquet trailer", "Parquet footer", "row group 10 row_ordinal"}
    if not expected <= pinned.keys() or any(pinned[key]["part"] != PART for key in expected):
        raise ValueError("The prior object lacks pinned matching footer and ordinal ranges")

    def read(part, url, identity, offset, length, purpose):
        if purpose in expected:
            prior = pinned[purpose]
            if (offset, length) != (prior["offset"], prior["bytes_received"]):
                raise ValueError("The metadata or ordinal range differs from its prior verification")
        elif purpose != "row group 10 price":
            raise ValueError("Unexpected range outside the exact price-only audit")
        return budget.read(part, url, identity, offset, length, purpose)

    table, _ = WITNESS["projection"](SimpleNamespace(read=read), PART, source["url"], source["object_identity"],
                                    FIELDS, lambda metadata: plan(metadata, interval, budget, report))
    rows = table.filter(pc.is_in(table["row_ordinal"], value_set=pa.array(sorted(ORDINALS), type=pa.int64()))).to_pylist()
    if len(rows) != 2 or {row["row_ordinal"] for row in rows} != ORDINALS:
        raise ValueError("The projection did not return exactly one price level for each bound update")
    return rows


def comparison(row, observations, ask):
    price = row["price"]
    observed = observations[row["row_ordinal"]]
    if price is None:
        return {**observed, "updated_ask_price_level": None, "updated_level_relative_to_prior_best_ask": None}
    if not isinstance(price, Decimal) or not price.is_finite() or not 0 <= price <= 1:
        raise ValueError("Price level is outside the finite exact binary-price scale")
    relation = "equal" if price == ask else "above" if price > ask else "below"
    return {**observed, "updated_ask_price_level": str(price),
            "updated_level_relative_to_prior_best_ask": relation}


def main():
    bindings = {}
    observations, interval, source, ask, previous = inputs(bindings)
    OUTPUT.mkdir(parents=True, exist_ok=False)
    budget = AUDIT["RangeBudget"]()
    report = {"status": "source_projection_unknown", "development_only": True, "input_files_sha256": bindings,
              "manifest_generation": interval["manifest_generation"], "manifest_sha256": interval["manifest_sha256"],
              "source_object": source, "comparison_direct_book_best_ask": str(ask),
              "exact_ordinals_requested": sorted(ORDINALS), "columns_requested": FIELDS,
              "range_byte_cap": CAP, "head_requests": 0, "retries": 0, "timing_reprojected": False,
              "amount_size_read": False, "depth_reconstructed": False, "capture_continuity_verified": False,
              "settlement_outcomes_read": False, "models_run": 0, "orders_simulated": 0,
              "fill_eligibility_verified": False,
              "source_schema": "https://archive.pendulumflow.com/formats/v3.1#columns",
              "limits": ["The update price is the price level reported in a price_change message.",
                         "The best_ask field for these exact rows was observed in the prior independently bound audit.",
                         "Only the two bound rows were decoded to records after the Parquet ordinal filter.",
                         "The displayed amount, continuity and fill state are outside this audit."]}
    result = []
    try:
        rows = projection(budget, interval, source, previous, report)
        result = [comparison(row, observations, ask) for row in sorted(rows, key=lambda item: item["row_ordinal"])]
        report["status"] = "completed_exact_ask_price_projection"
    except CalledProcessError as exc:
        report["source_error"] = exc.stderr.decode("utf-8", errors="replace").strip()
    except (ValueError, OSError, KeyError, pa.ArrowException) as exc:
        report["source_error"] = f"{type(exc).__name__}: {exc}"
        if report.get("total_planned_bytes", 0) > CAP:
            report["status"] = "narrow_projection_exceeds_byte_cap"
    name = "exact_ask_update_prices.json"
    SOURCE["write_json"](OUTPUT / name, result)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), exact_updates=len(result),
                  null_updated_levels=sum(row["updated_ask_price_level"] is None for row in result),
                  bytes_requested=budget.bytes_requested, range_reads=budget.reads,
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()),
                  files_sha256={name: SOURCE["digest"]((OUTPUT / name).read_bytes())})
    SOURCE["write_json"](OUTPUT / "completion.json", report)
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(main())
