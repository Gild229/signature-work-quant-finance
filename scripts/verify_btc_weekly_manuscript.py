"""Recompute and check the 23 tables and core claims in the weekly Bitcoin manuscript."""
import argparse
from collections import Counter
import csv
from datetime import datetime
from decimal import Decimal
from math import isclose
from hashlib import sha256
from itertools import zip_longest
import json
from pathlib import Path
import re
import statistics
import sys

if __package__:
    from . import recompute_btc_weekly_intervals as bootstrap
else:
    # Direct CLI, runpy and isolated (-I) invocations all use this script's sibling.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import recompute_btc_weekly_intervals as bootstrap

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diagnostics import reproduce as diagnostics

BASELINE = ROOT / "paper/verification/baseline.json"
BLOCKS = ROOT / "paper/verification/historical_intervals.json"
LIMITS = r"\subsection{Limits of the evidence}"
CONCLUSION = r"\section{Conclusion}"
BIB = r"\begin{thebibliography}"
SMOL3 = "smollm3_few_shot"
DEEP = "deepseek_r1_distill_qwen_1_5b"
QWEN = "qwen2_5_1_5b_instruct"
SMOL2 = "smollm2_1_7b_instruct"
PHI = "phi_3_mini_4k_instruct"
LLMS = [SMOL3, DEEP, QWEN, SMOL2, PHI]
STATS = ["zero", "training_mean", "expanding_mean", "fixed_ols", "online_kalman", "expanding_ols"]
REFERENCES = bootstrap.REFERENCES
VARIANTS = [DEEP, DEEP + "_reverse_examples", "deepseek_no_examples_original_prompt",
            "deepseek_no_examples_clean_prompt", "deepseek_required_integer"]
CONDITIONS = ["untouched", "untouched_repeat", "query_sign_inversion",
              "early_examples_reversed", "final_label_sign_inversion"]
TABLE = re.compile(r"\\begin\{(table|localtable)\}(.*?)\\end\{\1\}", re.S)
EXEMPT = re.compile(r"\\subsection\{Limits of the evidence\}.*?(?=\\section\{Conclusion\})"
                    r"|\\begin\{thebibliography\}.*?\\end\{thebibliography\}", re.S)

def read_json(path):
    return json.loads(path.read_bytes())


def between(text, start, end):
    if text.count(start) != 1:
        raise ValueError(f"Expected one {start!r}")
    tail = text.split(start, 1)[1]
    if end not in tail:
        raise ValueError(f"Missing closing marker {end!r}")
    return tail.split(end, 1)[0]


def cell_rows(text):
    """Booktabs rows can wrap across source lines or contain shortstack line breaks."""
    rows = re.split(r"\\\\\s*(?:\n|$)", text.strip())
    if rows.pop() != "":
        raise ValueError("Unterminated table row")
    return [[re.sub(r"\s+", " ", cell.strip()) for cell in row.split("&")] for row in rows]


def tables(path):
    result = {}
    for _, block in TABLE.findall(uncomment(path.read_text(encoding="utf-8"))):
        labels = re.findall(r"\\label\{tab:([^}]+)\}", block)
        if len(labels) != 1 or labels[0] in result:
            raise ValueError(f"Missing or duplicate table label {labels}")
        inputs = re.findall(r"\\input\{([^}]+)\}", block)
        body = block
        if inputs:
            if len(inputs) != 1 or not re.fullmatch(r"exhibits/[\w-]+\.tex", inputs[0]):
                raise ValueError(f"tab:{labels[0]} invalid table input {inputs}")
            body = uncomment((path.parent / inputs[0]).read_text(encoding="utf-8"))
        # The diagnostic tables use an extra midrule to separate row groups.
        content = between(body, r"\toprule", r"\bottomrule")
        header, data = content.split(r"\midrule", 1)
        result[labels[0]] = (inputs, cell_rows(header), cell_rows(data.replace(r"\midrule", "")))
    return result


def uncomment(text):
    return re.sub(r"(?<!\\)%[^\n]*", "", text)


def num(value):
    return f"{value:,.2f}"


def pct(value):
    return f"{100 * value:.1f}"


def interval(pair):
    return "[" + ", ".join(map(num, pair)) + "]"


