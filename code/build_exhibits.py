# Build historical forecast tables and figures from the scored ledger.
import argparse
from collections import Counter, defaultdict
import csv
from datetime import date
from hashlib import sha256
import json
from math import asinh, ceil, floor, isclose, log10, sqrt
from pathlib import Path
from statistics import fmean

from reportlab.lib.colors import HexColor
from reportlab.pdfgen import canvas


NAMES = {
    "zero": "Zero",
    "training_mean": "Training mean",
    "expanding_mean": "Expanding mean",
    "fixed_ols": "Fixed OLS",
    "online_kalman": "Online Kalman",
    "expanding_ols": "Expanding OLS",
    "smollm3_few_shot": "SmolLM3",
    "deepseek_r1_distill_qwen_1_5b": "DeepSeek",
    "qwen2_5_1_5b_instruct": "Qwen2.5",
    "smollm2_1_7b_instruct": "SmolLM2",
    "phi_3_mini_4k_instruct": "Phi-3",
}
STATES = ("ok", "abstained", "invalid_response", "runtime_failure", "missing_input")
PALETTE = {
    "ok": "#347E89",
    "abstained": "#D5A148",
    "invalid_response": "#BD5B5B",
    "runtime_failure": "#745886",
    "missing_input": "#B0BAC1",
    "not_attempted": "#E1E7EB",
}
INK = "#142738"
SUBDUED = "#496372"
GRID = "#D7E2E8"
BLUE = "#256A90"
ORANGE = "#B86A32"
PAGE_WIDTH = 580


def read_json(path):
    return json.loads(path.read_bytes())


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key) for key in fields})


def numeric(value, precision=2):
    if value is None:
        return "--"
    return f"{value:,.{precision}f}"


def ratio_text(value):
    return "--" if value is None else f"{100 * value:.1f}"


def concise_integer(value):
    return str(value) if abs(value) < 1_000_000 else f"{value:.2e}"


def mode_text(values):
    if len(values) > 3:
        return f"{len(values)} tied"
    return "/".join(concise_integer(value) for value in values) or "--"


def interval_text(value):
    return "--" if value is None else f"[{numeric(value[0])}, {numeric(value[1])}]"


def write_tex(path, header, rows):
    strings = [[str(field) for field in row] for row in rows]
    if any(len(row) != len(header) for row in strings):
        raise ValueError(f"Column count mismatch in {path}")
    columns = "l" + "r" * (len(header) - 1)
    lines = [r"\begingroup\setlength{\tabcolsep}{3.5pt}",
             r"\begin{tabular}{@{}" + columns + r"@{}}", r"\toprule",
             " & ".join(header) + r" \\", r"\midrule"]
    lines.extend(" & ".join(row) + r" \\" for row in strings)
    lines += [r"\bottomrule", r"\end{tabular}", r"\endgroup"]
    path.write_text("\n".join(lines) + "\n")


def load_inputs(root):
    ledger_path = root / "ledger.json"
    ledger, score = read_json(ledger_path), read_json(root / "score.json")
    ledger_hash = sha256(ledger_path.read_bytes()).hexdigest()
    if score["ledger_sha256"] != ledger_hash or score["protocol_sha256"] != ledger["protocol_sha256"]:
        raise ValueError("Score, ledger and protocol identity disagree")
    rows, methods = ledger["rows"], list(score["methods"])
    dates = [row["target_week_start_utc"] for row in rows]
    if len(dates) != 90 or len(set(dates)) != 90 or len(methods) != 11 or set(methods) != set(NAMES):
        raise ValueError("Expected 90 scheduled dates and the complete 11-method roster")
    if dates != sorted(dates):
        raise ValueError("Forecast rows are not chronological")

    expected = {(method, week) for method in methods for week in dates}
    attempted = {}
    for line in (root / "execution.jsonl").read_text().splitlines():
        event = json.loads(line)
        key = (event["method_id"], event["target_week_start_utc"])
        if type(event["attempted"]) is not bool or key not in expected or key in attempted:
            raise ValueError(f"Unexpected or duplicate execution record {key}")
        attempted[key] = event["attempted"]
    if set(attempted) != expected:
        raise ValueError("Execution records do not cover all planned positions")
    return rows, methods, score, attempted


