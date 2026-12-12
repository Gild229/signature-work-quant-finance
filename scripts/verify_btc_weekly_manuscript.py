"""Verify the 18 BTC weekly manuscript tables, numerical claims and prose conventions."""
import argparse
from collections import Counter
import csv
from datetime import datetime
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
BASELINE = ROOT / "paper/verification/baseline.json"
BLOCKS = ROOT / "paper/verification/historical_intervals.json"
# The released Rev16 predates the result sentences introduced in Rev17.
REV16_SHA256 = "de2d0e9456e6686106de8355ddbe60916868f450211bf51feb92cdce628127ac"
REV17_SHA256 = "7ceb355893ebd21aebe04bb0abcd3efef691aea9b0f2e29184cbf82d542d5d8b"
REV18_SHA256 = "ea4718a13d0b58418d4a6a80bfeb2d252f1b3f632345eeb43b4db04db4bda41d"
REV19_SHA256 = "aac4176bfcc22799b0f19c1d485435cfb64a34577f535fa1dcfccf1db0afef5e"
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
STYLE = re.compile(
    r"---|—|\\textemdash\b|\b(?:we|our|delv(?:e|es|ed|ing)|underscor(?:e|es|ed|ing)|pivotal|"
    r"groundbreaking|unfortunately|it\s+is\s+worth\s+noting|to\s+the\s+best\s+of\s+our\s+knowledge|"
    r"fails\s+to\s+surpass|further\s+validation\s+is\s+needed|would\s+require\s+contemporaneous|"
    r"without\s+a\s+weekly\s+tuning\s+criterion|unadjusted\s+for\s+multiple)\b", re.I)

REVIEWED_PHRASES = re.compile(
    r"\b(?:setup[\s~]+times[\s~]+date[\s~]+the[\s~]+digest[\s~]+observations|"
    r"expose[\s~]+label[\s~]+copying)\b", re.I)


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
    for _, block in TABLE.findall(uncomment(path.read_text())):
        labels = re.findall(r"\\label\{tab:([^}]+)\}", block)
        if len(labels) != 1 or labels[0] in result:
            raise ValueError(f"Missing or duplicate table label {labels}")
        inputs = re.findall(r"\\input\{([^}]+)\}", block)
        body = block
        if inputs:
            if len(inputs) != 1 or not re.fullmatch(r"exhibits/[\w-]+\.tex", inputs[0]):
                raise ValueError(f"tab:{labels[0]} invalid table input {inputs}")
            body = uncomment((path.parent / inputs[0]).read_text())
        result[labels[0]] = (inputs, cell_rows(between(body, r"\toprule", r"\midrule")),
                             cell_rows(between(body, r"\midrule", r"\bottomrule")))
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
    for label, values in expected.items():
        source, header = schema[label]["inputs"], schema[label]["header"]
        real_source, real_header, real_rows = actual[label]
        if source != real_source:
            raise ValueError(f"tab:{label} expected input {source}, actual {real_source}")
        columns = header[0]
        compare_cells(label, "header", header, real_header, columns, ["head"])
        # Rev15 supplies the manuscript's display names and interface, never its result values.
        names = numeric_row_labels.get(label, schema[label]["row_names"])
        wanted = [[name, *data] for name, data in zip(names, values, strict=True)]
        compare_cells(label, "data", wanted, real_rows, columns, names)


# Check each result-bearing sentence independently. Repeated sample sizes and intervention
# counts elsewhere must not conceal a swapped value in one section.
NUMBER = re.compile(r"(?<![\w.])[+\-]?\d+(?:,\d{3})*(?:\.\d+)?(?!\w)|\b(?:one|nine)\b", re.I)


