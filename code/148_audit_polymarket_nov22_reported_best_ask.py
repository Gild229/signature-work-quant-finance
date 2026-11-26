from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.compute as pc


HERE = Path(__file__).resolve().parent
PRIOR = HERE / "147_audit_polymarket_nov22_ask_update_fields.py"
AUDIT = runpy.run_path(str(PRIOR))
ROOT, SOURCE, WITNESS = (AUDIT[name] for name in ("ROOT", "SOURCE", "WITNESS"))
PART, ORDINALS, CAP = (AUDIT[name] for name in ("PART", "ORDINALS", "CAP"))
FIELDS = ("row_ordinal", "best_ask")
OUTPUT = ROOT / "polymarket_nov22_reported_best_ask_20261126"


def inputs(bindings):
    targets, interval, source, ask, size = AUDIT["inputs"](bindings)
    folder = ROOT / "polymarket_nov22_ask_update_fields_20261126"
    receipt_bytes = (folder / "completion.json").read_bytes()
    receipt = json.loads(receipt_bytes)
    name = "exact_ask_update_fields.json"
    output = (folder / name).read_bytes()
    digest = SOURCE["digest"]
    if not (digest(PRIOR.read_bytes()) == receipt["runner_sha256"]
            and digest(output) == receipt["files_sha256"][name] and json.loads(output) == []
            and receipt["status"] == "source_projection_unknown" and receipt["exact_updates"] == 0
            and "exceed 4 MiB before any row data" in receipt["source_error"]
            and receipt["source_object"] == source and receipt["manifest_sha256"] == interval["manifest_sha256"]
            and receipt["manifest_generation"] == interval["manifest_generation"]
            and receipt["comparison_direct_book_best_ask"] == str(ask)
            and receipt["exact_ordinals_requested"] == sorted(ORDINALS)
            and receipt["selected_row_groups"] == [10] and "best_ask" in receipt["fields_in_footer"]):
        raise ValueError("Earlier stopped broader audit does not match the requested two-column projection")
    bindings.update({str(PRIOR): receipt["runner_sha256"], str(folder / name): digest(output),
                     str(folder / "completion.json"): digest(receipt_bytes)})
    return targets, interval, source, ask, size, receipt


def plan(metadata, interval, budget, report):
    groups = AUDIT["select_group"](metadata, interval, report)
    if groups != [10]:
        raise ValueError("The pinned target ordinals no longer select exactly row group 10")
    group = metadata.row_group(10)
    cols = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
    sizes = {name: cols[name].total_compressed_size for name in FIELDS}
    report.update(selected_row_group=10, compressed_chunk_bytes=sizes,
                  total_planned_bytes=budget.bytes_requested + sum(sizes.values()))
    if report["total_planned_bytes"] > CAP:
        raise ValueError("The two-column projection would exceed 4 MiB before any row data read")
    return groups


def projection(budget, interval, source, earlier, report):
    pinned = {item["purpose"]: item for item in earlier["range_reads"]}
    identity = source["object_identity"]
    footer, trailer = (pinned[name] for name in ("Parquet footer", "Parquet trailer"))
    if (len(pinned) != 2 or any(row["part"] != PART for row in pinned.values())
            or trailer["bytes_received"] != 8 or trailer["offset"] + 8 != int(identity["content-length"])
            or footer["offset"] + footer["bytes_received"] != trailer["offset"]):
        raise ValueError("The stopped earlier audit has unexpected pinned metadata ranges")

    def read(part, url, ident, offset, length, purpose):
        if purpose in pinned:
            prior = pinned[purpose]
            if (offset, length) != (prior["offset"], prior["bytes_received"]):
                raise ValueError("The new metadata request differs from its pinned purpose range")
        else:
            if purpose.rsplit(" ", 1)[-1] not in FIELDS:
                raise ValueError("Unexpected field outside the narrow best-ask projection")
        return budget.read(part, url, ident, offset, length, purpose)

    table, _ = WITNESS["projection"](
        SimpleNamespace(read=read), PART, source["url"], identity, FIELDS,
        lambda metadata: plan(metadata, interval, budget, report))
    rows = table.filter(pc.is_in(table["row_ordinal"], value_set=pa.array(sorted(ORDINALS), type=pa.int64()))).to_pylist()
    if len(rows) != len(ORDINALS) or {row["row_ordinal"] for row in rows} != ORDINALS:
        raise ValueError("Expected one best-ask field per exact existing ordinal")
    return rows


def main():
    bindings = {}
    targets, interval, source, ask, size, earlier = inputs(bindings)
    OUTPUT.mkdir(parents=True, exist_ok=False)
    budget = AUDIT["RangeBudget"]()
    report = {"status": "source_projection_unknown", "development_only": True,
              "input_files_sha256": bindings, "manifest_generation": interval["manifest_generation"],
              "manifest_sha256": interval["manifest_sha256"], "source_object": source,
              "comparison_direct_book_best_ask": str(ask), "comparison_direct_book_best_ask_size": str(size),
              "exact_ordinals_requested": sorted(ORDINALS), "columns_requested": FIELDS,
              "range_byte_cap": CAP, "head_requests": 0, "retries": 0,
              "timing_reprojected": False, "price_size_fields_read": False,
              "settlement_outcomes_read": False, "models_run": 0, "orders_simulated": 0,
              "capture_continuity_verified": False, "fill_eligibility_verified": False,
              "source_schema": "https://archive.pendulumflow.com/formats/v3.1#columns",
              "limits": ["Only two bound ask update fields are materialized after the Parquet ordinal filter.",
                         "A best-ask field is the quote reported by the message at that observation.",
                         "A reported equality or difference does not establish quote continuity or a fill."]}
    result = []
    try:
        rows = projection(budget, interval, source, earlier, report)
        result = [{**targets[row["row_ordinal"]], "reported_best_ask": None if row["best_ask"] is None else
                   str(row["best_ask"]), "best_ask_differs_from_reference": None if row["best_ask"] is None
                   else row["best_ask"] != ask} for row in rows]
        report["status"] = "completed_exact_best_ask_projection"
    except CalledProcessError as exc:
        report["source_error"] = exc.stderr.decode("utf-8", errors="replace").strip()
    except (ValueError, OSError, KeyError, pa.ArrowException) as exc:
        report["source_error"] = f"{type(exc).__name__}: {exc}"
        if report.get("total_planned_bytes", 0) > CAP:
            report["status"] = "narrow_projection_exceeds_byte_cap"
    name = "exact_reported_best_asks.json"
    SOURCE["write_json"](OUTPUT / name, result)
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), exact_updates=len(result),
                  null_best_ask_fields=sum(row["reported_best_ask"] is None for row in result),
                  bytes_requested=budget.bytes_requested, range_reads=budget.reads,
                  runner_sha256=SOURCE["digest"](Path(__file__).read_bytes()),
                  files_sha256={name: SOURCE["digest"]((OUTPUT / name).read_bytes())})
    SOURCE["write_json"](OUTPUT / "completion.json", report)
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(main())
