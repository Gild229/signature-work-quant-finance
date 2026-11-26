import argparse
from collections import Counter
import csv
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import io
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

from matplotlib import pyplot as plt
from matplotlib.ticker import FixedLocator


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
PREFIX, SUFFIX = "polymarket_nov21_24_", "_20261126"
OUTPUT = ROOT / (PREFIX + "coverage_figure" + SUFFIX)
DAYS = tuple(f"2026-11-{day}" for day in range(21, 25))
FIELDS = ("event_date_et", "event_group", "quote_window_start_inclusive_utc", "quote_window_end_exclusive_utc",
          "roster_conditions", "distinct_conditions_with_quote_pairs", "archive_quote_pair_coordinates",
          "max_native_tokens_at_one_archive_millisecond", "native_tokens_required_for_full_roster",
          "quote_coordinates_with_all_authenticated_historical_parameters", "authenticated_fixed_time_arrival_events")
PARAMETERS = ("minimum_order_size_shares", "active_tick_pusd_per_share", "taker_fee_coefficient", "taker_fee_rounding")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(body):
    return sha256(body).hexdigest()


def tracked(path, bindings, expected=None):
    raw = path.read_bytes()
    actual = sha(raw)
    require(expected is None or actual == expected, f"Sealed evidence hash changed: {path.name}")
    bindings[str(path)] = actual
    return raw


def folder(segment, root):
    return root / (PREFIX + segment + SUFFIX)


def source_receipt(segment, runner, hashes, root):
    path = folder(segment, root) / "completion.json"
    receipt = json.loads(tracked(path, hashes))
    tracked(HERE / runner, hashes, receipt["runner_sha256"])
    return receipt


def artifact(segment, file, receipt, hashes, root):
    path = folder(segment, root) / file
    raw = tracked(path, hashes, receipt["files_sha256"][file])
    return [json.loads(line) for line in raw.splitlines()] if path.suffix == ".jsonl" else json.loads(raw)


def unique(rows, key):
    mapped = {key(row): row for row in rows}
    require(len(mapped) == len(rows), "Repeated coordinate in source evidence")
    return mapped


def same_pair(row, stamp_field):
    time = datetime.fromisoformat(row[stamp_field])
    require(time.utcoffset() == timedelta(0), "Pair clocks require UTC")
    return row["event_date_et"], row["condition_id"], time