def forecast_bp(forecast):
    if forecast["status"] != "ok":
        return None
    if "prediction_bps" in forecast:
        return forecast["prediction_bps"]
    return forecast["prediction_decimal"] * 10000


def coverage_and_support(rows, methods, score, attempted):
    training_mean = "training_mean"
    reference_days = {row["target_week_start_utc"] for row in rows
                      if row["forecasts"][training_mean]["status"] == "ok" and row["realized_return"] is not None}
    common = [row["target_week_start_utc"] for row in rows
              if row["realized_return"] is not None and all(row["forecasts"][m]["status"] == "ok" for m in methods)]
    if len(common) != score["all_model_common_weeks"]:
        raise ValueError("Common-support count differs from score")
    missing_outcomes = sum(row["realized_return"] is None for row in rows)
    if len(rows) - missing_outcomes != score["weeks_with_realized_return"]:
        raise ValueError("Outcome count differs from score")

    h1, h3, support_rows = [], [], []
    for method in methods:
        expected = score["methods"][method]
        counts = Counter(row["forecasts"][method]["status"] for row in rows)
        audited_counts = {state: counts[state] for state in STATES}
        if audited_counts != expected["forecast_status_counts"]:
            raise ValueError(f"Status counts do not match score for {method}")
        paired = expected["paired_vs_frozen_training_mean"]
        shared = expected["all_model_common_metrics_vs_training_mean"]
        scored = [row["target_week_start_utc"] for row in rows
                  if row["forecasts"][method]["status"] == "ok" and row["realized_return"] is not None]
        own_support = [day for day in scored if day in reference_days]
        if own_support != paired.get("sample_dates", []) or common != shared.get("sample_dates", []):
            raise ValueError(f"Support dates do not match score for {method}")
        n_attempted = sum(attempted[method, row["target_week_start_utc"]] for row in rows)
        h1.append({
            "method_id": method, "scheduled": len(rows), "attempted": n_attempted,
            "not_attempted": len(rows) - n_attempted, **audited_counts,
            "weeks_with_valid_outcome": len(rows) - missing_outcomes, "scoreable_weeks": len(scored),
            "paired_vs_training_mean": paired["n"], "all_model_common": len(common),
        })
        for label, metric in (("paired_with_training_mean", paired), ("all_model_common", shared)):
            h3.append({"method_id": method, "support": label, "coverage": expected["valid_forecast_coverage"],
                       **metric, "sample_dates": metric.get("sample_dates", [])})
        common_lookup = set(common)
        for row in rows:
            week = row["target_week_start_utc"]
            status = row["forecasts"][method]["status"]
            has_y = row["realized_return"] is not None
            has_reference = row["forecasts"][training_mean]["status"] == "ok"
            scoreable = status == "ok" and has_y
            pair_reasons = []
            if status != "ok":
                pair_reasons.append(status)
            if not has_y:
                pair_reasons.append("missing_outcome")
            if not has_reference:
                pair_reasons.append("unavailable_training_mean")
            common_reasons = list(pair_reasons)
            if not common_reasons and week not in common_lookup:
                common_reasons.append("another_method_unavailable")
            support_rows.append({
                "method_id": method, "target_week_start_utc": week,
                "attempted": attempted[method, week], "status": status, "valid_outcome": has_y,
                "scoreable": scoreable, "paired_with_training_mean": week in own_support,
                "common_support": week in common_lookup, "paired_exclusions": "|".join(pair_reasons),
                "common_exclusions": "|".join(common_reasons),
            })
    return h1, h3, common, support_rows


