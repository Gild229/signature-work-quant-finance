from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError

import pyarrow as pa
import pyarrow.compute as pc


HERE = Path(__file__).resolve().parent
PRIOR = HERE / "145_audit_polymarket_early_book_trade_intervals.py"
INTERVAL = runpy.run_path(str(PRIOR))
ROOT, SOURCE, WITNESS = (INTERVAL[name] for name in ("ROOT", "SOURCE", "WITNESS"))
OUTPUT = ROOT / "polymarket_nov22_ask_update_fields_20261126"
PART = "2026-11-22T05.crypto.bitcoin.parquet"
ORDINALS = {16990698, 16990700}
FIELDS = ("price", "size", "best_ask")
CAP = 4 * 1024 * 1024


class RangeBudget(WITNESS["BoundedRanges"]):
    def read(self, part, url, identity, offset, length, purpose):
        if self.bytes_requested + length > CAP:
            raise ValueError("The next projected chunk would exceed 4 MiB")
        return super().read(part, url, identity, offset, length, purpose)


def inputs(bindings):
    bound = INTERVAL["NOV21"]["bound"]
    folder = "polymarket_nov22_book_trade_interval_20261126"
    raw = bound(folder, "interval_updates.json", "retained_p_updates_observed", bindings)
    receipt = json.loads((ROOT / folder / "completion.json").read_bytes())
    sha = SOURCE["digest"](PRIOR.read_bytes())
    if (sha != receipt["runner_sha256"] or not receipt["projection_complete"]
            or receipt["price_or_size_columns_read"] or receipt["settlement_fields_read"]):
        raise ValueError("The exact prior read is not verified as an identity-only audit")
    bindings[str(PRIOR)] = sha
    for path, expected in receipt["input_files_sha256"].items():
        if SOURCE["digest"](Path(path).read_bytes()) != expected:
            raise ValueError(f"Pinned dependency changed: {Path(path).name}")
        bindings[path] = expected
    observations = {row["row_ordinal"]: row for row in json.loads(raw) if (
        row["clock_window"], row["source_witness"], row["is_primary_copy"], row["event_type"], row["update_side"],
        row["nonnegative_collector_lag"]) == ("strict_interior", "p", True, "price_change", "ask", True)}
    if observations.keys() != ORDINALS:
        raise ValueError("The two expected exact native ask update ordinals were not verified")
    books = bound("polymarket_nov22_fee_book_witness_20261126", "exact_prior_native_books.json",
                  "completed", bindings)
    book, = json.loads(books)
    if book["book_row_ordinal"] != receipt["anchors"]["start_book_ordinal"] or not book["same_retained_primary"]:
        raise ValueError("The comparison direct book anchor differs")
    ask_price, ask_size = map(Decimal, book["asks"][0])
    source = receipt["pinned_source_objects"][PART]
    if (ask_price != Decimal("0.8590")
            or source != next(row for row in receipt["head_attempts"] if row["file"] == PART)
            or source["url"] != f"https://dl.pendulumflow.com/v3.1/2026-11-22/05/{PART}"):
        raise ValueError("The pinned lean part or observed comparison ask differs")
    return observations, receipt, source, ask_price, ask_size


def select_group(metadata, receipt, report):
    footer_paths = {metadata.schema.column(i).path for i in range(metadata.num_columns)}
    wanted = [name for name in FIELDS if name in footer_paths]
    report["fields_in_footer"] = wanted
    report["fields_absent_from_footer"] = [name for name in FIELDS if name not in wanted]
    if not wanted:
        return []
    groups = []
    for index in receipt["lean_row_groups"]:
        group = metadata.row_group(index)
        columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        kind = columns["event_type"].statistics
        if kind is None or not kind.has_min_max or kind.min != "price_change" or kind.max != "price_change":
            continue
        span = columns["row_ordinal"].statistics
        if span is None or not span.has_min_max:
            raise ValueError("The exact ordinal range cannot be certified from the pinned footer")
        if any(span.min <= ordinal <= span.max for ordinal in ORDINALS):
            groups.append(index)
    if len(groups) != 1:
        raise ValueError("The two target ordinals do not identify one price-change row group")
    group = metadata.row_group(groups[0])
    columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
    span = columns["row_ordinal"].statistics
    if not all(span.min <= ordinal <= span.max for ordinal in ORDINALS):
        raise ValueError("The bounded row group must cover both existing ordinals")
    return groups