def verify_claims(text, score, paper, audit, controls, sensitivity):
    primary = score["primary_comparison"]
    hist = primary["n"]
    dev = paper["main_table"][SMOL2]["n"]
    mode, = audit["comparison_by_variant"][SMOL2]["archive"]["modes_bps"]
    constant = f"{mode:+d}"
    repeat, query, order, label = [controls[k]["status_or_bp_changes"] for k in CONDITIONS[1:]]
    alpha = 95
    abstract = between(text, r"\begin{abstract}", r"\end{abstract}")
    intro = between(text, r"\section{Introduction}", r"\DraftReserve{8\baselineskip}")
    discussion = between(text, r"\section{Discussion}", LIMITS)
    conclusion = between(text, CONCLUSION, BIB)
    lower, upper = primary["paired_block_95_interval_bp_squared"]
    metrics = [hist, num(primary["reference_rmse_bp"]), num(primary["rmse_bp"]),
               num(primary["mean_paired_mse_difference_bp_squared"]), alpha, num(lower), num(upper)]
    checks = [
        ("Abstract", abstract, "common weekly information cutoff", [dev, hist]),
        ("Abstract", abstract, "weekly squared-error difference", metrics),
        ("Abstract", abstract, "SmolLM2", [dev]),
        ("Abstract", abstract, "Controlled DeepSeek interventions", [dev, repeat, query, order, label]),
        ("Introduction", intro, "Controlled interventions", [dev]),
        ("Introduction", intro, "nominal", [hist, alpha]),
        ("Introduction", intro, "SmolLM2", [dev, constant]),
        ("Introduction", intro, "DeepSeek controls show", [label, dev, query, order, repeat]),
        ("Discussion", discussion, "primary interval", [hist]),
        ("Discussion", discussion, "process-variance diagnostic", [sensitivity["test_weeks"]]),
        ("Discussion", discussion, "RMSE was", [0, num(sensitivity["results"]["0.0"]["rmse_bp"]),
                                                num(sensitivity["controls"]["expanding_ols"]["rmse_bp"])]),
        ("Discussion", discussion, "SmolLM2 returned", [constant, dev]),
        ("Discussion", discussion, "Among the DeepSeek controls", [label, dev]),
        ("Discussion", discussion, "Repeating identical requests", [repeat, query, order]),
        ("Conclusion", conclusion, "fixed OLS achieved lower", [hist]),
        ("Conclusion", conclusion, "SmolLM2", [dev, constant]),
        ("Conclusion", conclusion, "DeepSeek prompt", [dev, label, query, order, repeat]),
    ]
    check_sentences(checks)


def check_sentences(checks):
    for section, passage, anchor, expected in checks:
        sentences = re.split(r"(?<=[.!?])\s+", passage.strip())
        matched = [s for s in sentences if anchor.casefold() in s.casefold()]
        if len(matched) != 1:
            raise ValueError(f"{section} claim {anchor!r}: expected one sentence, actual {len(matched)}")
        actual = [{"one": "1", "nine": "9"}.get(n.casefold(), n) for n in NUMBER.findall(matched[0])]
        if actual != list(map(str, expected)):
            raise ValueError(f"{section} claim {anchor!r}: expected {expected}, actual {actual}")


def verify_revision17_claims(text, score, paper, audit, controls, stats, bundle):
    development = between(text, r"\subsection{Main development results}", r"\subsection{DeepSeek prompt sensitivity}")
    historical = between(text, r"\subsection{All methods and forecast behavior}", r"\section{Development-Sample Prompt Controls}")
    interventions = between(text, r"\section{Development-Sample Prompt Controls}", r"\section{Discussion}")
    discussion = between(text, r"\section{Discussion}", LIMITS)
    paired = score["methods"][DEEP]["paired_vs_frozen_training_mean"]
    zero = score["methods"]["zero"]["paired_vs_frozen_training_mean"]
    outputs = read_json(bundle / "paper/exhibits/H4_llm_output_diagnostics.json")
    concentration = next(row for row in outputs if row["method_id"] == DEEP)
    grid = stats["training_only_sensitivity"]["results"]
    ratio = str(stats["q_provenance"]["ratio"])
    control_rmses = [num(controls[name]["common_score"]["rmse_bp"]) for name in
                     ("query_sign_inversion", "untouched", "final_label_sign_inversion")]
    check_sentences([
        ("Development", development, "above the", [
            num(paper["main_table"][DEEP]["rmse_bp"]), num(audit["all_104_weeks_metrics"]["fixed_plus56"]["rmse_bps"])]),
        ("Historical", historical, "original demonstration order had an RMSE", [num(paired["rmse_bp"])]),
        ("Historical", historical, "DeepSeek's RMSE lies", [
            num(paired["rmse_bp"] - zero["rmse_bp"]), concentration["last_demo_matches"],
            concentration["accepted"], f"{concentration['last_demo_label_bp']:+d}"]),
        ("Controls", interventions, "Query-sign inversion left RMSE", control_rmses),
        ("Discussion", discussion, "Forecast SD rose", [
            num(grid["0.0"]["prediction_sd_bp_ddof0"]), 0, num(grid[ratio]["prediction_sd_bp_ddof0"]), 1]),
    ])


