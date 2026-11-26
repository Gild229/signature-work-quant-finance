import argparse
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
import json
from pathlib import Path
import runpy
from time import sleep


BASE_RUNNER = Path(__file__).with_name("61_audit_polymarket_v31_manifest_coverage.py")
SOURCE = runpy.run_path(str(BASE_RUNNER))
ROOT = SOURCE["ROOT"]
FIRST = date(2026, 11, 21)
LAST = date(2026, 11, 25)
FEE_CHANGE = datetime(2026, 11, 20, 23, 59, tzinfo=UTC)
PHASE_ONE = datetime(2026, 11, 23, 13, 30, tzinfo=UTC)
BTC_PILOT_START = datetime(2026, 11, 24, 18, tzinfo=UTC)
BTC_PILOT_END = BTC_PILOT_START + timedelta(minutes=15)
FEE_SOURCE = "https://docs.polymarket.com/changelog/predictions#defi-fee-and-rebate-changes"
FEE_SCHEDULE = "https://docs.polymarket.com/trading/fees#fee-structure"
EXCHANGE_SOURCE = "https://docs.polymarket.com/migrate/polymarket-v2/overview#rollout-timeline"


def fixed_hours():
    dates = (FIRST + timedelta(days=offset) for offset in range((LAST - FIRST).days + 1))
    for day in dates:
        local = datetime.combine(day, time(6), SOURCE["NY"])
        cutoff = local.astimezone(UTC)
        if cutoff <= FEE_CHANGE or cutoff.hour != 11:
            raise ValueError("Diagnostic hour differs from the fixed post-fee scope")
        yield {"event_date_et": day.isoformat(), "diagnostic_cutoff_et": local.isoformat(),
               "diagnostic_cutoff_utc": cutoff.isoformat(),
               "fee_epoch_status": "after_announced_defi_fee_change",
               "protocol_rollout_context": ("before_scheduled_protocol_v2_phase_1_start" if cutoff < PHASE_ONE
                                            else "after_scheduled_protocol_v2_phase_1_start"),
               "threshold_market_exchange_epoch_verified": False,
               "manifest_url": f"{SOURCE['BASE']}/{cutoff:%Y-%m-%d/%H/%Y-%m-%dT%H}.manifest.json"}


def run(folder):
    folder.mkdir(parents=True, exist_ok=False)
    rows = []
    stopped = False
    failures = 0
    requests = 0
    for row in fixed_hours():
        if stopped:
            result = dict.fromkeys(("manifest_source", "http_status", "manifest_generation", "manifest_sha256",
                                    "published_crypto_lean_bytes", "published_crypto_provenance_bytes",
                                    "published_crypto_total_bytes"))
            result.update(manifest_state="unvisited_after_stop", crypto_files=[],
                          unknown_reason="Manifest requests stopped before this date.")
        else:
            if requests:
                sleep(SOURCE["INTERVAL_SECONDS"])
            result, limited = SOURCE["get_manifest"](row)
            requests += 1
            failed = result["manifest_state"] == "request_failed" or (result.get("http_status") or 0) >= 500
            failures = failures + 1 if failed else 0
            stopped = limited or failures >= 2
        rows.append({**row, **result})
    path = folder / "date_coverage.jsonl"
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))
    digest = SOURCE["digest"]
    report = {"recorded_at_utc": datetime.now(UTC).isoformat(),
              "scope": {"first_et_date": str(FIRST), "last_et_date": str(LAST), "local_cutoff": "06:00 America/New_York"},
              "status": "partial_after_stop" if stopped else "completed_availability_check",
              "days": len(rows), "live_manifest_requests": requests,
              "seconds_between_live_requests": SOURCE["INTERVAL_SECONDS"],
              "manifest_states": dict(Counter(row["manifest_state"] for row in rows)),
              "source_docs": [SOURCE["FORMAT"], FEE_SOURCE, FEE_SCHEDULE, EXCHANGE_SOURCE],
              "venue_fee_change_announced_effective_utc": FEE_CHANGE.isoformat(),
              "venue_protocol_v2_phase_one_announced_start_utc": PHASE_ONE.isoformat(),
              "venue_protocol_v2_btc_5m_pilot_announced_window_utc": [BTC_PILOT_START.isoformat(), BTC_PILOT_END.isoformat()],
              "limits": ["Published manifest files do not establish BTC threshold market coverage, market version or executable depth.",
                         "The DeFi fee and rebate change is distinct from the later phased Protocol V2 rollout.",
                         "Phase 1 names short Up/Down markets for six non-BTC coins and three weather markets. The later published BTC trial is for 5-minute Up/Down only. Existing CTF markets retain their contracts.",
                         "The general published fee schedule was reviewed; no market-level fee, individual rebate, matching contract or settlement rule is verified here.",
                         "Missing, inaccessible or failed manifests leave availability unverified.",
                         "The diagnostic dates were fixed for metadata review. No evaluation dates were selected."],
              "parquet_data_bytes_fetched": 0, "gamma_requests": 0, "settlement_outcomes_read": False,
              "strategy_runs": 0, "orders_placed": 0, "formal_date_selection": False,
              "runner_sha256": digest(Path(__file__).read_bytes()), "base_runner_sha256": digest(BASE_RUNNER.read_bytes()),
              "files_sha256": {path.name: digest(path.read_bytes())}}
    SOURCE["write_json"](folder / "completion.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_nov21_25_v31_manifest_20261126")
    run(parser.parse_args().output)