def loss_series(rows, primary):
    paired_dates = set(primary.get("sample_dates", []))
    candidate, reference = primary["candidate"], primary["reference"]
    series = []
    cumulative = 0.0
    for row in rows:
        week, outcome = row["target_week_start_utc"], row["realized_return"]
        forecasts = row["forecasts"]
        left, right = forecast_bp(forecasts[candidate]), forecast_bp(forecasts[reference])
        gaps = []
        if outcome is None:
            gaps.append("missing_outcome")
        for method, value in ((candidate, left), (reference, right)):
            if value is None:
                gaps.append(f"{method}:{forecasts[method]['status']}")
        if (week in paired_dates) != (not gaps):
            raise ValueError(f"Primary forecast support disagrees with score on {week}")
        delta = None
        if not gaps:
            realized_bp = 10000 * outcome
            delta = (left - realized_bp) ** 2 - (right - realized_bp) ** 2
            cumulative += delta
        series.append({
            "target_week_start_utc": week, "realized_return": outcome, "kalman_prediction_bp": left,
            "fixed_ols_prediction_bp": right, "paired_squared_loss_difference_bp2": delta,
            "cumulative_paired_difference_bp2": cumulative if delta is not None else None,
            "exclusion": "|".join(gaps),
        })
    values = [row["paired_squared_loss_difference_bp2"] for row in series
              if row["paired_squared_loss_difference_bp2"] is not None]
    if len(values) != primary["n"]:
        raise ValueError("Primary paired count does not match frozen scorer")
    if values and not isclose(fmean(values), primary["mean_paired_mse_difference_bp_squared"],
                              rel_tol=1e-10, abs_tol=1e-7):
        raise ValueError("Primary mean does not match frozen scorer")
    return series


def interval_unavailability(result):
    if result.get("paired_block_95_interval_bp_squared") is not None:
        return None
    dates = result.get("sample_dates", [])
    reasons = []
    if len(dates) < 8:
        reasons.append("Fewer than eight paired weeks")
    if any((date.fromisoformat(right) - date.fromisoformat(left)).days != 7
           for left, right in zip(dates, dates[1:])):
        reasons.append("Paired calendar contains gaps")
    return "; ".join(reasons) or "Unavailable in frozen scorer"


def counts_for(values, first, last):
    counts = Counter(values)
    mode_count = max(counts.values(), default=0)
    return {
        "accepted": len(values), "unique": len(counts), "modes_bps": sorted(k for k in counts if counts[k] == mode_count),
        "mode_count": mode_count, "mode_share": mode_count / len(values) if values else None,
        "first_demo_label_bp": first, "last_demo_label_bp": last,
        "first_demo_matches": counts[first], "first_demo_share": counts[first] / len(values) if values else None,
        "last_demo_matches": counts[last], "last_demo_share": counts[last] / len(values) if values else None,
        "minimum_bp": min(values, default=None), "maximum_bp": max(values, default=None),
        "distribution": [{"value_bp": value, "count": count} for value, count in sorted(counts.items())],
    }


def development_comparison(root, methods, rows, score, h1):
    development_dir = root / "development"
    dev_score = read_json(development_dir / "paper_results.json")
    history_path = development_dir / "archived_predictions.csv"
    if dev_score["archived_predictions_sha256"] != sha256(history_path.read_bytes()).hexdigest():
        raise ValueError("Development score and normalized forecasts disagree")
    ordering = dev_score["deepseek_example_order_diagnostic"]
    first, last = ordering["reversed_last_demo_bp"], ordering["original_last_demo_bp"]
    dev_values, dev_status = defaultdict(list), defaultdict(Counter)
    with history_path.open(newline="") as stream:
        for row in csv.DictReader(stream):
            method, status = row["model_id"], row["status"]
            dev_status[method][status] += 1
            if status == "ok":
                dev_values[method].append(int(row["return_bps"]))
    h4, development_rows = [], []
    for method in methods:
        develop = dev_score["main_table"][method]
        formal = score["methods"][method]
        is_llm = method in dev_status
        concentration = None
        dev_concentration = None
        if is_llm:
            values = [row["forecasts"][method]["prediction_bps"] for row in rows
                      if row["forecasts"][method]["status"] == "ok"]
            concentration = counts_for(values, first, last)
            dev_concentration = counts_for(dev_values[method], first, last)
            h4.append({"method_id": method, **concentration,
                       "status_counts": formal["forecast_status_counts"]})
        development_rows.append({
            "method_id": method, "development": {
                "n": develop["n"], "coverage": develop["coverage"],
                "rmse_bp": develop["rmse_bp"], "mae_bp": develop["mae_bp"],
                "r2_vs_matched_training_mean": develop["r2_vs_matched_reference"],
                "sample_dates": develop["sample_dates"],
                "concentration": dev_concentration,
                "forecast_status_counts": dict(dev_status[method]) if is_llm else {"ok": develop["n"]},
            }, "historical_evaluation": {
                **formal["paired_vs_frozen_training_mean"], "coverage": formal["valid_forecast_coverage"],
                "concentration": concentration, "forecast_status_counts": formal["forecast_status_counts"],
            },
        })
    deviations_path = root / "deviations.json"
    deviations = read_json(deviations_path) if deviations_path.is_file() else None
    return h4, {"methods": development_rows, "deviations": deviations,
                "development_primary": dev_score["kalman_vs_fixed_ols"],
                "historical_primary": score["primary_comparison"],
                "attempted_positions": sum(row["attempted"] for row in h1)}