def development_tables(paper, audit, stats, models):
    result = {}
    main = []
    for key in STATS + ["fixed_plus56", "fixed_plus304"] + LLMS:
        if key in paper["main_table"]:
            row = paper["main_table"][key]
            rm, ma, r2 = row["rmse_bp"], row["mae_bp"], row["r2_vs_matched_reference"]
        else:
            row = audit["all_104_weeks_metrics"][key]
            rm, ma, r2 = row["rmse_bps"], row["mae_bps"], row["r2_vs_train_mean"]
        main.append([num(rm), num(ma), f"{r2:.4f}"])
    result["weekly-main"] = main

    archive = {key: row["archive"] for key, row in audit["comparison_by_variant"].items()}
    ablations = []
    for key in VARIANTS + ["zero", "training_mean", "fixed_ols", "online_kalman"]:
        row = audit["archive_common_numeric_support"]["all_variant_metrics_on_common_numeric_weeks"][key]
        n = archive[key]["statuses"]["ok"] if key in archive else paper["main_table"][key]["n"]
        errors = [row[k] for k in ("rmse_bps", "mae_bps")]
        if key == "deepseek_no_examples_original_prompt":
            values = [rf"\({v / 1e7:.4f}\times 10^7\)" for v in errors]
        else:
            values = list(map(num, errors))
        ablations.append([n, *values])
    result["deepseek"] = ablations

    splits = stats["existing_calibration_origin_sensitivity"]["splits"]
    result["btc-split-sensitivity"] = [
        [row["calibration_weeks"], *[num(row[k + "_rmse_bp"]) for k in ("fixed_ols", "expanding_ols", "kalman")]]
        for _, row in sorted(splits.items())]
    grid = stats["training_only_sensitivity"]
    fits = [grid["results"][ratio] for ratio in sorted(grid["results"], key=float)]
    fits += [grid["controls"][key] for key in REFERENCES]
    result["q-sensitivity"] = [[num(row["rmse_bp"]), num(row["prediction_sd_bp_ddof0"])] for row in fits]
    contrasts = stats["bootstrap"]["original_contrasts"]
    result["block-sensitivity"] = [
        [interval(contrasts[key]["intervals_by_block_weeks"][str(block)]) for key in REFERENCES]
        for block in (2, 4, 8)]
    concentration = []
    for key in [SMOL3, QWEN, SMOL2, PHI, *VARIANTS]:
        row = archive[key]
        concentration.append([*[row["statuses"][status] for status in ("ok", "abstained", "invalid_response")],
                              row["unique_numeric"], ", ".join(f"{v:,}" for v in row["modes_bps"]),
                              pct(row["mode_share_of_numeric"])])
    result["llm-concentration"] = concentration
    result["fresh-mismatch"] = [[row["target_week_start_utc"], f"{row['archive'][1]:,}", f"{row['fresh'][1]:,}"]
                                for row in audit["changes"]]
    weights = []
    for method in LLMS:
        profile = models[method]
        revision = profile["revision"]
        url = f"https://huggingface.co/{profile['repository']}/tree/{revision}"
        weights.append([rf"\href{{{url}}}{{\texttt{{{revision[:8]}}}}}", "MIT" if method == PHI else "Apache-2.0",
                        num(profile["elapsed_seconds"])])
    result["weights"] = weights
    return result


def historical_tables(score, blocks, controls, paper, audit, bundle, runs):
    ledger = read_json(bundle / "paper/ledger.json")["rows"]
    attempts = Counter()
    with (bundle / "paper/execution_attempts.jsonl").open() as events:
        for line in events:
            event = json.loads(line)
            attempts[event["method_id"]] += event["attempted"]
    coverage, accuracy, periods = [], [], []
    for key in STATS + LLMS:
        method = score["methods"][key]
        p = method["paired_vs_frozen_training_mean"]
        states = Counter(row["forecasts"][key]["status"] for row in ledger)
        coverage.append([len(ledger), attempts[key], *[states[s] for s in (
            "ok", "abstained", "invalid_response", "runtime_failure", "missing_input")],
            score["weeks_with_realized_return"], method["scoreable_with_outcome_weeks"], p["n"]])
        accuracy.append([p["n"], num(p["rmse_bp"]), num(p["mae_bp"]), f"{p['r2_vs_matched_reference']:.4f}",
                         pct(method["valid_forecast_coverage"])])
        dev = paper["main_table"][key]
        periods.append([dev["n"], p["n"], num(dev["rmse_bp"]), num(p["rmse_bp"]),
                        pct(dev["coverage"]), pct(method["valid_forecast_coverage"])])
    result = {"hist-coverage": coverage, "hist-method-paired": accuracy, "period-comparison": periods}
    contrasts = [blocks["comparisons"][key] for key in REFERENCES]
    pairs = [[num(row["mean_difference_bp_squared"]) for row in contrasts]]
    for block in (blocks["prespecified_block_weeks"], *blocks["post_hoc_block_weeks"]):
        pairs.append([interval(row["nominal_95_percent_interval_bp_squared"][str(block)]) for row in contrasts])
    result["hist-paired"] = pairs

    conc, comparison = [], []
    for row in read_json(bundle / "paper/exhibits/H4_llm_output_diagnostics.json"):
        conc.append([row["accepted"], row["unique"], "/".join(map(str, row["modes_bps"])),
                     pct(row["mode_share"]), pct(row["first_demo_share"]), pct(row["last_demo_share"]),
                     f"{row['minimum_bp']} to {row['maximum_bp']}"])
        dev = audit["comparison_by_variant"][row["method_id"]]["archive"]
        comparison.append([dev["unique_numeric"], row["unique"], pct(dev["mode_share_of_numeric"]), pct(row["mode_share"])])
    result["hist-concentration"] = conc
    result["period-concentration"] = comparison
    shifts, errors = [], []
    for key in CONDITIONS:
        row = controls[key]
        counts = row["counts_at_demonstration_values_bps"]
        shifts.append([row["attempted"], row["accepted_count"], row["status_or_bp_changes"],
                       row["common_numeric_with_untouched"], num(row["mean_absolute_delta_bp"]), counts["-56"], counts["56"]])
        common = row["common_score"]
        errors.append([common["n"], num(common["rmse_bp"]), num(common["mae_bp"])])
    result["mechanism"] = shifts
    result["mechanism-accuracy"] = errors
    lineage = []
    for run in runs:
        start, end = run["recorded_client_first_dispatch_to_last_reply_utc"] or run["raw_server_created_range_utc"]
        date = datetime.fromisoformat(start)
        span = f"{date.day}~{date:%b} {start[11:19]}--{end[11:19]}"
        lineage.append([run["purpose"], span, num(run["rmse_bp"]), run["changed_weeks_vs_original"],
                        rf"\texttt{{{run['prediction_ledger_sha256'][:8]}}}"])
    result["deepseek-lineage"] = lineage
    timings = read_json(bundle / "paper/control_receipt_timing.json")["per_condition"]
    result["control-receipt-timing"] = [
        [timings[key]["display_condition"], *[timings[key][k][11:23] for k in (
            "receipt_created_at_utc", "first_dispatch_utc", "last_response_observed_utc")],
         timings[key]["recorded_runner_path_sha256"][:8]] for key in CONDITIONS]
    return result


