import argparse
from collections import Counter
from datetime import UTC, date, datetime, timedelta
import json
from math import ceil, isfinite
from pathlib import Path
from random import Random
import runpy
from statistics import fmean, quantiles


HERE = Path(__file__).parent
metrics = runpy.run_path(str(HERE / "18_polymarket_paired_endpoint_metrics.py"))
validation = metrics["preflight"]
LEDGER_ID = "artificial_probability_protocol_fixture_v1"


def apply_last_trade_fallback(rows, keys, last_trade):
    if last_trade.keys() != set(keys) or any(type(p) not in (int, float) or not 0 <= p <= 1
                                              for p in last_trade.values()):
        raise ValueError("Each eligible case needs a valid common last-trade fallback")
    arm = rows[0]["arm"]
    statuses, _ = validation.validate_arm(rows, set(keys), LEDGER_ID, arm, "probability", set())
    output, substituted = [], Counter()
    for row in rows:
        key = validation.roster_key(row, "decision_time_utc")
        status = statuses[key]
        if status == "valid":
            output.append(row)
        else:
            substituted[status] += 1
            output.append({**row, "status": "valid", "reason_code": None, "probability": last_trade[key]})
    return output, dict(substituted)


def calendar_block_interval(event_losses, event_dates, *, calendar_start, calendar_end, block, draws, seed):
    if not event_losses or {item["event_group"] for item in event_losses} != event_dates.keys():
        raise ValueError("Provide a complete one-to-one date mapping")
    by_day = {date.fromisoformat(event_dates[item["event_group"]]): item["quant_minus_agent"]
              for item in event_losses}
    if len(by_day) != len(event_losses) or any(value is None or not isfinite(value) for value in by_day.values()):
        raise ValueError("The evaluated outcome must have one complete paired loss per unique date")
    first, last = date.fromisoformat(calendar_start), date.fromisoformat(calendar_end)
    if min(by_day) < first or max(by_day) > last:
        raise ValueError("An event lies outside the declared calendar")
    slots = [(first + timedelta(days=index)) for index in range((last - first).days + 1)]
    if not 1 <= block <= len(slots) or draws < 100:
        raise ValueError("Use a supported calendar-block length and at least 100 draws")
    values = [by_day.get(day) for day in slots]
    rng = Random(seed)
    estimates, empty = [], 0
    for _ in range(draws):
        sampled = [
            values[(start + offset) % len(values)]
            for start in rng.choices(range(len(values)), k=ceil(len(values) / block))
            for offset in range(block)
        ][:len(values)]
        present = [value for value in sampled if value is not None]
        if present:
            estimates.append(fmean(present))
        else:
            empty += 1
    if len(estimates) < 100:
        raise ValueError("Too few informative draws")
    percentiles = quantiles(estimates, n=40, method="inclusive")
    return {"block_calendar_days": block, "calendar_days": len(slots), "observed_events": len(by_day),
            "missing_calendar_slots": len(slots) - len(by_day), "draws": draws, "empty_draws": empty,
            "percentile_95_interval": [percentiles[0], percentiles[-1]]}


def artificial_fixture():
    dates = {"fixture_a": "2000-01-01", "fixture_b": "2000-01-02", "fixture_c": "2000-01-04",
             "fixture_d": "2000-01-05", "fixture_e": "2000-01-06", "fixture_f": "2000-01-07",
             "fixture_g": "2000-01-08", "fixture_h": "2000-01-09", "fixture_i": "2000-01-10"}
    keys, labels, agent, kalman, fallback = [], [], [], [], {}
    for day, (group, iso) in enumerate(dates.items()):
        cutoff = iso + "T10:00:00+00:00"
        for index in range(2 if group == "fixture_a" else 1):
            condition = f"case_{day}_{index}"
            key = (group, condition, cutoff)
            keys.append(key)
            y = (day + index) % 2
            market = (0.25, 0.75, 0.25, 0.75, 0.25, 0.75, 0.25, 0.75, 0.25)[day]
            fallback[key] = market
            base = {"event_group": group, "condition_id": condition, "decision_time_utc": cutoff}
            labels.append({**base, "settlement_yes": y})
            for arm, kind, rows, probability in (("agent", "agent", agent, 0.8 if y else 0.2),
                                                  ("quant", "kalman", kalman, 0.7 if y else 0.3)):
                status = "failed" if (arm, day, index) == ("agent", 0, 0) else "valid"
                if (arm, day, index) == ("quant", 1, 0):
                    status = "abstained"
                rows.append({
                    **base, "input_ledger_id": LEDGER_ID, "arm": arm, "method_id": kind + "_artificial",
                    "method_version": "fixture_v1", "issued_at_utc": cutoff, "status": status,
                    "reason_code": None if status == "valid" else "fixture_missing",
                    "probability": probability if status == "valid" else None, "action": None,
                })
    return dates, keys, labels, agent, kalman, fallback


def rehearse():
    dates, keys, labels, agent, kalman, fallback = artificial_fixture()
    a, agent_fallbacks = apply_last_trade_fallback(agent, keys, fallback)
    k, kalman_fallbacks = apply_last_trade_fallback(kalman, keys, fallback)
    score = metrics["paired_brier"](keys, a, k, labels, ledger_id=LEDGER_ID, missing_policy="require_complete")
    original = metrics["paired_brier"](keys, agent, kalman, labels, ledger_id=LEDGER_ID,
                                      missing_policy="complete_case_diagnostic")
    if (score["matched_forecasts"] != len(keys) or original["matched_forecasts"] != len(keys) - 2
            or agent_fallbacks != {"failed": 1} or kalman_fallbacks != {"abstained": 1}):
        raise AssertionError("Failed to retain both original coverage and complete eligible-case scoring")
    if (not 0 < score["equal_event_mean_difference"] < 1
            or abs(score["equal_event_mean_difference"] - score["equal_contract_mean_difference"]) < 1e-8):
        raise AssertionError("Expected equal-event weighting and the positive-favours-Agent sign")
    intervals = [calendar_block_interval(score["events"], dates, calendar_start="1999-12-31",
                                         calendar_end="2000-01-11", block=length, draws=2000, seed=17)
                 for length in (3, 7)]
    if any(interval["missing_calendar_slots"] != 3 or interval["observed_events"] != 9 for interval in intervals):
        raise AssertionError("Calendar resampling compressed a missing day or split event groups")
    return {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "evidence_class": "artificial_fixture_only", "fixture_case_count": len(keys), "fixture_event_days": len(dates),
        "fixture_effect_with_fallback": score["equal_event_mean_difference"],
        "fixture_matched_with_fallback": score["matched_forecasts"],
        "fixture_matched_without_fallback": original["matched_forecasts"],
        "fixture_fallback_counts": {"agent": agent_fallbacks, "kalman": kalman_fallbacks},
        "fixture_interval_diagnostics": intervals, "observed_development_outcomes_read": False,
        "market_scoring_performed": False, "formal_protocol_frozen": False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    with args.output.open("x") as file:
        json.dump(rehearse(), file, indent=2)
        file.write("\n")


if __name__ == "__main__":
    main()
