from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
import re
import runpy
import subprocess


HERE = Path(__file__).resolve().parent
IDENTITY_SCRIPT = HERE / "46_build_polymarket_l2_request_scope.py"
IDENTITY = runpy.run_path(str(IDENTITY_SCRIPT))
SOURCE = "polymarket_remaining_development_books_20261126"
MANIFEST = "polymarket_shared_benchmark_inputs_20261125"
OUTPUT = IDENTITY["EVIDENCE"] / "polymarket_remaining_depth_token_identity_20261126"
EXPECTED_DAYS = {
    (date(2026, 4, 29) + timedelta(days=day)).isoformat() for day in range(14)
}
SLUG = re.compile(r"bitcoin-above-on-[a-z]+-[0-9]{1,2}(?:-2026)?")


def load_inputs():
    (windows, window_hashes), (manifest, manifest_hashes) = (
        IDENTITY["read_bound"](SOURCE, "post_cutoff_remaining_windows.json"),
        IDENTITY["read_bound"](MANIFEST, "local_pairing_manifest.json"),
    )
    receipt_path = IDENTITY["EVIDENCE"] / SOURCE / "completion.json"
    receipt_bytes = receipt_path.read_bytes()
    if IDENTITY["digest"](receipt_bytes) != window_hashes[str(receipt_path)]:
        raise ValueError("Depth audit receipt changed while binding its sources")
    receipt = json.loads(receipt_bytes)
    if (receipt["state"] != "remaining_development_post_cutoff_archive_windows_audited"
            or any(receipt[key] for key in ("settlement_labels_read", "method_outputs_read",
                                          "formal_protocol_frozen", "returns_calculated", "market_orders_simulated"))
            or any(receipt["input_files_sha256"].get(path) != digest for path, digest in manifest_hashes.items())
            or manifest["evaluation_split_selected"] or manifest["outcome_files_read"]):
        raise ValueError("Unexpected scope or provenance in the existing development evidence")
    roster = {entry["event_date_et"]: entry for entry in manifest["events"]}
    wanted = EXPECTED_DAYS.difference(IDENTITY["DEVELOPMENT_DATES"])
    observed_days = [row["date_et"] for row in windows]
    if (set(roster) != EXPECTED_DAYS or len(manifest["events"]) != 14
            or len(observed_days) != len(wanted) or set(observed_days) != wanted
            or receipt["windows_requested"] != len(wanted)):
        raise ValueError("Depth audit must cover the predeclared development dates only")
    complete = sum(row["status"] == "bounded_window_read" for row in windows)
    if complete != receipt["windows_read"] or len(windows) - complete != receipt["windows_unknown"]:
        raise ValueError("Window counts do not reconcile with receipt")
    return [(row, roster[row["date_et"]]) for row in windows], {**window_hashes, **manifest_hashes}


def candidate_window(window, roster):
    day, slug = window["date_et"], window["event_group"]
    cutoff = datetime.fromisoformat(window["cutoff_utc"])
    end = datetime.fromisoformat(window["end_utc_exclusive"])
    conditions = set(roster["case_to_condition"].values())
    if (roster["event_date_et"] != day or slug != roster["event_group"] or not SLUG.fullmatch(slug)
            or cutoff != datetime.fromisoformat(day + "T10:00:00+00:00")
            or cutoff != datetime.fromisoformat(roster["decision_time_utc"]) or end != cutoff + timedelta(minutes=15)
            or roster["cases"] != 11 or len(roster["case_to_condition"]) != len(conditions)
            or window["roster_conditions"] != len(conditions) or len(conditions) != 11
            or any(not IDENTITY["CONDITION_ID"].fullmatch(condition) for condition in conditions)):
        raise ValueError("Depth date, condition roster or UTC clock does not match the common input record")
    observation = window["observation"]
    result = {
        "date_et": day,
        "event_group": slug,
        "cutoff_utc": cutoff.isoformat(),
        "window_end_utc_exclusive": end.isoformat(),
        "archive_window_status": window["status"],
        "snapshots": [],
    }
    if window["status"] != "bounded_window_read":
        if observation is not None:
            raise ValueError("An unsuccessful depth window contains purported observations")
        return {**result, "identity_status": "depth_window_unknown"}, conditions

    snapshots = []
    for index, row in enumerate(observation["snapshots"], start=1):
        condition, token = row["condition_id"], row["asset_id"]
        received_ms, venue_ms = row["collector_received_ms_after_cutoff"], row["venue_event_ms_after_cutoff"]
        if (condition not in conditions or not IDENTITY["TOKEN_ID"].fullmatch(token)
                or type(received_ms) is not int or type(venue_ms) is not int or not 0 <= venue_ms <= received_ms < 900000):
            raise ValueError("A recorded snapshot falls outside the condition or clock window")
        snapshots.append({
            "source_snapshot_ordinal": index,
            "condition_id": condition,
            "asset_id": token,
            "venue_at_utc": (cutoff + timedelta(milliseconds=venue_ms)).isoformat(timespec="milliseconds"),
            "collector_received_at_utc": (cutoff + timedelta(milliseconds=received_ms)).isoformat(timespec="milliseconds"),
        })
    terminal_windows = [view for view in observation["by_window"] if view["window_seconds_exclusive"] == 900]
    if len(terminal_windows) != 1 or terminal_windows[0]["qualifying_direct_snapshots"] != len(snapshots):
        raise ValueError("Observed snapshot count does not reconcile with the 15-minute window")
    status = "positive_snapshot_pending_identity" if snapshots else "no_positive_snapshot_observed"
    return {**result, "snapshots": snapshots, "identity_status": status}, conditions