def compare_cells(label, kind, expected, actual, headers, row_names):
    for i, (wanted, found) in enumerate(zip_longest(expected, actual, fillvalue=[])):
        row = row_names[i] if i < len(row_names) else f"extra row {i + 1}"
        for j, (left, right) in enumerate(zip_longest(wanted, found, fillvalue="<missing>")):
            if str(left) != right:
                column = headers[j] if j < len(headers) else f"extra column {j + 1}"
                raise ValueError(f"tab:{label} {kind} row {row!r}, column {j + 1} ({column}): "
                                 f"expected {left!r}, actual {right!r}")


def verify_tables(tex, expected, numeric_row_labels, schema):
    actual = tables(tex)
    if set(schema) != set(expected) or set(actual) != set(expected):
        raise ValueError(f"Table labels differ: missing {sorted(expected.keys() - actual.keys())}, "
                         f"extra {sorted(actual.keys() - expected.keys())}")
    if list(actual) != list(schema):
        raise ValueError("Table order differs from the manuscript schema")
    for label, values in expected.items():
        source, header = schema[label]["inputs"], schema[label]["header"]
        real_source, real_header, real_rows = actual[label]
        if source != real_source:
            raise ValueError(f"tab:{label} expected input {source}, actual {real_source}")
        columns = header[0]
        compare_cells(label, "header", header, real_header, columns, ["head"])
        # The schema supplies display names only. Scores come from the archived data.
        names = numeric_row_labels.get(label, schema[label]["row_names"])
        wanted = [[name, *data] for name, data in zip(names, values, strict=True)]
        compare_cells(label, "data", wanted, real_rows, columns, names)


def diagnostic_tables(dev, hist):
    """Build the numeric cells for Tables 10–14, preserving displayed signs and precision."""
    def columns(a, b):
        return [[rf"\({x:.2f}\)" if x < 0 else f"{x:.2f}" if isinstance(x, float) else str(x)
                 for x in pair] for pair in zip(a, b, strict=True)]

    same = [r for r in dev if r["c_base"] == 56]
    other = [r for r in dev if r["c_base"] != 56]
    return {
        "adjustment-direction": columns(diagnostics.adjustment_counts(hist, "fixed_ols"),
                                        diagnostics.adjustment_counts(hist, "expanding_ols")),
        "constant-periods": columns(diagnostics.levels(dev), diagnostics.levels(hist)),
        "control-conditional": [diagnostics.prompt_changes("", group)[1:] for group in (same, other, dev)],
        "deepseek-vs-constant": columns(diagnostics.deviations(dev), diagnostics.deviations(hist)),
        "deepseek-week-omission": [[num(a), num(b)] for _, a, b in diagnostics.reversals(hist)],
    }


