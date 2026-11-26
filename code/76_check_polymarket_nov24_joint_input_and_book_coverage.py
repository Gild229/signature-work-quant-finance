from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy


SOURCE_PATH = Path(__file__).with_name("74_check_polymarket_nov24_quote_and_observed_fill.py")
SOURCE = runpy.run_path(str(SOURCE_PATH))
ROOT = SOURCE["ROOT"]
OUTPUT = ROOT / "polymarket_nov24_joint_input_book_coverage_20261126"
BEFORE = ROOT / "polymarket_nov24_precutoff_trade_inputs_20261126"
DAY = "2026-11-24"


def main():
    bindings = {}
    receipt_path, condition_path = BEFORE / "completion.json", BEFORE / "condition_coverage.jsonl"
    receipt_data, condition_data = receipt_path.read_bytes(), condition_path.read_bytes()
    before = json.loads(receipt_data)
    if (before["status"] != "completed" or before["event_date_et"] != DAY
            or before["files_sha256"][condition_path.name] != sha256(condition_data).hexdigest()):
        raise ValueError("The pre-cutoff ledger does not match its completion receipt")
    bindings.update({str(receipt_path): sha256(receipt_data).hexdigest(),
                     str(condition_path): sha256(condition_data).hexdigest()})
    condition_rows = [json.loads(line) for line in condition_data.splitlines()]
    by_id = {row["condition_id"]: row for row in condition_rows}
    if (len(condition_rows) != 11 or len(by_id) != 11
            or not all(row["hour_coverage_complete"] for row in condition_rows)
            or sum(row["eligible_rows"] for row in condition_rows) != before["eligible_trade_messages"]):
        raise ValueError("Incomplete or inconsistent pre-cutoff condition summaries")
    _, depth = SOURCE["read_bound"]("polymarket_nov21_24_v31_depth_20261126", "snapshot_depth_summary.json", bindings)
    _, roster = SOURCE["read_bound"]("polymarket_post_fee_threshold_identity_20261126", "event_rosters.json", bindings)
    event, = (row for row in roster if row["event_date_et"] == DAY)
    if set(by_id) != {row["condition_id"] for row in event["contracts"]}:
        raise ValueError("The pre-cutoff condition universe differs from the verified roster")
    tokens = {(row["condition_id"], row[f"{side}_asset_id"]): side
              for row in event["contracts"] for side in ("yes", "no")}
    cutoff = datetime.fromisoformat(before["cutoff_exclusive_utc"])
    if cutoff != datetime.fromisoformat(event["diagnostic_cutoff_utc"]):
        raise ValueError("The pre-cutoff and book diagnostic boundaries differ")
    scope_end = cutoff + timedelta(minutes=15)
    counts, times = defaultdict(Counter), defaultdict(lambda: defaultdict(set))
    for row in depth:
        if row["event_date_et"] != DAY:
            continue
        condition, asset, side = row["condition_id"], row["asset_id"], row["outcome_token_side"]
        receive = datetime.fromisoformat(row["collector_time_utc"])
        if tokens.get((condition, asset)) != side or not cutoff <= receive < scope_end:
            raise ValueError("Book observation falls outside the exact roster or archive-time interval")
        if row["result"] == "valid_uncrossed_two_sided_depth":
            counts[condition][side] += 1
            times[condition][receive].add(side)
    rows = [row | {"post_cutoff_valid_book_messages_by_token": dict(counts[row["condition_id"]]),
                   "same_receive_ms_with_both_tokens": sum(len(observed) == 2
                       for observed in times[row["condition_id"]].values())}
            for row in condition_rows]
    OUTPUT.mkdir()
    dest = OUTPUT / "condition_input_and_book_coverage.json"
    dest.write_text(json.dumps(rows, indent=2, sort_keys=True) + "\n")
    receipt = {"status": "completed", "recorded_at_utc": datetime.now(UTC).isoformat(),
               "event_date_et": DAY, "archive_cutoff_utc": cutoff.isoformat(), "book_end_utc": scope_end.isoformat(),
               "conditions": len(rows), "conditions_with_precutoff_trades": sum(row["eligible_rows"] > 0 for row in rows),
               "conditions_with_trades_and_any_later_valid_book": sum(
                   row["eligible_rows"] > 0 and bool(row["post_cutoff_valid_book_messages_by_token"]) for row in rows),
               "conditions_with_trades_and_later_same_ms_books_for_both_tokens": sum(
                   row["eligible_rows"] > 0 and row["same_receive_ms_with_both_tokens"] > 0 for row in rows),
               "input_files_sha256": bindings, "files_sha256": {dest.name: sha256(dest.read_bytes()).hexdigest()},
               "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
               "dependency_sha256": {str(SOURCE_PATH): sha256(SOURCE_PATH.read_bytes()).hexdigest()},
               "network_requests": 0, "execution_eligible_conditions_determined": False,
               "forecasts_generated": False, "strategy_returns_calculated": False,
               "settlement_outcomes_read": False, "formal_test_selected": False,
               "limitation": "A descriptive roster overlap. Later direct books do not establish a fill window or continuous liquidity."}
    (OUTPUT / "completion.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