def evaluate(root=ROOT):
    bindings = {}
    display = source_receipt("paired_displayed_depth", "118_measure_polymarket_paired_displayed_depth.py", bindings, root)
    preflight = source_receipt("paired_benchmark_preflight", "120_build_polymarket_paired_benchmark_preflight.py", bindings, root)
    terms = source_receipt("execution_parameter_admission", "123_audit_polymarket_historical_execution_parameters.py", bindings, root)
    summary_file = "displayed_depth_summary_by_date.json"
    depth = artifact("paired_displayed_depth", summary_file, display, bindings, root)
    native = artifact("paired_displayed_depth", "paired_displayed_depth_curves.jsonl", display, bindings, root)
    conditions = artifact("execution_parameter_admission", "condition_parameter_status.json", terms, bindings, root)
    quotes = artifact("execution_parameter_admission", "paired_quote_parameter_admission.jsonl", terms, bindings, root)
    by_evidence_role = {Path(path).parts[-2:]: checksum for path, checksum in bindings.items() if Path(path).is_relative_to(root)}
    for receipt, field in ((preflight, "evidence_sha256"), (terms, "input_files_sha256")):
        require(all(by_evidence_role.get(Path(path).parts[-2:], checksum) == checksum
                    for path, checksum in receipt[field].items()),
                "Upstream studies do not bind the same archived coverage")
    require(preflight["development_only"] and display["development_only"] and not preflight["formal_protocol_frozen"]
            and not preflight["strategy_returns_calculated"] and not terms["net_returns_computed"]
            and not display["strategy_returns_calculated"] and not terms["settlement_outcomes_read"]
            and not display["settlement_outcomes_read"], "Expected observed development evidence only")
    quote_keys = unique(quotes, lambda row: same_pair(row, "archive_receive_time_utc"))
    native_keys = unique(native, lambda row: same_pair(row, "archive_received_millisecond_utc"))
    require(quote_keys.keys() == native_keys.keys() and len(quotes) == terms["paired_archive_quote_coordinates"]
            == display["pair_coordinates"], "Individual quote and cost-evidence coordinates do not agree")
    for key, row in quote_keys.items():
        require(row["segment"] == native_keys[key]["segment"]
                and row["witness_pair_status"] == native_keys[key]["witness_pair_status"]
                and set(row["historical_parameters"]) == set(PARAMETERS)
                and row["quote_parameters_admitted_for_execution"] is all(
                    row["historical_parameters"][name] is not None for name in PARAMETERS
                ), "A parameter admission row differs from its archived display coordinate or gate")
    by_date = lambda rows: unique(rows, lambda row: row["event_date_et"])
    events, summaries = by_date(preflight["events"]), by_date(depth)
    condition_keys = unique(conditions, lambda row: (row["event_date_et"], row["condition_id"]))
    require(set(events) == set(summaries) == set(DAYS) and len(conditions) == terms["conditions"],
            "Benchmark date or original conditions mismatch")
    frequencies = Counter((day, condition) for day, condition, _ in quote_keys)
    require(set(frequencies) <= condition_keys.keys() and all(frequencies[key] == row["paired_displayed_depth_coordinates"]
                                                             for key, row in condition_keys.items()),
            "A roster condition differs from the sealed quote coordinate count")
    rows = []
    for day in DAYS:
        benchmark, displayed = events[day], summaries[day]
        start = datetime.fromisoformat(benchmark["decision_time_utc"])
        end = start + timedelta(hours=1)
        daily_quotes = [row for (date, _, clock), row in quote_keys.items() if date == day and start <= clock < end]
        daily_conditions = sum(date == day for date, _ in condition_keys)
        covered = sum(date == day for date, _ in frequencies)
        native_max = displayed["max_native_tokens_visible_at_one_archive_millisecond"]
        roster_tokens = displayed["full_roster_tokens_per_event"]
        require(start == datetime.fromisoformat(f"{day}T11:00:00+00:00") and displayed["event_group"] == benchmark["event_group"]
                and len(daily_quotes) == benchmark["exact_same_millisecond_token_pairs"] == displayed["pair_coordinates"]
                and daily_conditions == benchmark["conditions"] and covered == displayed["conditions_with_any_pair"]
                and native_max == benchmark["maximum_visible_tokens_at_one_millisecond"]
                and roster_tokens == benchmark["expected_simultaneous_tokens_if_whole_roster_required"] == 2 * daily_conditions,
                "Date-level totals differ from the simultaneously bound direct records")
        rows.append(dict(zip(FIELDS, (
            day, benchmark["event_group"], start.isoformat(), end.isoformat(), daily_conditions, covered, len(daily_quotes), native_max,
            roster_tokens, sum(row["quote_parameters_admitted_for_execution"] for row in daily_quotes),
            int(benchmark["fixed_time_whole_roster_diagnostic"]["authenticated_fixed_time_arrival_state"]),
        ), strict=True)))
    require(sum(row["roster_conditions"] for row in rows) == len(conditions) == 44
            and sum(row["distinct_conditions_with_quote_pairs"] for row in rows)
            == terms["conditions_with_observed_snapshot_pairs"] == display["paired_conditions_total_by_date"]
            and sum(row["archive_quote_pair_coordinates"] for row in rows) == len(quotes) == 159
            and sum(row["quote_coordinates_with_all_authenticated_historical_parameters"] for row in rows)
            == terms["quote_coordinates_with_admissible_execution_parameters"] == 0
            and sum(row["authenticated_fixed_time_arrival_events"] for row in rows) == 0,
            "Figure totals do not reconcile to the verified coverage and execution receipts")
    return rows, bindings