def check_diagnostic_claims(text, dev, hist, score, stats, paper):
    def prose(start, end):
        return plain_claims(TABLE.sub("", between(text, start, end)))

    abstract = prose(r"\begin{abstract}", r"\end{abstract}")
    intro = prose(r"\section{Introduction}", r"\section{Background and Related Work}")
    diagnostics_text = prose(r"\section{Additional Diagnostic Analyses}", r"\section{Discussion}")
    discussion = prose(r"\section{Discussion}", LIMITS)
    conclusion = prose(CONCLUSION, BIB)
    entry = score["primary_comparison"]
    fixed = num(entry["reference_rmse_bp"])
    kalman = num(entry["rmse_bp"])
    expanding = num(score["methods"]["expanding_ols"]["paired_vs_frozen_training_mean"]["rmse_bp"])
    order = paper["deepseek_example_order_diagnostic"]
    first, last = order["reversed_last_demo_bp"], order["original_last_demo_bp"]
    n_dev, n_hist = len(dev), len(hist)
    if any(r["smollm2"] != first or r["reverse_eight"] != first for r in dev):
        raise ValueError("Development forecasts do not match the first example")
    if sum(r["deepseek"] == last for r in dev) != order["original_matches_last_demo"]:
        raise ValueError("Original development forecast matches differ from archived scores")
    smol = diagnostics.score(dev, "smollm2")
    if not isclose(smol, min(paper["main_table"][k]["rmse_bp"] for k in LLMS), rel_tol=1e-12):
        raise ValueError("SmolLM2 is not the lowest-RMSE development LLM")
    omitted = list(diagnostics.reversals(hist))[1:]
    if len(omitted) != 2:
        raise ValueError("Expected two historical ranking reversals")
    different, lower, _, rmse, constant, mae, constant_mae = diagnostics.deviations(hist)
    delta = num(constant - rmse)
    if rmse >= constant or mae <= constant_mae:
        raise ValueError("DeepSeek ranks must differ between RMSE and MAE")
    require_claim("Abstract", abstract, f"During the {n_hist}-week historical evaluation, the root mean squared "
                  f"error (RMSE) was {fixed} basis points for fixed-coefficient ordinary least squares "
                  f"(OLS) and {kalman} basis points for the Kalman filter at the prespecified variance ratio.")
    require_claim("Abstract", abstract, f"SmolLM2 achieved the lowest RMSE during a {n_dev}-week development period.")
    require_claim("Abstract", abstract, f"Bitcoin would rise by {first / 100:.2f}% the following week")
    require_claim("Abstract", abstract, f"In {n_hist - different} of the {n_hist} historical weeks, DeepSeek's "
                  f"forecast matched the return in the final fixed prompt example, {last:+d} basis points.")
    require_claim("Abstract", abstract, f"Its departures in the other {different} weeks lowered the full-period "
                  f"RMSE by {delta} basis points relative to predicting {last:+d} every week.")
    require_claim("Abstract", abstract, "Omitting either of two individual weeks reversed the RMSE ranking.")
    require_claim("Introduction", intro, f"prespecified variance ratio of q/R={stats['q_provenance']['ratio']}.")
    # The manuscript footnote specifies differences of the rounded RMSEs in Table 6.
    require_claim("Introduction", intro, f"over these {n_hist} weeks is {Decimal(kalman) - Decimal(fixed)} "
                  "basis points lower than that of the Kalman filter.")
    require_claim("Introduction", intro, f"its RMSE was only {Decimal(expanding) - Decimal(fixed)} basis points "
                  "higher than that of the fixed-coefficient OLS.")
    require_claim("Introduction", intro, f"first example's return of {first:+d} basis points reproduced every one")
    require_claim("Introduction", intro, f"For {order['original_matches_last_demo']} of those {n_dev} weeks, "
                  "DeepSeek predicted the same return as in the last example.")

    correct, overshot, _, _ = diagnostics.adjustment_counts(hist, "fixed_ols")
    require_claim("§8.1", diagnostics_text, "I subtracted its forecast from the Kalman filter's forecast")
    require_claim("§8.1", diagnostics_text, f"correct direction in {correct + overshot} of those weeks, "
                  f"but the absolute forecast error was reduced in only {correct}")
    sd_f, sd_e, sd_k = [statistics.pstdev(r[k] for r in hist) for k in ("fixed_ols", "expanding_ols", "kalman")]
    require_claim("§8.1", diagnostics_text, f"were {num(sd_f)} and {num(sd_e)} basis points, respectively.")
    require_claim("§8.1", diagnostics_text, f"reached {num(sd_k)} basis points, approximately {sd_k / sd_f:.1f} times")
    mean = statistics.fmean(r["realized"] for r in dev)
    training, = {r["training_mean"] for r in dev + hist}
    threshold = (training + first) / 2
    require_claim("§8.2", diagnostics_text, f"average weekly return was {num(mean)} basis points, "
                  f"compared to an average return of {num(training)} basis points")
    require_claim("§8.2", diagnostics_text, f"dividing point is {num(threshold)} basis points, "
                  f"only {num(mean - threshold)} basis points lower")
    count = sum(r["smollm2"] == first for r in hist)
    require_claim("§8.2", diagnostics_text, f"predicted {first} basis points for {count} out of the {n_hist} weeks")
    gap = diagnostics.score(hist, "smollm2") - diagnostics.score(hist, first)
    require_claim("§8.2", diagnostics_text, f"fixed prediction of {first} basis points is only {num(gap)} basis points")
    matched = [r for r in dev if r["c_base"] == last]
    others = [r for r in dev if r["c_base"] != last]
    if any(r["reverse_seven"] != last for r in dev):
        raise ValueError("The first-seven reversal must reproduce the final example")
    require_claim("§8.3", diagnostics_text, f"unchanged in the {len(matched)} weeks when C-BASE predicted "
                  f"{last} basis points and changed the forecasts to {last} basis points in the remaining {len(others)} weeks")
    x, y = [sum(r["query_flip"] != r["c_base"] for r in group) for group in (matched, others)]
    require_claim("§8.3", diagnostics_text, f"predictions change for {x} weeks in the first group and for {y} weeks in the second group.")
    require_claim("§8.3", diagnostics_text, f"{pct(len(others) / n_dev)}% of the total development period sample, "
                  f"it accounts for {y} of the {x + y} forecast changes")
    count, _, worse, *_ = diagnostics.deviations(dev)
    require_claim("§8.3", diagnostics_text, f"in {worse} out of the {count} weeks when DeepSeek's predictions deviated")
    require_claim("§8.3", diagnostics_text, f"reduced the absolute prediction error in {lower} of the {different} weeks")
    require_claim("§8.3", diagnostics_text, f"Its overall RMSE is {delta} basis points lower than that of the "
                  "constant benchmark, but its MAE is still slightly higher")
    dates = [datetime.fromisoformat(day) for day, _, _ in omitted]
    one, two = [f"{d:%B} {d.day}, {d.year}" for d in dates]
    require_claim("§8.3", diagnostics_text, f"Of all {n_hist} calculations, the RMSE rankings for the two methods "
                  f"reversed only when either the week beginning {one}, or the week beginning {two}, was excluded")
    ledger = {r["week"]: r for r in hist}
    a, b = [ledger[day] for day, _, _ in omitted]
    prediction, = {int(r["deepseek"]) for r in (a, b)}
    require_claim("§8.3", diagnostics_text, f"were {num(a['realized'])} and {num(b['realized'])} basis points, "
                  f"respectively, while DeepSeek predicted {prediction} basis points for both weeks.")
    require_claim("Discussion", discussion, f"SmolLM2's constant forecast of {first:+d} basis points")
    require_claim("Discussion", discussion, f"from {last:+d} basis points to {prediction} basis points, "
                  f"the absolute forecast error reduction from this adjustment will always be {last - prediction} basis points")
    require_claim("Conclusion", conclusion, "did not improve accuracy relative to fixed OLS.")
    require_claim("Conclusion", conclusion, "SmolLM2 and DeepSeek achieved competitive forecast errors with "
                  "predictions that frequently matched historical examples in their prompts.")


