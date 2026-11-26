import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
import runpy
import subprocess
from time import sleep


BASE_RUNNER = Path(__file__).with_name("61_audit_polymarket_v31_manifest_coverage.py")
SOURCE = runpy.run_path(str(BASE_RUNNER))
ROOT = SOURCE["ROOT"]
DATE = "2026-11-24"
START = datetime(2026, 11, 24, 5, tzinfo=UTC)
CUTOFF = datetime(2026, 11, 24, 11, tzinfo=UTC)
TAGS = (None, "bitcoin")
ROLES = ("lean", "provenance")
MARKER_NAMES = ("witness", "capture", "boundary", "clock", "recorder", "verify_report", "hour_checks")


def base_row(hour):
    return {"event_date_et": DATE, "hour_utc": hour.strftime("%Y-%m-%dT%H"),
            "hour_start_utc": hour.isoformat(), "hour_end_utc": (hour + timedelta(hours=1)).isoformat(),
            "diagnostic_cutoff_utc": CUTOFF.isoformat(), "diagnostic_cutoff_et": CUTOFF.astimezone(SOURCE["NY"]).isoformat(),
            "manifest_url": f"{SOURCE['BASE']}/{hour:%Y-%m-%d/%H/%Y-%m-%dT%H}.manifest.json",
            "manifest_state": None, "http_status": None, "manifest_generation": None, "manifest_sha256": None,
            "manifest_response_bytes": 0, "retrieved_at_utc": None, "crypto_files": [],
            "capture_metadata": None, "capture_marker_files": [], "unknown_reason": None}