def project(budget, receipt, source, report):
    fixed_ranges = {row["purpose"]: row for row in receipt["range_reads"] if row["part"] == PART}
    identity = source["object_identity"]
    footer_at = fixed_ranges["Parquet footer"]["offset"]
    trailer_at = fixed_ranges["Parquet trailer"]["offset"]
    if (fixed_ranges["Parquet footer"]["bytes_received"] != trailer_at - footer_at
            or fixed_ranges["Parquet trailer"]["bytes_received"] != 8
            or trailer_at + 8 != int(identity["content-length"])):
        raise ValueError("The pinned footer ranges are inconsistent")
    with INTERVAL["NOV22"]["TemporaryFile"]() as handle:
        read = lambda at, length, purpose: budget.read(PART, source["url"], identity, at, length, purpose)
        trailer = read(trailer_at, 8, "Parquet trailer")
        if trailer[4:] != b"PAR1" or int.from_bytes(trailer[:4], "little") != trailer_at - footer_at:
            raise ValueError("The current trailer did not match the pinned footer range")
        handle.write(b"PAR1")
        handle.seek(footer_at)
        handle.write(read(footer_at, trailer_at - footer_at, "Parquet footer") + trailer)
        handle.flush()
        parquet = INTERVAL["NOV22"]["pq"].ParquetFile(handle, pre_buffer=False)
        groups = select_group(parquet.metadata, receipt, report)
        report["selected_row_groups"] = groups
        if not groups:
            return []
        index, = groups
        fields = ("row_ordinal", *report["fields_in_footer"])
        group = parquet.metadata.row_group(index)
        cols = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        if budget.bytes_requested + sum(cols[name].total_compressed_size for name in fields) > CAP:
            raise ValueError("The pinned projected columns would exceed 4 MiB before any row data read")
        INTERVAL["NOV22"]["fetch_chunks"](handle, read, cols, fields, index, footer_at)
        table = parquet.read_row_group(index, columns=fields, use_threads=False)
        rows = table.filter(pc.is_in(table["row_ordinal"], value_set=pa.array(sorted(ORDINALS), type=pa.int64()))).to_pylist()
        if len(rows) != len(ORDINALS) or {row["row_ordinal"] for row in rows} != ORDINALS:
            raise ValueError("The price projection did not give one record per prior update")
        return rows


def compare(rows, observations, ask):
    result = []
    for row in sorted(rows, key=lambda item: item["row_ordinal"]):
        for field in FIELDS:
            value = row.get(field)
            if value is not None and (not isinstance(value, Decimal) or not value.is_finite() or value < 0):
                raise ValueError(f"Unexpected archived {field} decimal")
        price, size, best = (row.get(field) for field in FIELDS)
        result.append({**observations[row["row_ordinal"]], **{name: str(row[name]) if row.get(name) is not None
                                                              else None for name in FIELDS},
                       "update_level_matches_prior_ask": None if price is None else price == ask,
                       "reported_best_ask_matches_prior_ask": None if best is None else best == ask,
                       "reported_zero_size_at_prior_ask": None if price is None or size is None else price == ask and size == 0})
    return result


def main():
    bindings = {}
    observations, receipt, source, ask, ask_size = inputs(bindings)
    OUTPUT.mkdir(parents=True, exist_ok=False)
    budget = RangeBudget()
    report = {"status": "source_projection_unknown", "development_only": True, "input_files_sha256": bindings,
              "source_object": source, "manifest_sha256": receipt["manifest_sha256"],
              "manifest_generation": receipt["manifest_generation"], "fee_trade_bracket_utc": receipt["interval_utc"],
              "comparison_direct_book_best_ask": str(ask), "comparison_direct_book_best_ask_size": str(ask_size),
              "exact_ordinals_requested": sorted(ORDINALS), "range_byte_cap": CAP, "retries": 0, "head_requests": 0,
              "timing_reprojected": False, "orders_simulated": 0, "settlement_outcomes_read": False,
              "capture_continuity_verified": False, "historical_fill_eligibility_verified": False,
              "source_schema": "https://archive.pendulumflow.com/formats/v3.1#columns",
              "venue_market_channel": "https://docs.polymarket.com/api-reference/wss/market"}
    result = []
    try:
        rows = project(budget, receipt, source, report)
        result = compare(rows, observations, ask)
        report["status"] = "completed_exact_ask_update_projection" if result else "requested_fields_absent"
    except CalledProcessError as exc:
        report["source_error"] = exc.stderr.decode("utf-8", errors="replace").strip()
    except (ValueError, OSError, KeyError, pa.ArrowException) as exc:
        report["source_error"] = f"{type(exc).__name__}: {exc}"
    name = "exact_ask_update_fields.json"
    SOURCE["write_json"](OUTPUT / name, result)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), exact_updates=len(result),
                  bytes_requested=budget.bytes_requested, range_reads=budget.reads,
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()),
                  files_sha256={name: SOURCE["digest"]((OUTPUT / name).read_bytes())},
                  limits=["The exact rows use the existing recorder and time-window checks.",
                          "The reported update price and message best ask are distinct fields.",
                          "A compressed Parquet row group was needed. Only the two bound rows were decoded to records.",
                          "No claim is made about missing updates, intermediate displayed depth, or executable fills."])
    SOURCE["write_json"](OUTPUT / "completion.json", report)
    return 0 if result or report["status"] == "requested_fields_absent" else 1


if __name__ == "__main__":
    raise SystemExit(main())