def make_table_files(out, h1, h2, h3, h4, h5):
    names = NAMES
    h1_fields = ("method_id", "scheduled", "attempted", "not_attempted", *STATES, "weeks_with_valid_outcome",
                 "scoreable_weeks", "paired_vs_training_mean", "all_model_common")
    write_csv(out / "H1_execution_coverage.csv", h1, h1_fields)
    write_tex(out / "H1_execution_coverage.tex",
              ["Method", "Plan", "Tried", "OK", "Abst.", "Inv.", "Err.", "Miss.", "Outcome", "Score", "Pair"],
              [[names[row["method_id"]], row["scheduled"], row["attempted"], *(row[state] for state in STATES),
                row["weeks_with_valid_outcome"], row["scoreable_weeks"], row["paired_vs_training_mean"]] for row in h1])
    write_json(out / "H2_primary_and_secondary.json", h2)
    h2_rows = [("Kalman vs. fixed OLS", h2["primary"]), ("Kalman vs. expanding OLS", h2["secondary"])]
    write_tex(out / "H2_primary_and_secondary.tex", ["Comparison", "$n$", "Mean loss diff.", "95\\% interval"],
              [[name, row["n"], numeric(row.get("mean_paired_mse_difference_bp_squared")),
                interval_text(row.get("paired_block_95_interval_bp_squared"))] for name, row in h2_rows])
    write_json(out / "H3_all_methods_and_date_support.json", h3)
    h3_fields = ("method_id", "support", "coverage", "n", "rmse_bp", "mae_bp", "r2_vs_matched_reference",
                 "sample_dates")
    write_csv(out / "H3_all_methods.csv", ({**row, "sample_dates": "|".join(row["sample_dates"])} for row in h3), h3_fields)
    for support, suffix in (("paired_with_training_mean", "paired"), ("all_model_common", "common")):
        write_tex(out / f"H3_{suffix}.tex", ["Method", "$n$", "RMSE (bp)", "MAE (bp)", "$R^2_{\\mathrm{ref}}$", "Cov. (\\%)"],
                  [[names[row["method_id"]], row["n"], numeric(row.get("rmse_bp")), numeric(row.get("mae_bp")),
                    numeric(row.get("r2_vs_matched_reference"), 4), ratio_text(row["coverage"])]
                   for row in h3 if row["support"] == support])
    write_json(out / "H4_llm_output_diagnostics.json", h4)
    write_tex(out / "H4_llm_output_diagnostics.tex",
              ["Model", "OK", "Unique", "Mode (bp)", "Mode \\%", "First \\%", "Last \\%", "Range (bp)"],
              [[names[row["method_id"]], row["accepted"], row["unique"],
                mode_text(row["modes_bps"]), ratio_text(row["mode_share"]),
                ratio_text(row["first_demo_share"]), ratio_text(row["last_demo_share"]),
                "--" if row["minimum_bp"] is None else f'{concise_integer(row["minimum_bp"])} to {concise_integer(row["maximum_bp"])}'] for row in h4])
    write_json(out / "H5_development_comparison_and_deviations.json", h5)
    write_tex(out / "H5_development_comparison.tex",
              ["Method", "$n_D$", "$n_H$", "RMSE$_D$", "RMSE$_H$", "Cov.$_D$ (\\%)", "Cov.$_H$ (\\%)"],
              [[names[row["method_id"]], row["development"]["n"], row["historical_evaluation"]["n"],
                numeric(row["development"]["rmse_bp"]), numeric(row["historical_evaluation"].get("rmse_bp")),
                ratio_text(row["development"]["coverage"]), ratio_text(row["historical_evaluation"]["coverage"])]
               for row in h5["methods"]])
    write_tex(out / "H5_development_concentration.tex", ["Method", "Unique$_D$", "Unique$_H$", "Mode$_D$ (\\%)",
                                                        "Mode$_H$ (\\%)"],
              [[names[row["method_id"]], row["development"]["concentration"]["unique"],
                row["historical_evaluation"]["concentration"]["unique"],
                ratio_text(row["development"]["concentration"]["mode_share"]),
                ratio_text(row["historical_evaluation"]["concentration"]["mode_share"])]
               for row in h5["methods"] if row["development"]["concentration"] is not None])


