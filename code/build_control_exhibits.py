# Validate DeepSeek prompt interventions and build their comparison tables.
import argparse
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from math import sqrt
from pathlib import Path
from statistics import fmean


CONDITIONS = {
    "untouched": "Unmodified",
    "untouched_repeat": "Unmodified repeat",
    "query_sign_inversion": "Query sign inversion",
    "early_examples_reversed": "First seven reversed",
    "final_label_sign_inversion": "Final label sign inversion",
}


def read_json(path):
    return json.loads(path.read_bytes())


def parse_prompt(message):
    instruction, context = message["content"].rsplit("\n\n", 1)
    return instruction, json.loads(context)


def match_contract(reference, treatment, condition):
    old, new = deepcopy(reference), deepcopy(treatment)
    old_instruction, old_context = parse_prompt(old["messages"][0])
    new_instruction, new_context = parse_prompt(new["messages"][0])
    if old_instruction != new_instruction:
        raise ValueError("Prompt instructions differ outside the planned intervention")
    old["messages"][0]["content"] = old_instruction
    new["messages"][0]["content"] = new_instruction
    if old != new:
        raise ValueError("Request configuration differs outside the planned intervention")
    if condition == "query_sign_inversion":
        old_context["current_features_to_forecast"] = [
            round(-value, 8) for value in old_context["current_features_to_forecast"]
        ]
    elif condition == "early_examples_reversed":
        original = old_context["training_examples"]
        old_context["training_examples"] = original[-2::-1] + original[-1:]
    elif condition == "final_label_sign_inversion":
        original = old_context["training_examples"][-1]
        original["return_bps"] = -original["return_bps"]
    if old_context != new_context:
        raise ValueError(f"Request payload does not match the declared mechanism intervention: {condition}")


def positions(root, name, weeks):
    folder = root / "controls" / name
    records = read_json(folder / "positions.json")
    records_by_week = {row["target_week_start_utc"]: row for row in records}
    calls = [json.loads(line) for line in (folder / "calls.jsonl").read_bytes().splitlines()]
    call_index = {row["target_week_start_utc"]: row for row in calls}
    if len(records) != len(weeks) or set(records_by_week) != set(weeks) or len(calls) != len(call_index):
        raise ValueError(f"Incomplete or duplicated planned positions: {name}")
    for week, position in records_by_week.items():
        call = call_index.get(week)
        has_call = call is not None
        if position.get("attempted", has_call) != has_call:
            raise ValueError("Attempt flag does not match the corresponding raw call")
        position["attempted"] = has_call
        if call is None:
            continue
        if (sha256(call["request_json"].encode()).hexdigest() != call["request_sha256"]
                or call["attempt"] != 1 or call["status"] != position["status"]
                or call.get("prediction_bps") != position.get("prediction_bps")):
            raise ValueError("Control request digest or normalized score diverges")
    return records_by_week, {week: json.loads(call["request_json"]) for week, call in call_index.items()}


def forecast_metrics(weeks, forecasts, outcome_bps):
    if not weeks:
        return {"n": 0, "rmse_bp": None, "mae_bp": None, "target_weeks": []}
    errors = [forecasts[day] - outcome_bps[day] for day in weeks]
    return {"n": len(weeks), "rmse_bp": sqrt(fmean(error ** 2 for error in errors)),
            "mae_bp": fmean(abs(error) for error in errors), "target_weeks": weeks}


def num(value):
    return "--" if value is None else f"{value:,.2f}"