def verify_current_claims(text, score, paper, audit, controls, stats, bundle, *, released_rev18, released_rev19):
    """Bind each archived quantity to its named comparison in the relevant prose."""
    comparison = score["primary_comparison"]
    hist = comparison["n"]
    dev = paper["main_table"][SMOL2]["n"]
    mode, = audit["comparison_by_variant"][SMOL2]["archive"]["modes_bps"]
    gap = num(comparison["mean_paired_mse_difference_bp_squared"])
    lo, hi = map(num, comparison["paired_block_95_interval_bp_squared"])
    repeat, query, order, label = [controls[key]["status_or_bp_changes"] for key in CONDITIONS[1:]]
    sensitivity = stats["training_only_sensitivity"]
    grid = sensitivity["results"]
    chosen = grid[str(stats["q_provenance"]["ratio"])]
    deep = score["methods"][DEEP]["paired_vs_frozen_training_mean"]["rmse_bp"]
    zero = score["methods"]["zero"]["paired_vs_frozen_training_mean"]["rmse_bp"]
    outputs = read_json(bundle / "paper/exhibits/H4_llm_output_diagnostics.json")
    concentration = next(row for row in outputs if row["method_id"] == DEEP)
    passages = {
        "Abstract": between(text, r"\begin{abstract}", r"\end{abstract}"),
        "Introduction": between(text, r"\section{Introduction}", r"\DraftReserve{8\baselineskip}"),
        "Development": between(text, r"\subsection{Main development results}", r"\subsection{DeepSeek prompt sensitivity}"),
        "Historical": between(text, r"\subsection{All methods and forecast behavior}", r"\section{Development-Sample Prompt Controls}"),
        "Controls": between(text, r"\section{Development-Sample Prompt Controls}", r"\section{Discussion}"),
        "Discussion": between(text, r"\section{Discussion}", LIMITS),
        "Conclusion": between(text, CONCLUSION, BIB),
    }

    def check(section, pattern, *expected):
        # '#' captures a value, '…' permits intervening wording within a sentence.
        # Never search a table for evidence of what the surrounding prose says.
        passage = TABLE.sub("", passages[section]).replace("~", " ").replace("$", "")
        passage = passage.replace(r"\(", "").replace(r"\)", "")
        expression = pattern.replace("…", r"(?:(?![.!?]\s).){0,150}?").replace("#", f"({NUMBER.pattern})")
        matches = list(re.finditer(expression, passage, re.I | re.S))
        actual = [tuple({"one": "1", "nine": "9"}.get(v.lower(), v) for v in m.groups()) for m in matches]
        if actual != [tuple(map(str, expected))]:
            raise ValueError(f"{section}: {pattern!r}: expected {expected}, actual {actual}")

    check("Abstract", "UTC…# development weeks…# protocol-locked", dev, hist)
    check("Abstract", "# historical weeks…fixed ordinary least squares…RMSE…# basis points…# bp for online Kalman",
          hist, num(comparison["reference_rmse_bp"]), num(comparison["rmse_bp"]))
    check("Abstract", "Kalman minus fixed OLS…# squared bp", gap)
    check("Abstract", "four-week block bootstrap…#…interval…# to # squared bp", 95, lo, hi)
    check("Abstract", "post hoc intervals…two- and eight-week blocks,? (?:also )?(?:lay|were) above zero")
    if released_rev18:
        check("Abstract", "prespecified (?:process-)?variance ratio, fixed OLS (?:beat|outperformed) random-walk")
    else:
        check("Abstract", "prespecified ratio q/R=#, fixed OLS (?:beat|outperformed) random-walk",
              stats["q_provenance"]["ratio"])
        check("Abstract", r"nominal #\\% interval…# to # squared bp", 95, lo, hi)
    check("Abstract", "SmolLM2…RMSE…#-week development", dev)
    if released_rev18 or released_rev19:
        check("Abstract", "# weeks, DeepSeek…# forecast on identical…# when the query…# when the first seven…# when just the final label",
              dev, repeat, query, order, label)
    else:
        check("Abstract", r"Relative to the first unmodified control session \(C-BASE\) over those # weeks, "
              "DeepSeek changed # forecast on identical requests, # after query-sign reversal, "
              "# after reversing the first seven examples and # after flipping only the final label",
              dev, repeat, query, order, label)
        check("Introduction", r"Against the first unmodified control session \(C-BASE\), reversing all query signs")
    check("Introduction", "DeepSeek…# development weeks…query", dev)
    check("Introduction", "# protocol-locked historical weeks…fixed OLS…prespecified process-variance ratio…#…interval…Kalman minus fixed OLS,? (?:lay|was) (?:wholly |strictly )?above zero",
          hist, 95)
    check("Introduction", "SmolLM2…# bp…#-week development", f"{mode:+d}", dev)
    if released_rev18:
        check("Introduction", "final label…# of # DeepSeek…# for flipping all query signs…# for reversing…# for identical requests",
              label, dev, query, order, repeat)
    else:
        flipped = controls["final_label_sign_inversion"]
        new_label, = flipped["modal_values_bps"]
        matches = flipped["counts_at_demonstration_values_bps"][str(new_label)]
        check("Introduction", "final label to # bp…produced # bp on # of # weeks",
              new_label, new_label, matches, dev)
        check("Introduction", "reversing all query signs changed #…reversing the first seven examples changed #", query, order)
        check("Introduction", "Identical requests changed #", repeat)
    check("Development", "Original-order DeepSeek…# bp on RMSE", num(paper["main_table"][DEEP]["rmse_bp"]))
    check("Development", "terminal-label constant…# bp", num(audit["all_104_weeks_metrics"]["fixed_plus56"]["rmse_bps"]))
    check("Historical", "Original-order DeepSeek…# bp", num(deep))
    check("Historical", "RMSE…# bp above the zero-return…# of its # forecasts…last demonstration label, # bp",
          num(deep - zero), concentration["last_demo_matches"], concentration["accepted"],
          f"{concentration['last_demo_label_bp']:+d}")
    check("Historical", "deviation log…(?:no|zero) exceptions")
    check("Controls", "# paired requests…differ from C-BASE only in the field…runtime settings match exactly",
          len(CONDITIONS[2:]) * dev)
    for condition, pattern in [
        ("query_sign_inversion", "Query-sign inversion…# bp"),
        ("untouched", "unmodified run…# bp"),
        ("final_label_sign_inversion", "final-label inversion…# bp"),
    ]:
        check("Controls", pattern, num(controls[condition]["common_score"]["rmse_bp"]))
    check("Discussion", "# historical weeks…primary interval favored fixed OLS", hist)
    check("Discussion", "#-week diagnostic…dispersion and RMSE", sensitivity["test_weeks"])
    check("Discussion", "q=#, RMSE…# bp…# bp for expanding OLS", 0, num(grid["0.0"]["rmse_bp"]),
          num(sensitivity["controls"]["expanding_ols"]["rmse_bp"]))
    check("Discussion", "Forecast SD…# bp at q=# to # bp at the prespecified ratio",
          num(grid["0.0"]["prediction_sd_bp_ddof0"]), 0, num(chosen["prediction_sd_bp_ddof0"]))
    check("Discussion", "SmolLM2…# bp…# development weeks", f"{mode:+d}", dev)
    if released_rev18:
        check("Discussion", "label in the last position…# of # forecasts", label, dev)
    else:
        check("Discussion", "# of # weekly forecasts changing to the new label, # bp", matches, dev, new_label)
    check("Discussion", "Identical requests…#(?: forecast)?, query-sign reversal…#, and reversing the first seven examples…#",
          repeat, query, order)
    check("Conclusion", "Fixed OLS beat online Kalman…# protocol-locked historical weeks…prespecified process-variance ratio", hist)
    check("Conclusion", "paired loss-difference intervals…Kalman minus fixed OLS (?:lay|were) (?:wholly |strictly )?above zero…four-week…post hoc two- and eight-week")
    check("Conclusion", "#-week development sample", dev)
    check("Conclusion", "SmolLM2…RMSE…# bp every week", f"{mode:+d}")
    check("Conclusion", "same # weeks…final label…# answers…# for a query-sign flip…# for reversing…# for repeating identical",
          dev, label, query, order, repeat)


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
    require_claim("Controls", wording, f"Five DeepSeek sessions ran on the same {dev} development weeks")
    require_claim("Controls", wording, "takes the first unmodified session as its reference.")
    require_claim("Controls", wording, f"A third switched the last label from {-new_label:+d} to {new_label:+d} bp "
                  "at the same position with the same example features.")
    require_claim("Controls", wording, "the archived payloads differ from C-BASE only in the field")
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
    interventions = prose(r"\section{Development-Sample Prompt Controls}", r"\section{Discussion}")
    protocol = between(text, r"\section{Frozen Protocol for the Historical Evaluation}",
                       r"\section{Additional statistical diagnostics}")
    note = plain_claims(between(text, r"\label{tab:hist-paired}", r"\end{table}"))
    draws, seed = f"{bootstrap.DRAWS:,}", bootstrap.SEED
    dev = paper["main_table"][SMOL2]["n"]
    hist = blocks["n_paired_weeks"]
    require_claim("Evaluation design", design, r"Table \ref{tab:block-sensitivity}")
    require_claim("Evaluation design", design,
                  f"95% percentile interval uses {draws} draws of circular four-week blocks with seed {seed}.")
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
    verify_controls(interventions, controls, dev, bundle)
    appendix = prose(r"\section{Reproducibility}", r"\subsection{Checkpoints and compute environment}")
    require_claim("Appendix A", appendix, r"\path{SW_Weekly_Final_Draft_2026-12-10.zip} is the original "
                  "frozen evidence archive released on 10 December 2026.")
    if paper["archived_series"] != 9 or paper["archived_prediction_rows"] != 9 * dev:
        raise ValueError("Appendix A: expected nine complete LLM series")
    require_claim("Appendix A", appendix, r"\path{development/archived_predictions.csv} records nine LLM forecast "
                  "series, while separate calculations supply the statistical baselines and constant controls.")
    require_claim("Appendix A", appendix, r"Table \ref{tab:control-receipt-timing}")
    conclusion = prose(CONCLUSION, BIB)
    require_claim("Conclusion", conclusion, "The output distributions show that SmolLM2 returned a constant in development.")
    require_claim("Conclusion", conclusion, "DeepSeek's paired weekly responses show how often its forecast changed under each intervention.")