def label(page, x, y, content, size=10, bold=False, color=INK, align="left"):
    page.setFont("Helvetica-Bold" if bold else "Helvetica", size)
    page.setFillColor(HexColor(color))
    {"left": page.drawString, "center": page.drawCentredString, "right": page.drawRightString}[align](x, y, content)


def fixed_line(page, x0, y0, x1, y1, color=GRID, line_width=0.5):
    page.setStrokeColor(HexColor(color))
    page.setLineWidth(line_width)
    page.line(x0, y0, x1, y1)


def calendar_indices(weeks):
    return sorted({0, *(idx for idx, week in enumerate(weeks[1:], 1)
                        if week[5:7] in ("04", "07", "10", "01") and week[:7] != weeks[idx - 1][:7]), len(weeks) - 1})


def axis_bounds(values):
    lo, hi = min(0, min(values, default=0)), max(0, max(values, default=0))
    if not hi > lo:
        return -1.0, 1.0, [-1, 0, 1]
    raw_step = (hi - lo) / 4
    scale = 10 ** floor(log10(raw_step))
    step = min(candidate * scale for candidate in (1, 2, 2.5, 5, 10) if candidate * scale >= raw_step)
    left, right = floor(lo / step), ceil(hi / step)
    return left * step, right * step, [i * step for i in range(left, right + 1)]