GRAPHICS = re.compile(r"\\includegraphics\*?\s*(?:\[[^\]]*\]\s*)?\{([^{}]+)\}")


def verify_graphics(tex, text, graphics_sha256):
    names = GRAPHICS.findall(text)
    if len(names) != len(re.findall(r"\\includegraphics\b", text)):
        raise ValueError("Unrecognized includegraphics path")
    for name in names:
        path = tex.parent / name
        if not path.resolve().is_relative_to(tex.parent.resolve()) or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing or invalid includegraphics file: {name}")
        if sha256(path.read_bytes()).hexdigest() != graphics_sha256.get(name):
            raise ValueError(f"Changed includegraphics file: {name}")
    if names != list(graphics_sha256):
        raise ValueError(f"Unexpected includegraphics list: {names}")


def plain_claims(source):
    """Retain signs, punctuation and words, removing only TeX layout around numbers."""
    for token in (r"\(", r"\)", "$", r"\allowbreak", r"\,"):
        source = source.replace(token, "")
    source = source.replace("{,}", ",").replace(r"\%", "%").replace("~", " ")
    return " ".join(source.split())


def require_claim(section, passage, phrase):
    if passage.count(phrase) != 1:
        raise ValueError(f"{section}: expected one occurrence of {phrase!r}, actual {passage.count(phrase)}")


def verify_controls(passage, controls, dev, bundle):
    # Re-pair the actual weekly responses to the first control, never to D-ARCH.
    with (bundle / "paper/verification/control_predictions.csv").open(newline="") as file:
        positions = list(csv.DictReader(file))

    def series(name):
        rows = [r for r in positions if r["condition"] == name]
        forecasts = {r["target_week_start_utc"]: int(r["prediction_bps"]) for r in rows if r["status"] == "ok"}
        if len(rows) != dev or len(forecasts) != dev:
            raise ValueError(f"Controls: incomplete or duplicate weeks for {name}")
        return forecasts

    base = series("untouched")
    variants = {name: series(name) for name in CONDITIONS[1:]}
    changes = []
    for name, other in variants.items():
        if other.keys() != base.keys():
            raise ValueError(f"Controls: calendar differs from C-BASE for {name}")
        changes.append(sum(value != base[day] for day, value in other.items()))
        if changes[-1] != controls[name]["status_or_bp_changes"]:
            raise ValueError(f"Controls: {name} changes differ from C-BASE pairing")
    repeat, query, order, label = changes
    new_label, = controls["final_label_sign_inversion"]["modal_values_bps"]
    flipped = variants["final_label_sign_inversion"]
    if sum(v == new_label and v != base[d] for d, v in flipped.items()) != label:
        raise ValueError("Controls: changed answers do not all match the new label")
    wording = passage.replace("changed one forecast", "changed 1 forecast").replace("changed nine.", "changed 9.")
    require_claim("Controls", wording, f"DeepSeek's five experiments each cover the same {dev}-week development period")
    require_claim("Controls", wording, "uses the initial, unmodified control experiment as a reference.")
    require_claim("Controls", wording, "The third intervention changes only the return in the final example "
                  f"from {-new_label:+d} to {new_label:+d} basis points, preserving the position and feature values")
    require_claim("Controls", wording, f"After checking all {dev * 3} requests one by one, it was found that, "
                  "compared with C-BASE, the archived request content only differed in the fields specified by "
                  "each intervention, while the recorded inference settings were completely identical.")
    for key, phrase in [("query_sign_inversion", "Reversing the signs of all three current-week features yielded an RMSE of"),
                        ("untouched", "Without any such modification, the RMSE was"),
                        ("final_label_sign_inversion", "reversing the sign of the return in the final example increased the RMSE to")]:
        require_claim("Controls", wording, f"{phrase} {num(controls[key]['common_score']['rmse_bp'])} basis points")
    require_claim("Controls", wording, f"Every session returned an accepted number on all {dev} weeks. "
                  f"Identical requests changed {repeat} forecast. Reversing the query signs changed {query}, "
                  f"and reversing the first seven examples changed {order}.")
    require_claim("Controls", wording, f"The reordered prompt produced {-new_label:+d} bp on all {dev} weeks.")
    require_claim("Controls", wording, f"Flipping just the final label moved {label} forecasts to its new value "
                  f"of {new_label:+d} bp, the largest count of changes relative to the unmodified run "
                  "among the four sessions using the same eight examples.")
    require_claim("Controls", wording, "the three repeats differed from the original archive on one to three weeks")