def market_mapping(response, slug, conditions):
    event = json.loads(response, object_hook=IDENTITY["project_identity_fields"])
    if (not isinstance(event, dict) or event.get("slug") != slug
            or not isinstance(event.get("markets"), list) or len(event["markets"]) != len(conditions)):
        raise ValueError("Gamma event does not match the bound slug or contract count")
    identities = {}
    for market in event["markets"]:
        condition = market["conditionId"]
        if condition not in conditions or condition in identities:
            raise ValueError("Gamma contract IDs differ from the bound condition roster")
        identities[condition] = IDENTITY["label_tokens"](market)
    if identities.keys() != conditions or len({asset for names in identities.values() for asset in names.values()}) != 2 * len(conditions):
        raise ValueError("Gamma token identities do not form the required distinct Yes/No pairs")
    return identities


def public_mapping(slug, conditions):
    url = IDENTITY["GAMMA"] + slug
    response = subprocess.run(
        ["curl", "--disable", "--silent", "--show-error",
         "--max-time", "15", "--max-filesize", "900000",
         "--write-out", "\n%{http_code}", url],
        capture_output=True, check=False,
    )
    if response.returncode:
        return url, None, f"transport_error_{response.returncode}", None
    payload, raw_status = response.stdout.rsplit(b"\n", 1)
    status = int(raw_status)
    if status != 200:
        return url, status, "gamma_http_failure", None
    try:
        identities = market_mapping(payload, slug, conditions)
    except (ValueError, KeyError, TypeError):
        return url, status, "gamma_identity_unverified", None
    return url, status, "gamma_identity_verified", identities


def observations_with_identity(candidate, identities):
    snapshots = []
    for row in candidate["snapshots"]:
        side = next((side for side, asset in identities[row["condition_id"]].items() if asset == row["asset_id"]), None)
        snapshots.append({**row, "token_side": side})
    return snapshots


def bind_identity(candidates, lookup=public_mapping):
    results, attempts, stop = [], 0, False
    for candidate, conditions in candidates:
        if not candidate["snapshots"]:
            results.append(candidate)
            continue
        if stop:
            results.append({**candidate, "identity_status": "not_attempted_after_access_limit",
                            "snapshots": [{**row, "token_side": None} for row in candidate["snapshots"]]})
            continue
        url, status, identity_status, identities = lookup(candidate["event_group"], conditions)
        attempts += 1
        stop = status in {401, 403, 429}
        evidence = {
            "gamma_url": url,
            "gamma_http_status": status,
            "identity_status": identity_status,
            "gamma_static_condition_token_sha256": None,
            "snapshots": [{**row, "token_side": None} for row in candidate["snapshots"]],
        }
        if identities is not None:
            snapshots = observations_with_identity(candidate, identities)
            evidence.update(
                snapshots=snapshots,
                gamma_static_condition_token_sha256=IDENTITY["digest"](IDENTITY["json_bytes"](identities)),
                identity_status=("all_snapshot_ids_verified" if all(row["token_side"] for row in snapshots)
                                 else "one_or_more_snapshot_ids_unverified"),
            )
        results.append({**candidate, **evidence})
    return results, attempts


def main():
    if OUTPUT.exists():
        raise FileExistsError(f"Use a new evidence directory instead of overwriting {OUTPUT}")
    source_rows, inputs = load_inputs()
    candidates = [candidate_window(window, roster) for window, roster in source_rows]
    results, attempts = bind_identity(candidates)
    checked = sum(len(event["snapshots"]) for event in results)
    verified = sum(row["token_side"] is not None for event in results for row in event["snapshots"])
    now = datetime.now(UTC)
    runner = Path(__file__).resolve()
    ledger_file = OUTPUT / "snapshot_token_identities.json"
    ledger_bytes = IDENTITY["json_bytes"]({
        "recorded_at_utc": now.isoformat(),
        "development_only": True,
        "gamma_static_fields": sorted(IDENTITY["IDENTITY_FIELDS"]),
        "results": results,
        "interpretation": "Yes/No identifies the token side, not the outcome that won. Timestamps describe snapshot observation, not continuous coverage or an executable fill.",
    })
    completion = {
        "state": "development_snapshot_token_identity_audited",
        "recorded_at_utc": now.isoformat(),
        "gamma_public_metadata_gets": attempts,
        "positive_snapshot_dates": sum(bool(event["snapshots"]) for event in results),
        "snapshot_records": checked,
        "snapshot_tokens_verified": verified,
        "snapshot_tokens_unknown": checked - verified,
        "archive_windows_unknown": sum(event["identity_status"] == "depth_window_unknown" for event in results),
        "input_files_sha256": {**inputs, str(runner): IDENTITY["digest"](runner.read_bytes()),
                               str(IDENTITY_SCRIPT): IDENTITY["digest"](IDENTITY_SCRIPT.read_bytes())},
        "files_sha256": {ledger_file.name: IDENTITY["digest"](ledger_bytes)},
        "settlement_fields_used": 0,
        "depth_requests_made": 0,
        "method_outputs_used": 0,
        "market_orders_simulated": 0,
        "strategy_returns_computed": False,
        "formal_protocol_frozen": False,
    }
    OUTPUT.mkdir()
    ledger_file.write_bytes(ledger_bytes)
    (OUTPUT / "completion.json").write_bytes(IDENTITY["json_bytes"](completion))
    print(f"{attempts} static Gamma lookups, {verified}/{checked} snapshot token records verified")


if __name__ == "__main__":
    main()