def verify(tex, bundle=ROOT, baseline=BASELINE, block_results=BLOCKS):
    raw = tex.read_bytes()
    reference = read_json(baseline)
    limits = between(raw, LIMITS.encode(), CONCLUSION.encode())
    if sha256(limits).hexdigest() != reference["limits_sha256"]:
        raise ValueError("Limits of the evidence differs from Rev15 (byte comparison)")
    digest = sha256(raw).hexdigest()
    released_rev18 = digest == REV18_SHA256 and tex.resolve().parts[-2:] == ("revision_18", "report.tex")
    text = uncomment(raw.decode("utf-8"))
    prose = EXEMPT.sub(lambda m: "\n" * m.group().count("\n"), text)
    sources = [(tex, prose)]
    for name in dict.fromkeys(re.findall(r"\\input\{(exhibits/[\w-]+\.tex)\}", prose)):
        path = tex.parent / name
        sources.append((path, uncomment(path.read_text())))
    for path, source in sources:
        hit = STYLE.search(source)
        if not hit and not released_rev18:
            hit = REVIEWED_PHRASES.search(source)
        if hit:
            line = source.count("\n", 0, hit.start()) + 1
            raise ValueError(f"Style: {path.name}:{line}: prohibited {hit.group()!r}")

    graphics_sources = "\n".join([text, *(source for _, source in sources[1:])])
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
    verify_tables(tex, expected, numeric_row_labels, reference["tables"])
    bootstrap.check_record(bundle, blocks, block_results)
    if digest in (REV16_SHA256, REV17_SHA256):
        verify_claims(text, score, paper, audit, controls, stats["training_only_sensitivity"])
        if digest == REV17_SHA256:
            verify_revision17_claims(text, score, paper, audit, controls, stats, bundle)
    else:
        released_rev19 = digest == REV19_SHA256
        verify_current_claims(text, score, paper, audit, controls, stats, bundle,
                              released_rev18=released_rev18, released_rev19=released_rev19)
        if not (released_rev18 or released_rev19):
            verify_results(text, paper, stats, controls, blocks, bundle, evidence)
        if not released_rev18:
            sections = sentence_lengths(text)
            if len(sections) != 15:
                raise ValueError(f"Sentence lengths: expected 15 narrative sections, actual {len(sections)}")
            for title, lengths in sections.items():
                sd = statistics.pstdev(lengths) if lengths else 0
                if sd < 8:
                    raise ValueError(f"Sentence lengths: {title}: expected SD >= 8 words, actual {sd:.3f}")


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
                        help="Rev15 section digest, table schema and archived figure digests (JSON).")
    parser.add_argument("--block-results", type=Path, default=BLOCKS,
                        help="Secondary cross-check against the archived sensitivity record.")
    args = parser.parse_args()
    try:
        verify(args.tex, args.bundle_dir, args.limits_baseline, args.block_results)
        print_lengths(args.tex.read_text())
    except (ValueError, OSError, KeyError, ImportError) as error:
        parser.exit(1, f"{error}\n")
    print("PASS: 18 tables (9 inline, 9 external), 6 recomputed intervals, graphics, core numerical claims, §8.1 bytes and prose style.")


if __name__ == "__main__":
    main()