def draw(rows, output):
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 11, "pdf.fonttype": 42})
    navy, blue, navy_dim = "#152536", "#245A7A", "#40576A"
    pale, grid = "#E5EBF1", "#D9E3EC"
    figure, axes = plt.subplots(1, 3, figsize=(11.6, 4.85), gridspec_kw={"width_ratios": (1.0, 1.0, 1.18)})
    figure.subplots_adjust(left=.100, right=.958, top=.680, bottom=.250, wspace=.325)
    figure.text(.100, .935, "Observed quote coverage across four BTC threshold events",
                fontsize=18.5, weight="bold", color=navy, va="top")
    figure.text(.100, .861, "Polymarket development sample  |  21 to 24 November 2026  |  Event dates in Eastern Time",
                color=navy_dim, fontsize=10.6, va="top")
    labels = [datetime.fromisoformat(row["event_date_et"]).strftime("%d Nov") for row in rows]
    y = list(range(len(rows)))
    panels = (
        ("A   Contract coverage", "Conditions with at least one quote pair",
         "distinct_conditions_with_quote_pairs", "roster_conditions", (0, 5, 11), 11.9, 11.0),
        ("B   Archived quote pairs", "Condition × archive millisecond",
         "archive_quote_pair_coordinates", None, (0, 20, 40, 60, 80), 89, None),
        ("C   Token synchronization", "Maximum visible at one archive millisecond",
         "max_native_tokens_at_one_archive_millisecond", "native_tokens_required_for_full_roster", (0, 11, 22), 24.5, 22.0),
    )
    for index, (axis, panel) in enumerate(zip(axes, panels, strict=True)):
        heading, subheading, metric, base, ticks, upper, expected = panel
        axis.text(0, 1.23, heading, transform=axis.transAxes, fontsize=12.1, weight="bold", color=navy)
        axis.text(0, 1.10, subheading, transform=axis.transAxes, fontsize=9.2, color=navy_dim)
        observed = [row[metric] for row in rows]
        if base:
            axis.barh(y, [row[base] for row in rows], height=.46, color=pale, zorder=2)
        axis.barh(y, observed, height=.46, color=blue, zorder=3)
        for i, count in enumerate(observed):
            label = f"{count} / {rows[i][base]}" if base else str(count)
            axis.text(count + .025 * upper, i, label, color=navy, fontsize=10.4, weight="bold", va="center", zorder=5)
        if expected is not None:
            axis.axvline(expected, ymin=.02, ymax=.98, lw=0.8, ls=(0, (3, 3)), color="#8398A8", zorder=4)
        axis.set_yticks(y, labels if index == 0 else [""] * len(y))
        axis.set_ylim(len(y) - .55, -.45)
        axis.set_xlim(0, upper)
        axis.xaxis.set_major_locator(FixedLocator(ticks))
        axis.grid(axis="x", color=grid, linewidth=.7, zorder=1)
        axis.tick_params(axis="both", color=grid, labelcolor=navy_dim, length=0, pad=6, labelsize=9.7)
        for spine in axis.spines.values():
            spine.set_visible(False)
    figure.add_artist(plt.Line2D([.100, .958], [.181, .181], transform=figure.transFigure, color=grid, lw=.8))
    figure.text(.100, .140, "0 / 159 quote pairs had all four time-specific execution parameters verified",
                fontsize=11.2, weight="bold", va="center", color=navy)
    figure.text(.100, .096, "Minimum order size, active tick size, taker fee coefficient and rounding",
                fontsize=9.6, va="center", color=navy_dim)
    figure.text(.100, .051, "Each pair contains valid Yes and No books from 11:00 to before 12:00 UTC on its event date.",
                fontsize=9.6, va="center", color=navy_dim)
    figure.savefig(output / "development_evidence_coverage.pdf", metadata={"Title": "Observed quote coverage across four BTC threshold events",
                                                                         "CreationDate": None, "ModDate": None})
    figure.savefig(output / "development_evidence_coverage.png", dpi=300)
    plt.close(figure)


def write(output, root=ROOT):
    require(not output.exists(), f"Refusing to overwrite {output}")
    rows, bindings = evaluate(root)
    output.mkdir(parents=True, exist_ok=False)
    data = io.StringIO(newline="")
    table = csv.DictWriter(data, FIELDS, lineterminator="\n")
    table.writeheader()
    table.writerows(rows)
    (output / "development_evidence_coverage.csv").write_text(data.getvalue())
    draw(rows, output)
    metadata = {"state": "standalone_development_evidence_figure_rendered", "recorded_at_utc": datetime.now(UTC).isoformat(),
                "events": len(rows), "archived_pair_coordinates": sum(row["archive_quote_pair_coordinates"] for row in rows),
                "verified_roster_conditions": sum(row["roster_conditions"] for row in rows),
                "distinct_paired_quote_conditions": sum(row["distinct_conditions_with_quote_pairs"] for row in rows),
                "quotes_with_all_time_specific_parameter_evidence": 0, "authenticated_fixed_time_arrival_events": 0,
                "code_sha256": sha(Path(__file__).read_bytes()), "matplotlib_version": matplotlib.__version__,
                "source_files_sha256": bindings, "files_sha256": {path.name: sha(path.read_bytes()) for path in output.iterdir()},
                "settlement_outcomes_read": False, "models_run": 0, "orders_simulated": 0, "returns_computed": False,
                "network_calls": 0, "development_only": True}
    (output / "completion.json").write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")
    print(f"{len(rows)} development dates; PDF, PNG, and verified CSV rendered")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--evidence-root", type=Path, default=ROOT)
    args = parser.parse_args()
    write(args.output, args.evidence_root.resolve())