def table(path, header, rows):
    content = [r"\begin{tabular}{@{}l" + "r" * (len(header) - 1) + r"@{}}",
               r"\toprule", " & ".join(header) + r" \\", r"\midrule"]
    content.extend(" & ".join(map(str, row)) + r" \\" for row in rows)
    content.extend([r"\bottomrule", r"\end{tabular}"])
    path.write_text("\n".join(content) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    root = args.run_dir
    out = args.output_dir or root / "exhibits"
    out.mkdir(parents=True, exist_ok=True)
    base = read_json(root / "development/original/base.json")
    design = read_json(root / "controls/design.json")
    y = {row["target_week_start_utc"]: 10000 * row["realized_return"] for row in base["validation_rows"]}
    weeks = list(y)
    if weeks != design["calendar"] or len(weeks) != 104:
        raise ValueError("Development mechanism calendar does not match the pinned target weeks")
    cases, wire = {}, {}
    for name in CONDITIONS:
        cases[name], wire[name] = positions(root, name, weeks)
    control_summary = read_json(root / "controls/summary.json")
    values = {name: {week: row["prediction_bps"] for week, row in details.items() if row["status"] == "ok"}
              for name, details in cases.items()}
    common = sorted(set.intersection(*(set(v) for v in values.values())))
    if common != control_summary["all_condition_common_accepted_weeks"]:
        raise ValueError("Common evaluated calendar does not match the control runner")
    stats = {}
    for name, entries in cases.items():
        base_entries = cases["untouched"]
        verified_requests = base_entries.keys() & wire["untouched"].keys() & wire[name].keys()
        for week in verified_requests:
            match_contract(wire["untouched"][week], wire[name][week], name)
        forecast_status = Counter(row["status"] for row in entries.values())
        both = sorted(values["untouched"].keys() & values[name].keys())
        deltas = [abs(values[name][week] - values["untouched"][week]) for week in both]
        changed_status = sum(entries[week]["status"] != base_entries[week]["status"] for week in weeks)
        changed_status_or_bp = changed_status + sum(value != 0 for value in deltas)
        histogram = Counter(values[name].values())
        terminals = {-56: histogram[-56], 56: histogram[56], 304: histogram[304]}
        row = {
            "planned": len(weeks), "attempted": sum(p["attempted"] for p in entries.values()),
            "status_counts": dict(forecast_status), "status_changes": changed_status,
            "status_or_bp_changes": changed_status_or_bp, "common_numeric_with_untouched": len(both),
            "numeric_changes_on_shared_weeks": sum(delta != 0 for delta in deltas),
            "mean_absolute_delta_bp": fmean(deltas) if both else None,
            "accepted_count": len(values[name]), "unique": len(histogram),
            "modal_count": max(histogram.values(), default=0),
            "modal_values_bps": sorted(value for value, n in histogram.items() if n == max(histogram.values())),
            "counts_at_demonstration_values_bps": terminals,
            "verified_request_contract_weeks": len(verified_requests),
            "common_score": forecast_metrics(common, values[name], y),
            "paired_score": forecast_metrics(both, values[name], y),
            "paired_untouched_score": forecast_metrics(both, values["untouched"], y),
        }
        if name != "untouched" and changed_status_or_bp != control_summary["comparisons"][name]["status_or_bp_changed"]:
            raise ValueError("Control response differences do not match the runner")
        stats[name] = row
    results = {"scope": design["scope"], "target_weeks": weeks, "all_condition_common_weeks": common,
               "expected_planned_positions": len(weeks) * len(CONDITIONS),
               "actual_attempted": sum(row["attempted"] for row in stats.values()), "conditions": stats}
    (out / "prompt_control_metrics.json").write_text(json.dumps(results, indent=2, allow_nan=False) + "\n")
    table(out / "prompt_controls.tex", ["Condition", "Tried", "OK", "Changed", "Paired",
          r"\shortstack[r]{Mean absolute\\shift (bp)}", "$-56$", "$+56$"],
          [(CONDITIONS[name], row["attempted"], row["accepted_count"],
            row["status_or_bp_changes"], row["common_numeric_with_untouched"], num(row["mean_absolute_delta_bp"]),
            row["counts_at_demonstration_values_bps"][-56], row["counts_at_demonstration_values_bps"][56])
           for name, row in stats.items()])
    table(out / "prompt_controls_accuracy.tex", ["Condition", "$n$", "RMSE (bp)", "MAE (bp)"],
          [(CONDITIONS[name], row["common_score"]["n"], num(row["common_score"]["rmse_bp"]),
            num(row["common_score"]["mae_bp"])) for name, row in stats.items()])
    print(f"Verified intervention contracts and rebuilt prompt-control tables across {len(common)} scoreable weeks.")


if __name__ == "__main__":
    main()
