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
PRIOR = HERE / "149_audit_polymarket_nov22_ask_update_price.py"
LEVEL = runpy.run_path(str(PRIOR))
ROOT, SOURCE, WITNESS, AUDIT = (LEVEL[name] for name in ("ROOT", "SOURCE", "WITNESS", "AUDIT"))
PART, CAP = LEVEL["PART"], LEVEL["CAP"]
TARGET = 16990700
FIELDS = ("row_ordinal", "size")
OUTPUT = ROOT / "polymarket_nov22_touch_update_size_20261126"


def inputs(bindings):
    observations, interval, source, ask, best = LEVEL["inputs"](bindings)
    folder = ROOT / "polymarket_nov22_ask_update_price_20261126"
    previous = folder / "completion.json"
    result = folder / "exact_ask_update_prices.json"
    previous_bytes, result_bytes = previous.read_bytes(), result.read_bytes()
    receipt = json.loads(previous_bytes)
    update, = (row for row in json.loads(result_bytes) if row["row_ordinal"] == TARGET)
    size = Decimal(best["comparison_direct_book_best_ask_size"])
    digest = SOURCE["digest"]
    if not (receipt["runner_sha256"] == digest(PRIOR.read_bytes())
            and receipt["files_sha256"][result.name] == digest(result_bytes)
            and receipt["status"] == "completed_exact_ask_price_projection" and receipt["amount_size_read"] is False
            and receipt["manifest_sha256"] == interval["manifest_sha256"]
            and receipt["manifest_generation"] == interval["manifest_generation"]
            and receipt["source_object"] == source and receipt["selected_row_group"] == 10
            and all(update[key] == value for key, value in observations[TARGET].items())
            and update["updated_ask_price_level"] == str(ask) == update["reported_best_ask"] == "0.8590"
            and update["updated_level_relative_to_prior_best_ask"] == "equal"
            and size == Decimal("401.580000")):
        raise ValueError("The verified touch update and reference snapshot do not match")
    bindings.update({str(PRIOR): receipt["runner_sha256"], str(previous): digest(previous_bytes),
                     str(result): digest(result_bytes)})
    return update, interval, source, size, receipt


def project(budget, interval, source, previous, report):
    pinned = {item["purpose"]: item for item in previous["range_reads"]}
    expected = {"Parquet trailer", "Parquet footer", "row group 10 row_ordinal"}
    if not expected <= pinned.keys() or any(pinned[key]["part"] != PART for key in expected):
        raise ValueError("The previous object receipt lacks the pinned footer and ordinal ranges")

    def read(part, url, identity, offset, length, purpose):
        if purpose in expected:
            earlier = pinned[purpose]
            if (offset, length) != (earlier["offset"], earlier["bytes_received"]):
                raise ValueError("The metadata or ordinal range differs from its prior verification")
        elif purpose != "row group 10 size":
            raise ValueError("Unexpected field outside the exact size-only audit")
        return budget.read(part, url, identity, offset, length, purpose)

    def plan(metadata):
        groups = AUDIT["select_group"](metadata, interval, report)
        if groups != [10] or "size" not in report["fields_in_footer"]:
            raise ValueError("The exact touch ordinal does not retain a verifiable size field")
        group = metadata.row_group(10)
        cols = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        sizes = {name: cols[name].total_compressed_size for name in FIELDS}
        prior_size = pinned["row group 10 row_ordinal"]["bytes_received"]
        if sizes["row_ordinal"] != prior_size:
            raise ValueError("The ordinal range never matched the prior verified chunk")
        report.update(selected_row_group=10, compressed_chunk_bytes=sizes,
                      total_planned_bytes=budget.bytes_requested + sum(sizes.values()))
        if report["total_planned_bytes"] > CAP:
            raise ValueError("The exact size projection would exceed 4 MiB before any row data read")
        return groups

    table, _ = WITNESS["projection"](SimpleNamespace(read=read), PART, source["url"],
                                    source["object_identity"], FIELDS, plan)
    row, = table.filter(pc.equal(table["row_ordinal"], pa.scalar(TARGET, type=pa.int64()))).to_pylist()
    value = row["size"]
    if value is not None and (not isinstance(value, Decimal) or not value.is_finite() or value < 0):
        raise ValueError("The archived update size is not a finite nonnegative decimal")
    return value


def main():
    bindings = {}
    target, interval, source, prior, previous = inputs(bindings)
    OUTPUT.mkdir(parents=True, exist_ok=False)
    budget = AUDIT["RangeBudget"]()
    report = {"status": "source_projection_unknown", "development_only": True, "input_files_sha256": bindings,
              "manifest_generation": interval["manifest_generation"], "manifest_sha256": interval["manifest_sha256"],
              "source_object": source, "comparison_direct_book_ask_size": str(prior),
              "exact_ordinal_requested": TARGET, "columns_requested": FIELDS, "range_byte_cap": CAP,
              "head_requests": 0, "retries": 0, "timing_or_prices_reprojected": False,
              "depth_reconstructed": False, "capture_continuity_verified": False,
              "settlement_outcomes_read": False, "models_run": 0, "orders_simulated": 0,
              "fill_eligibility_verified": False,
              "source_schema": "https://archive.pendulumflow.com/formats/v3.1#columns",
              "source_reading": "https://archive.pendulumflow.com/uses",
              "venue_event_schema": "https://docs.polymarket.com/api-reference/wss/market",
              "venue_level_removal": "https://github.com/Polymarket/agent-skills/blob/main/websocket.md#event-types",
              "field_interpretation": [
                  "The venue describes price_change as a book-level event and last_trade_price as a trade event.",
                  "The archive defines size as an exact decimal and identifies price_change size as usable for "
                  "tracking resting level size. Venue guidance says zero removes the level.",
                  "The current source descriptions support treating this as a level-size observation. "
                  "They do not explicitly define positive size as a replacement amount in these schemas.",
                  "The subtraction compares two reported values. No assumption of immediate prior state or "
                  "tradable displayed size at any intervening or later time is used."]}
    result = None
    try:
        size = project(budget, interval, source, previous, report)
        result = {**target, "archived_price_change_size": None if size is None else str(size),
                  "earlier_direct_book_level_size": str(prior),
                  "difference_between_archived_fields": None if size is None else str(size - prior)}
        report["status"] = "completed_exact_touch_size_projection" if size is not None else "exact_size_is_null"
    except CalledProcessError as exc:
        report["source_error"] = exc.stderr.decode("utf-8", errors="replace").strip()
    except (ValueError, OSError, KeyError, pa.ArrowException) as exc:
        report["source_error"] = f"{type(exc).__name__}: {exc}"
        if report.get("total_planned_bytes", 0) > CAP:
            report["status"] = "narrow_projection_exceeds_byte_cap"
    name = "exact_touch_update_size.json"
    SOURCE["write_json"](OUTPUT / name, result)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), exact_updates=int(result is not None),
                  size_is_null=None if result is None else result["archived_price_change_size"] is None,
                  bytes_requested=budget.bytes_requested, range_reads=budget.reads,
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()),
                  files_sha256={name: SOURCE["digest"]((OUTPUT / name).read_bytes())})
    SOURCE["write_json"](OUTPUT / "completion.json", report)
    return 0 if result is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