def loss_figure(path, series):
    page = canvas.Canvas(str(path), pagesize=(PAGE_WIDTH, 434), invariant=1)
    page.setTitle("Frozen primary comparison: weekly and cumulative forecast loss")
    page.setFillColor(HexColor("#FFFFFF"))
    page.rect(0, 0, PAGE_WIDTH, 434, fill=1, stroke=0)
    weeks = [row["target_week_start_utc"] for row in series]
    x0, x1 = 68, 566
    slot = (x1 - x0) / len(weeks)

    def position(i):
        return x0 + slot * (i + 0.5)

    label(page, 18, 414, "Kalman minus fixed OLS forecast loss", size=14, bold=True)
    label(page, 18, 397, "Positive differences favor fixed OLS on the paired weeks.", size=9, color=SUBDUED)
    raw = [row["paired_squared_loss_difference_bp2"] for row in series]
    total = [row["cumulative_paired_difference_bp2"] for row in series]
    for values, bottom, top, heading, bars in (
        (raw, 236, 365, "Weekly squared loss difference (thousand bp²)", True),
        (total, 72, 201, "Cumulative squared loss difference (thousand bp²)", False),
    ):
        scaled = [v / 1000 if v is not None else None for v in values]
        lo, hi, ticks = axis_bounds([v for v in scaled if v is not None])

        def y(value):
            return bottom + (top - bottom) * (value - lo) / (hi - lo)

        label(page, x0, top + 13, heading, size=9, bold=True)
        for tick in ticks:
            fixed_line(page, x0, y(tick), x1, y(tick), color=SUBDUED if tick == 0 else GRID)
            label(page, x0 - 5, y(tick) - 3, f"{tick:,.3f}".rstrip("0").rstrip("."),
                  size=8, color=SUBDUED, align="right")
        previous = None
        for i, value in enumerate(scaled):
            x = position(i)
            if value is None:
                page.setFillColor(HexColor(PALETTE["missing_input"]))
                page.rect(x - slot * 0.43, bottom, slot * 0.86, top - bottom, stroke=0, fill=1)
            elif bars:
                page.setFillColor(HexColor(ORANGE if value >= 0 else BLUE))
                endpoint, start = y(value), y(0)
                page.rect(x - slot * 0.35, min(endpoint, start), slot * 0.70,
                          max(abs(endpoint - start), 0.25), stroke=0, fill=1)
            elif previous is not None:
                fixed_line(page, position(i - 1), y(previous), x, y(value), color=BLUE, line_width=1.2)
            elif value is not None:
                page.setFillColor(HexColor(BLUE))
                page.circle(x, y(value), 1.15, fill=1, stroke=0)
            previous = value
        if not any(value is not None for value in values):
            label(page, (x0 + x1) / 2, (bottom + top) / 2, "No jointly scoreable weeks", size=11, bold=True, align="center")
    for index in calendar_indices(weeks):
        label(page, position(index), 55, weeks[index][:7], size=7.5, color=SUBDUED,
              align="right" if index == len(weeks) - 1 else "center")
    existing = [(week, v) for week, v in zip(weeks, raw) if v is not None]
    if existing:
        week, extreme = max(existing, key=lambda row: abs(row[1]))
        label(page, 18, 34, f"Largest absolute weekly contribution: {week}, {extreme:+,.1f} bp².", size=8, color=SUBDUED)
    label(page, 18, 19, f"{len(existing)} paired weeks. Gray marks weeks with no paired forecast loss. Dates are UTC target weeks.", size=8, color=SUBDUED)
    page.save()


def axis_ticks(values):
    lo, hi = min(0, min(values, default=0)), max(0, max(values, default=0))
    spread = max(abs(lo), hi, 1)
    anchors = [50, 100, 500, 1000, 5000, 10000, 50000, 100000, 500000, 1000000, 10**7, 10**8, 10**9]
    wanted = {0, lo, hi}
    wanted.update(anchor for anchor in anchors if anchor <= hi and anchor >= max(spread / 100, 50))
    wanted.update(-anchor for anchor in anchors if -anchor >= lo and anchor >= max(spread / 100, 50))
    return sorted(wanted)