def verify_results(text, paper, stats, controls, blocks, bundle, evidence):
    def prose(start, end):
        return plain_claims(TABLE.sub("", between(text, start, end)))

    design = prose(r"\subsection{Evaluation design}", r"\subsection{Main development results}")
    development = prose(r"\subsection{Main development results}", r"\subsection{DeepSeek prompt sensitivity}")
    prompt = prose(r"\subsection{DeepSeek prompt sensitivity}", r"\subsection{Sensitivity to the calibration date}")
    primary = prose(r"\subsection{Coverage and primary comparison}", r"\subsection{All methods and forecast behavior}")
    historical = prose(r"\subsection{All methods and forecast behavior}", r"\section{Development-Sample Prompt Controls}")
    interventions = prose(r"\section{Development-Sample Prompt Controls}", r"\section{Additional Diagnostic Analyses}")
    protocol = between(text, r"\section{Frozen Protocol for the Historical Evaluation}",
                       r"\section{Additional statistical diagnostics}")
    note = plain_claims(between(text, r"\label{tab:hist-paired}", r"\end{table}"))
    draws, seed = f"{bootstrap.DRAWS:,}", bootstrap.SEED
    dev = paper["main_table"][SMOL2]["n"]
    hist = blocks["n_paired_weeks"]
    require_claim("Evaluation design", design, "subtracted the squared error of the OLS model from that of the Kalman filter.")
    require_claim("Evaluation design", design, "A positive average favors fixed OLS, while a negative average favors the Kalman filter")
    require_claim("Evaluation design", design, f"four-week blocks, {draws} resamples and seed {seed}")
    require_claim("Evaluation design", design, "The 2.5th and 97.5th percentiles")
    require_claim("Evaluation design", design, "block lengths of two weeks and eight weeks")
    require_claim("Table 5 bootstrap seed", note, f"Each nominal 95% percentile interval uses {draws} circular "
                  f"moving-block draws of the same {hist} paired weekly losses, with the seed reset to {seed} for each interval.")
    require_claim("Appendix B bootstrap seed", plain_claims(protocol),
                  f"95% percentile interval uses {draws} circular four-week block draws with seed {seed} and requires")
    formula = between(protocol, r"\[", r"\]")
    expected_formula = (r"d_w=\bigl[10^4(\widehaty_{\mathrm{Kalman},w}-y_w)\bigr]^2-"
                        r"\bigl[10^4(\widehaty_{\mathrm{OLS},w}-y_w)\bigr]^2.")
    if "".join(formula.split()) != expected_formula:
        raise ValueError("Appendix B paired loss formula must subtract fixed OLS loss from Kalman loss")
    require_claim("Appendix B", protocol, "A negative average favors Kalman.")

    def bounds(values):
        return "[" + ",".join(map(num, values)) + "]"

    fixed, expanding = [stats["bootstrap"]["original_contrasts"][k] for k in REFERENCES]
    dev_gap = num(fixed["mean_paired_loss_difference_bp_squared"])
    require_claim("Development §5.2", development, rf"On the {dev} common weeks in Table \ref{{tab:weekly-main}}, "
                  f"Kalman averaged {dev_gap} squared basis points more loss than fixed OLS.")
    require_claim("Development §5.2", development, "The nominal 95% paired interval spans zero: "
                  f"{bounds(fixed['intervals_by_block_weeks']['4'])}.")
    require_claim("Development §5.2", development, "Expanding OLS took in the same new returns as Kalman "
                  f"and posted an RMSE of {num(paper['main_table']['expanding_ols']['rmse_bp'])} bp.")
    require_claim("Development §5.2", development, "Against this updating comparator, Kalman's excess mean squared "
                  f"error was {num(expanding['mean_paired_loss_difference_bp_squared'])} squared basis points, "
                  f"with a nominal interval of {bounds(expanding['intervals_by_block_weeks']['4'])} for the exploratory contrast.")
    order = paper["deepseek_example_order_diagnostic"]
    first, last = order["reversed_last_demo_bp"], order["original_last_demo_bp"]
    require_claim("Development §5.2", development, f"SmolLM2 repeated the first label, {first:+d} bp, every week. "
                  f"Fixing the forecast at {first:+d} bp gives exactly the same weekly errors and shares the lowest RMSE, "
                  "although both the fixed and expanding means had lower MAE than the model.")
    require_claim("Development §5.2", development, "The paired mean squared error interval against the fixed training mean spans zero.")
    require_claim("Development §5.2", development, f"repeats the last label in the original prompt, {last:+d} bp.")
    require_claim("Development §5.3", prompt, f"In the original order, {order['original_matches_last_demo']} of "
                  f"{dev} answers matched the last label. In reverse order all {order['reversed_matches_last_demo']} "
                  f"answers matched the new last label, {first:+d} bp.")

    fixed, expanding = [blocks["comparisons"][k] for k in REFERENCES]
    lower, upper = fixed["nominal_95_percent_interval_bp_squared"]["4"]
    if lower <= 0 or upper <= lower:
        raise ValueError("Historical §6.2: primary interval must lie above zero")
    require_claim("Historical §6.2", primary, f"Across {hist} paired weeks Kalman's mean squared error exceeded "
                  f"fixed OLS by {num(fixed['mean_difference_bp_squared'])} squared bp.")
    require_claim("Historical §6.2", primary, f"The nominal 95% interval stayed above zero: {bounds((lower, upper))}.")
    require_claim("Historical §6.2", primary, f"On the {dev} development weeks the gap was {dev_gap} squared bp, "
                  "but the corresponding interval crossed zero.")
    require_claim("Historical §6.2", primary, f"Kalman averaged {num(expanding['mean_difference_bp_squared'])} "
                  f"squared bp more loss over their {hist} pairs, with a nominal 95% interval of "
                  f"{bounds(expanding['nominal_95_percent_interval_bp_squared']['4'])} for this descriptive contrast.")
    require_claim("Historical §6.2", primary, f"Both loss contrasts had intervals wholly above zero when the post hoc "
                  f"check resampled the same {hist} weeks in two- or eight-week blocks")
    rows = read_json(bundle / "paper/ledger.json")["rows"]
    dates, losses = bootstrap.paired_losses(rows)
    largest = max(zip(dates, losses["fixed_ols"], strict=True), key=lambda item: abs(item[1]))
    day = datetime.fromisoformat(largest[0])
    require_claim("Historical §6.2", primary, f"The week of {day.day} {day:%B %Y} had the largest absolute "
                  f"difference, {num(abs(largest[1]))} squared bp.")
    total = hist * (len(LLMS) + len(STATS))
    require_claim("Historical §6.2", primary, f"The calendar called for {total} method--week forecasts. "
                  f"All {total} ran, including {hist * len(LLMS)} LLM requests, and all {hist} returns were observable.")

    verified = evidence["verified_raw_llm"]
    stops = sum(row["finish_reason_counts"]["stop"] for row in verified.values())
    longest = max(row["max_completion_tokens"] for row in verified.values())
    require_claim("Historical §6.2", primary, "the ledger count 0 abstentions, 0 invalid responses, 0 runtime failures "
                  "and 0 missing inputs. With 0 missing outcomes, every position had a score.")
    require_claim("Historical §6.2", primary, rf"All {stops} LLM replies ended with \texttt{{stop}}, "
                  f"the longest taking at most {longest} completion tokens.")
    require_claim("Historical §6.2", primary, "plots Kalman minus fixed OLS squared error week by week and cumulatively.")
    require_claim("Historical §6.2", primary, f"For each of the original {len(LLMS) + len(STATS)} methods")

    labels = evidence["smollm2_training_labels_bps"]
    values = Counter(row["forecasts"][SMOL2]["prediction_bps"] for row in rows)
    if len(labels) != 8 or labels[0] != first or set(values) != {first, labels[4]} or len(values) != 2:
        raise ValueError("Historical §6.3: SmolLM2 values must match the first and fifth training labels")
    require_claim("Historical §6.3", historical, f"SmolLM2 returned {first:+d} bp throughout development. "
                  f"Its only two forecast values over the {hist} historical weeks, {first:+d} and {labels[4]:+d} bp, "
                  "matched the first and fifth labels in the eight training examples.")
    require_claim("Figure 2", between(text, r"\includegraphics[width=\linewidth]{exhibits/H2_status_and_output_distribution.pdf}",
                                      r"\label{fig:hist-status}"), r"\path{exhibits/H4_llm_output_diagnostics.json}")
    require_claim("Development §5.2", development, "Original-order DeepSeek scored "
                  f"{num(paper['main_table'][DEEP]['rmse_bp'])} bp on RMSE.")
    constant = evidence["llm_revision"]["all_104_weeks_metrics"]["fixed_plus56"]["rmse_bps"]
    require_claim("Development §5.2", development, f"The terminal-label constant scored {num(constant)} bp.")
    y = [r["realized_return"] * 10000 for r in rows]
    deep = [r["forecasts"][DEEP]["prediction_bps"] for r in rows]
    rmse = statistics.fmean((a - b) ** 2 for a, b in zip(y, deep, strict=True)) ** 0.5
    zero = statistics.fmean(a ** 2 for a in y) ** 0.5
    require_claim("Historical §6.3", historical, f"Zero return had the lowest RMSE, {num(zero)} bp. "
                  f"Original-order DeepSeek scored {num(rmse)} bp. That left its RMSE {num(rmse - zero)} bp above the "
                  f"zero-return benchmark, and {deep.count(last)} of its {hist} forecasts matched the last demonstration label, {last:+d} bp.")
    require_claim("Historical §6.3", historical, "The deviation log contains no exceptions.")
    verify_controls(interventions, controls, dev, bundle)
    appendix = prose(r"\section{Reproducibility}", r"\subsection{Checkpoints and compute environment}")
    require_claim("Appendix A", appendix, r"\path{SW_Weekly_Final_Draft_2026-12-10.zip} is the original "
                  "frozen evidence archive released on 10 December 2026.")
    if paper["archived_series"] != 9 or paper["archived_prediction_rows"] != 9 * dev:
        raise ValueError("Appendix A: expected nine complete LLM series")
    require_claim("Appendix A", appendix, r"\path{development/archived_predictions.csv} records nine LLM forecast "
                  "series, while separate calculations supply the statistical baselines and constant controls.")
    require_claim("Appendix A", appendix, r"Table \ref{tab:control-receipt-timing}")