def crypto_files(payload, hour):
    files = []
    for entry in payload["files"]:
        tag, role, part = entry.get("sub_tag"), entry.get("role"), entry.get("part")
        if entry.get("category") != "crypto" or tag not in TAGS or role not in ROLES:
            continue
        if part is not None and (type(part) is not int or part <= 0):
            raise ValueError("Invalid crypto partition number")
        unit = "" if tag is None else f".{tag}"
        piece = "" if part is None else f".p{part}"
        provenance = "" if role == "lean" else ".provenance"
        expected = f"{hour}.crypto{unit}{piece}{provenance}.parquet"
        exact = SOURCE["file_record"](entry)
        if (exact["file"] != expected or type(exact["bytes"]) is not int or exact["bytes"] <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", exact["sha256"])):
            raise ValueError("Unexpected file path, byte count or digest")
        files.append(exact)
    groups = {role: Counter((entry["sub_tag"], entry["part"]) for entry in files if entry["role"] == role)
              for role in ROLES}
    paired = bool(files) and groups["lean"] == groups["provenance"] and all(n == 1 for n in groups["lean"].values())
    return files, paired


def marker_entry(entry, role):
    path = entry.get("file", entry.get("object", entry.get("path")))
    digest = entry.get("sha256")
    size = entry.get("size", entry.get("bytes"))
    if not isinstance(path, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    return {"file": path, "role": role, "bytes": size if type(size) is int and size >= 0 else None, "sha256": digest}


def capture_identity(payload):
    markers = {}
    for entry in payload["files"]:
        name = str(entry.get("file", ""))
        if any(marker in name for marker in MARKER_NAMES):
            marker = marker_entry(entry, entry.get("role"))
            if marker:
                markers[marker["file"]] = marker
    companions = payload.get("companions") or {}
    entries = companions.items() if isinstance(companions, dict) else (
        (entry.get("role", ""), entry) for entry in companions if isinstance(entry, dict))
    for role, entry in entries:
        if isinstance(role, str) and any(marker in role for marker in MARKER_NAMES) and isinstance(entry, dict):
            marker = marker_entry(entry, role)
            if marker:
                markers.setdefault(marker["file"], marker)
    witness = payload.get("witness_stats")
    if isinstance(witness, dict):
        marker = marker_entry(witness, "witness_stats")
        if marker:
            markers.setdefault(marker["file"], marker)
    capture = {name: payload.get(name) for name in ("hour_utc", "layout_version", "primary_witness",
                                                   "source_witness", "receive_time_precision", "witness_stats_sha256")}
    return capture, sorted(markers.values(), key=lambda item: item["file"])


def retrieve(row):
    result = subprocess.run(["curl", "--silent", "--show-error", "--max-time", "15", "--max-filesize",
                             str(SOURCE["MAX_MANIFEST_BYTES"]), "--dump-header", "/dev/stderr", row["manifest_url"]],
                            capture_output=True, check=False)
    report = result.stderr.decode("iso-8859-1")
    statuses = re.findall(r"^HTTP/\S+ (\d{3})", report, re.MULTILINE)
    status = int(statuses[-1]) if statuses else None
    row.update(http_status=status, manifest_response_bytes=len(result.stdout), retrieved_at_utc=datetime.now(UTC).isoformat())
    if status in (401, 403, 429):
        return {**row, "manifest_state": "access_limited", "unknown_reason": f"HTTP {status}"}, True
    if result.returncode:
        return {**row, "manifest_state": "request_failed", "unknown_reason": f"curl exit {result.returncode}"}, False
    if status != 200:
        state = "manifest_not_found" if status == 404 else "unexpected_http_status"
        return {**row, "manifest_state": state, "unknown_reason": f"HTTP {status}"}, False
    try:
        payload = json.loads(result.stdout)
        clocks = [str(payload.get(key, "")).replace(" ", "T")[:13] for key in ("hour", "hour_utc")]
        if row["hour_utc"] not in clocks or not payload["generation"]:
            raise ValueError("Manifest hour or generation differs from the request")
        files, paired = crypto_files(payload, row["hour_utc"])
        capture, markers = capture_identity(payload)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        return {**row, "manifest_state": "manifest_unverified", "unknown_reason": f"{type(error).__name__}: {error}"}, False
    state = "published_crypto_pair" if paired else ("published_crypto_pair_incomplete" if files else "no_crypto_listed")
    unknown = None if paired else "The manifest did not bind the requested lean and provenance together."
    return {**row, **SOURCE["file_totals"](files), "manifest_state": state, "manifest_generation": payload["generation"],
            "manifest_sha256": SOURCE["digest"](result.stdout), "crypto_files": files, "capture_metadata": capture,
            "capture_marker_files": markers, "unknown_reason": unknown}, False


def run(folder):
    folder.mkdir(parents=True, exist_ok=False)
    rows, stopped, attempted = [], False, 0
    for offset in range(6):
        row = base_row(START + timedelta(hours=offset))
        if stopped:
            row.update(manifest_state="unvisited_after_access_limit", unknown_reason="Earlier request was access-limited.")
        else:
            if attempted:
                sleep(SOURCE["INTERVAL_SECONDS"])
            row, stopped = retrieve(row)
            attempted += 1
        rows.append(row)
    path = folder / "hour_coverage.jsonl"
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))
    digest = SOURCE["digest"]
    report = {"recorded_at_utc": datetime.now(UTC).isoformat(),
              "scope": {"event_date_et": DATE, "hour_start_utc": START.isoformat(),
                        "cutoff_exclusive_utc": CUTOFF.isoformat(), "diagnostic_cutoff_et": CUTOFF.astimezone(SOURCE["NY"]).isoformat()},
              "status": "partial_after_access_limit" if stopped else "completed_manifest_check",
              "live_manifest_requests": attempted, "retries": 0, "manifest_response_bytes": sum(r["manifest_response_bytes"] for r in rows),
              "manifest_states": dict(Counter(row["manifest_state"] for row in rows)),
              "manifest_hours": [row["hour_utc"] for row in rows], "raw_parquet_bytes_fetched": 0,
              "source_docs": [SOURCE["FORMAT"]], "gamma_requests": 0, "settlement_outcomes_read": False,
              "limits": ["Only the public hour manifests were requested. The crypto file records retain the base and bitcoin units only.",
                         "Marker paths and digests are publisher metadata. Marker contents, length if unlisted and source coverage were not independently checked.",
                         "The hour is a publication partition. Any eventual reader must filter actual reconstructed receipts strictly before the cutoff.",
                         "Manifest availability does not establish scope-level trade presence, order-book completeness or executable liquidity."],
              "runner_sha256": digest(Path(__file__).read_bytes()), "base_runner_sha256": digest(BASE_RUNNER.read_bytes()),
              "files_sha256": {path.name: digest(path.read_bytes())}}
    SOURCE["write_json"](folder / "completion.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_nov24_precutoff_manifest_20261126")
    run(parser.parse_args().output)