def state_figure(path, methods, rows, attempted, reports):
    page = canvas.Canvas(str(path), pagesize=(PAGE_WIDTH, 445), invariant=1)
    page.setTitle("Forecast states and accepted language-model output distributions")
    page.setFillColor(HexColor("#FFFFFF"))
    page.rect(0, 0, PAGE_WIDTH, 445, fill=1, stroke=0)
    label(page, 18, 426, "Forecast states and language-model outputs", size=14, bold=True)
    label(page, 18, 405, "A. Status of scheduled forecasts", size=10, bold=True)
    x0, x1, top = 110, 570, 393
    weeks = [row["target_week_start_utc"] for row in rows]
    slot = (x1 - x0) / len(weeks)
    for row_index, method in enumerate(methods):
        yy = top - (row_index + 1) * 11
        label(page, x0 - 7, yy + 2, NAMES[method], size=8.2, align="right")
        for week_index, row in enumerate(rows):
            key = method, row["target_week_start_utc"]
            status = row["forecasts"][method]["status"] if attempted[key] else "not_attempted"
            page.setFillColor(HexColor(PALETTE[status]))
            page.rect(x0 + slot * week_index, yy, slot - 0.38, 9.7, stroke=0, fill=1)
    for index in calendar_indices(weeks):
        label(page, x0 + slot * (index + 0.5), 259, weeks[index][:7], size=7.5, color=SUBDUED,
              align="right" if index == len(weeks) - 1 else "center")
    legend = (("ok", "Accepted"), ("abstained", "Abstained"), ("invalid_response", "Invalid"),
              ("runtime_failure", "Runtime failure"), ("missing_input", "Missing input"), ("not_attempted", "Unattempted"))
    cursor = 21
    for state, name in legend:
        page.setFillColor(HexColor(PALETTE[state]))
        page.rect(cursor, 237, 8, 8, stroke=0, fill=1)
        label(page, cursor + 12, 237, name, size=8.4)
        cursor += 21 + page.stringWidth(name, "Helvetica", 8.4)

    label(page, 18, 214, "B. Frequency of accepted language-model predictions", size=10, bold=True)
    prediction_values = [item["value_bp"] for row in reports for item in row["distribution"]]
    ticks = axis_ticks(prediction_values)
    padding = max(0.20, (asinh(ticks[-1] / 100) - asinh(ticks[0] / 100)) * 0.07)
    low = asinh(ticks[0] / 100) - padding
    high = asinh(ticks[-1] / 100) + padding

    def scaled_x(value):
        return x0 + (x1 - x0) * (asinh(value / 100) - low) / (high - low)

    previous_x = float("-inf")
    for value in ticks:
        xx = scaled_x(value)
        if xx - previous_x >= 39:
            fixed_line(page, xx, 69, xx, 197, color=SUBDUED if value == 0 else GRID)
            label(page, xx, 54, f"{value:,}", size=7.5, color=SUBDUED, align="center")
            previous_x = xx
    for index, row in enumerate(reports):
        y = 185 - index * 25
        label(page, x0 - 7, y - 2, NAMES[row["method_id"]], size=8.2, align="right")
        if not row["distribution"]:
            label(page, x0 + 9, y - 2, "No accepted forecasts", size=8.2, color=SUBDUED)
        for item in row["distribution"]:
            page.setFillColor(HexColor(BLUE))
            page.circle(scaled_x(item["value_bp"]), y, 1.1 + 0.69 * sqrt(item["count"]), fill=1, stroke=0)
    label(page, 18, 31, "Accepted values in basis points on a symmetric asinh scale (scale parameter 100 bp).", size=8.2, color=SUBDUED)
    label(page, 18, 16, "Circle area indicates frequency. The report caption identifies the complete frequency ledger.", size=8.2, color=SUBDUED)
    page.save()


def main():
    parser = argparse.ArgumentParser(description="Build paper exhibits from the scored formal forecast ledger")
    parser.add_argument("root", type=Path, nargs="?")
    parser.add_argument("--run-dir", type=Path)
    params = parser.parse_args()
    root = params.run_dir or params.root
    if root is None or (params.run_dir is not None and params.root is not None):
        parser.error("provide a run directory once")
    rows, methods, score, attempted = load_inputs(root)
    h1, h3, common, support = coverage_and_support(rows, methods, score, attempted)
    series = loss_series(rows, score["primary_comparison"])
    h2 = {
        "primary": score["primary_comparison"], "secondary": score["online_kalman_vs_expanding_ols"],
        "all_model_common_dates": common,
        "primary_interval_unavailability": interval_unavailability(score["primary_comparison"]),
        "secondary_interval_unavailability": interval_unavailability(score["online_kalman_vs_expanding_ols"]),
        "protocol_sha256": score["protocol_sha256"], "ledger_sha256": score["ledger_sha256"],
    }
    h4, h5 = development_comparison(root, methods, rows, score, h1)
    out = root / "exhibits"
    out.mkdir(exist_ok=True)
    write_csv(out / "formal_position_scoring_support.csv", support, list(support[0]))
    write_csv(out / "formal_primary_weekly_loss.csv", series, list(series[0]))
    make_table_files(out, h1, h2, h3, h4, h5)
    loss_figure(out / "H1_weekly_and_cumulative_loss.pdf", series)
    state_figure(out / "H2_status_and_output_distribution.pdf", methods, rows, attempted, h4)
    write_json(out / "input_identity.json", {
        str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest()
        for path in (root / "ledger.json", root / "execution.jsonl", root / "score.json",
                     root / "development/archived_predictions.csv", root / "development/paper_results.json",
                     root / "deviations.json") if path.is_file()
    })
    print(f"Built H1-H5 tables and both figures from {len(rows)} weeks and {len(support)} positions.")


if __name__ == "__main__":
    main()