def verify(tex, bundle=ROOT, baseline=BASELINE, block_results=BLOCKS):
    raw = tex.read_bytes()
    reference = read_json(baseline)
    limits = between(raw, LIMITS.encode(), CONCLUSION.encode())
    if sha256(limits).hexdigest() != reference["limits_sha256"]:
        raise ValueError("Limits of the evidence differs from the approved text (byte comparison)")
    text = uncomment(raw.decode("utf-8"))
    sources = []
    for name in dict.fromkeys(re.findall(r"\\input\{(exhibits/[\w-]+\.tex)\}", text)):
        sources.append(uncomment((tex.parent / name).read_text(encoding="utf-8")))
    graphics_sources = "\n".join([text, *sources])
    verify_graphics(tex, graphics_sources, reference["graphics_sha256"])
    blocks = bootstrap.recompute(bundle)
    score = read_json(bundle / "paper/formal_score.json")
    paper = read_json(bundle / "paper/development_scores.json")
    evidence = read_json(bundle / "paper/verification/evidence.json")
    audit = evidence["llm_revision"]
    stats = evidence["statistical_revision"]
    controls = evidence["conditions"]
    expected = development_tables(paper, audit, stats, evidence["models"])
    expected.update(historical_tables(score, blocks, controls, paper, audit, bundle, evidence["runs"]))
    splits = stats["existing_calibration_origin_sensitivity"]["splits"]
    grid = stats["training_only_sensitivity"]["results"]
    numeric_row_labels = {
        "btc-split-sensitivity": sorted(splits),
        "q-sensitivity": [rf"\({ratio}\)" for ratio in sorted(grid, key=float)] + ["Fixed OLS", "Expanding OLS"],
        "block-sensitivity": list(map(str, sorted(stats["bootstrap"]["blocks_weeks"]))),
        "hist-paired": ["Mean difference", f"{blocks['prespecified_block_weeks']} weeks (prespecified)",
                        *[f"{n} weeks (post hoc)" for n in blocks["post_hoc_block_weeks"]]],
    }
    dev, hist = diagnostics.datasets(bundle / "diagnostics")
    expected.update(diagnostic_tables(dev, hist))
    omissions = list(diagnostics.reversals(hist))[1:]
    omitted = [datetime.fromisoformat(day) for day, _, _ in omissions]
    numeric_row_labels["deepseek-week-omission"] = [f"All {len(hist)} weeks"] + [
        f"Omit week starting {day.day} {day:%B %Y}" for day in omitted]
    verify_tables(tex, expected, numeric_row_labels, reference["tables"])
    bootstrap.check_record(bundle, blocks, block_results)
    verify_results(text, paper, stats, controls, blocks, bundle, evidence)
    check_diagnostic_claims(text, dev, hist, score, stats, paper)


# Counts the editable body prose. Paths, citations and inline formulae each count
# as one unit; captions, floats, display equations and the exempt sections are omitted.
WORD = re.compile(r"[A-Za-z0-9]+(?:[.,:][0-9]+|['’-][A-Za-z0-9]+)*")
INLINE = re.compile(r"\\\(.*?\\\)|(?<!\\)\$[^$]*?\$", re.S)


def prose_sections(source):
    text = between(uncomment(source), r"\begin{document}", r"\end{document}")
    text = EXEMPT.sub("", text)
    text = re.sub(r"\\begin\{(table|localtable|figure)\}.*?\\end\{\1\}", "", text, flags=re.S)
    text = re.sub(r"\\begin\{(align|equation)\*?\}.*?\\end\{\1\*?\}|\\\[.*?\\\]", "", text, flags=re.S)
    text = text.replace(r"\begin{abstract}", r"\section{Abstract}")
    sections = re.split(r"\\section\{([^}]+)\}", text)[1:]
    for title, body in zip(sections[::2], sections[1::2]):
        body = re.sub(r"\\(?:subsection|paragraph|label|DraftReserve)\{[^}]*\}", "", body)
        body = re.sub(r"\\setlength\{[^}]*\}\{[^}]*\}", "", body)
        body = re.sub(r"\\(?:begin|end)\{[^}]*\}(?:\{\\linewidth\})?", "", body)
        # A display line containing only the protocol digest completes the preceding sentence.
        body = re.sub(r"\n\s*\n(?=\\path\{[0-9a-f]{64}\}\.)", " ", body)
        body = INLINE.sub(" formula ", body)
        body = re.sub(r"\\(?:path|texttt|cite[pt]|ref|eqref)\{[^}]*\}", " identifier ", body)
        body = re.sub(r"\\[A-Za-z]+", "", body).replace("~", " ")
        yield title, body


def sentence_lengths(source):
    lengths = {}
    for title, body in prose_sections(source):
        sentences = re.split(r"(?<=[.!?])\s+|\n\s*\n", body)
        lengths[title] = [n for sentence in sentences if (n := len(WORD.findall(sentence)))]
    return lengths


def summarize_lengths(lengths):
    return (len(lengths), statistics.mean(lengths), statistics.pstdev(lengths), min(lengths), max(lengths))


def print_lengths(source):
    sections = sentence_lengths(source)
    all_lengths = [n for group in sections.values() for n in group]
    for title, values in [*sections.items(), ("All editable prose", all_lengths)]:
        n, mean, sd, shortest, longest = summarize_lengths(values)
        print(f"{title}: sentences={n}, mean={mean:.2f}, SD={sd:.2f}, min={shortest}, max={longest}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tex", type=Path, required=True)
    parser.add_argument("--bundle-dir", type=Path, default=ROOT, help="Repository root containing paper/ and frozen/.")
    parser.add_argument("--limits-baseline", type=Path, default=BASELINE,
                        help="Limits digest, table schema and archived figure digests (JSON).")
    parser.add_argument("--block-results", type=Path, default=BLOCKS,
                        help="Secondary cross-check against the archived sensitivity record.")
    args = parser.parse_args()
    try:
        verify(args.tex, args.bundle_dir, args.limits_baseline, args.block_results)
        print_lengths(args.tex.read_text(encoding="utf-8"))
    except (ValueError, OSError, KeyError, ImportError) as error:
        parser.exit(1, f"{error}\n")
    print("PASS: 23 tables (14 inline, 9 external), 6 recomputed intervals, graphics, core numerical claims and §9.1 bytes.")


if __name__ == "__main__":
    main()
