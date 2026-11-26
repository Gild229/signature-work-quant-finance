import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from time import sleep


ROOT = Path.home() / "Documents/ChatGPT/SW/evidence/restart_20261009"
CATALOG = ROOT / "polymarket_nov21_25_v31_manifest_20261126"
DEPTH = ROOT / "polymarket_nov21_24_v31_depth_20261126"
DATES = ("2026-11-21", "2026-11-22", "2026-11-23", "2026-11-24")
FORMAT = "https://archive.pendulumflow.com/formats/v3.1"
GLOSSARY = "https://archive.pendulumflow.com/glossary"
PROVIDER_AUDIT = "https://archive.pendulumflow.com/audit/v31"
MAX_MANIFEST_BYTES = 1_000_000
MAX_WITNESS_BYTES = 262_144


def digest(body):
    return sha256(body).hexdigest()


def bound(folder, filename, hashes):
    binding, source = folder / "completion.json", folder / filename
    receipt, payload = binding.read_bytes(), source.read_bytes()
    if json.loads(receipt)["files_sha256"][filename] != digest(payload):
        raise ValueError(f"The retained source changed: {filename}")
    hashes.update({str(binding): digest(receipt), str(source): digest(payload)})
    return payload


def source_hours(hashes):
    catalog = [json.loads(line) for line in bound(CATALOG, "date_coverage.jsonl", hashes).splitlines()]
    depth = json.loads(bound(DEPTH, "date_depth_summary.json", hashes))
    for day in DATES:
        row, = (row for row in catalog if row["event_date_et"] == day)
        existing, = (row for row in depth if row["event_date_et"] == day)
        url = f"https://dl.pendulumflow.com/v3.1/{day}/11/{day}T11.manifest.json"
        if (row["manifest_state"] != "published_crypto_pair" or not existing["status"].startswith("bounded_book_rows_checked")
                or row["manifest_url"] != url or any(row[key] != existing[key] for key in
                                                      ("manifest_url", "manifest_sha256", "manifest_generation"))):
            raise ValueError(f"No exact bound manifest and direct-book audit for {day}")
        yield row


def transfer(url, limit, head=False):
    command = ["curl", "--silent", "--show-error", "--max-time", "12", "--max-filesize", str(limit)]
    command += ["--head"] if head else ["--dump-header", "/dev/stderr"]
    result = subprocess.run([*command, url], capture_output=True, check=False)
    trace = (result.stdout if head else result.stderr).decode("iso-8859-1")
    headers = {}
    for line in trace.splitlines():
        if line.startswith("HTTP/"):
            headers = {"status": int(line.split()[1])}
        elif ":" in line:
            name, value = line.split(":", 1)
            headers[name.casefold()] = value.strip()
    transport = {"curl_exit": result.returncode, "http_status": headers.get("status"),
                 "content_length": headers.get("content-length"), "object_sha256": headers.get("x-bz-info-sha256")}
    return transport, b"" if head else result.stdout


def read_manifest(row, staged):
    day = row["event_date_et"]
    if staged is None:
        return transfer(row["manifest_url"], MAX_MANIFEST_BYTES)
    record = json.loads((staged / f"{day}.transport.json").read_bytes())
    status = record["header_status_lines"]
    record["http_status"] = int(status[-1].split()[1]) if status else None
    return record, (staged / f"{day}.manifest.json").read_bytes()


def project_recorders(manifest):
    source = manifest.get("derived_from", {}).get("source_manifest", {})
    staged = manifest.get("staged_not_merged") or {}
    return {"primary_witness": manifest.get("primary_witness"), "primary_reason": manifest.get("primary_reason"),
            "expected_witness_codes": manifest.get("witnesses"),
            "source_v3_reported_captured_witnesses": source.get("witnesses_captured"),
            "source_v3_reported_merged_witnesses": source.get("witnesses_merged"),
            "source_v3_merge_set_reason": source.get("merge_set_reason"),
            "source_v3_nominal_merge_set_size": source.get("merge_set_size"),
            "staged_not_merged": {name: {key: row.get(key) for key in ("gap_records", "rows", "bytes")}
                                  for name, row in staged.items()},
            "recorder_block_present": manifest.get("recorders") is not None,
            "connection_events_explicitly_absent": "connection_events" in (manifest.get("absent_fields") or []),
            "receive_time_precision": manifest.get("receive_time_precision")}


def witness_stats(row, manifest, staged):
    day = row["event_date_et"]
    name, expected = manifest.get("witness_stats"), manifest.get("witness_stats_sha256")
    if name != f"{day}T11.witness_stats.json" or not re.fullmatch(r"[0-9a-f]{64}", expected or ""):
        return {"state": "exact_sidecar_path_or_digest_unbound", "http_requests": 0}
    url = row["manifest_url"].rsplit("/", 1)[0] + "/" + name
    result = {"url": url, "expected_sha256_from_manifest": expected, "http_requests": 1, "fetched_body_bytes": 0}
    transport = None
    if staged is None:
        head, _ = transfer(url, MAX_WITNESS_BYTES, head=True)
    else:
        transport = json.loads((staged / f"{day}.witness_transport.json").read_bytes())
        if transport["url"] != url:
            raise ValueError("Staged witness transport targets a different path")
        head = transport["head"]
    result["head_transport"] = head
    if head["curl_exit"] != 0 or head["http_status"] != 200:
        return {**result, "state": "not_available_at_exact_path" if head["http_status"] == 404 else "source_head_unverified"}
    size = head["content_length"]
    if (not isinstance(size, str) or not size.isdecimal() or not 0 < int(size) <= MAX_WITNESS_BYTES
            or head["object_sha256"] not in (expected, None)):
        return {**result, "state": "sidecar_length_or_identity_unverified"}
    if transport is None:
        body_receipt, raw = transfer(url, int(size))
    else:
        body_receipt, raw = transport["body"], (staged / f"{day}.witness_stats.json").read_bytes()
    result.update(http_requests=2, fetched_body_bytes=len(raw), body_transport=body_receipt)
    if (body_receipt["curl_exit"] != 0 or body_receipt["http_status"] != 200 or len(raw) != int(size)
            or digest(raw) != expected):
        return {**result, "state": "sidecar_body_unverified"}
    document = json.loads(raw)
    fields = ("witnesses_captured", "witnesses_merged", "expected_witnesses", "merged_witnesses", "primary_witness", "gap_records")
    projected = {key: document[key] for key in fields if key in document}
    return {**result, "state": "sidecar_body_hash_matched", "body_sha256": digest(raw), "projected_fields": projected}


def audit(row, staged):
    transport, payload = read_manifest(row, staged)
    result = {key: row[key] for key in ("event_date_et", "diagnostic_cutoff_utc", "manifest_url", "manifest_generation", "manifest_sha256")}
    result.update(manifest_transport=transport, manifest_response_bytes=len(payload),
                  market_specific_capture_complete=False, continuous_arrival_book_verified=False)
    if (transport["curl_exit"] != 0 or transport["http_status"] != 200 or len(payload) > MAX_MANIFEST_BYTES
            or digest(payload) != row["manifest_sha256"]):
        return {**result, "manifest_status": "unverified", "recorder_gap_evidence": "manifest_unverified"}
    manifest = json.loads(payload)
    if manifest["generation"] != row["manifest_generation"] or manifest["hour_utc"] != row["diagnostic_cutoff_utc"]:
        return {**result, "manifest_status": "unverified_generation_or_hour", "recorder_gap_evidence": "manifest_unverified"}
    checks = {key: {field: manifest[key].get(field) for field in ("status", "verified", "verify_check_id")}
              for key in ("mirror_audit", "book_audit")}
    declared = [row["file"] for row in manifest["files"] if row["file"].endswith(".verify_report.json")]
    proof = ("published_verify_report_digest_unbound" if not any(check["verify_check_id"] for check in checks.values())
             else "manifest_verify_digest_present_not_probed")
    status = project_recorders(manifest)
    source = witness_stats(row, manifest, staged)
    return {**result, "manifest_status": "exact_manifest_hash_and_generation_matched",
            "verification_scope": {"layout_status": manifest.get("layout_check"), "layout_check_reasons": manifest.get("layout_check_reasons"),
                                   "boundary_equal": manifest.get("boundary_equal"), "boundary_guard": manifest.get("boundary_guard"),
                                   "audit_blocks": checks, "verify_files_in_manifest": declared, "verify_report_state": proof},
            "recorder_metadata": status, "witness_stats_sidecar": source,
            "recorder_gap_evidence": "no_connection_logs_or_exact_sidecar_body" if status["connection_events_explicitly_absent"]
                                     and source["state"] != "sidecar_body_hash_matched" else "no_market_level_sequence_attestation"}


def run(output, staged):
    bindings = {}
    rows = []
    for row in source_hours(bindings):
        if rows and staged is None:
            sleep(1)
        rows.append(audit(row, staged))
    output.mkdir(parents=True, exist_ok=False)
    path = output / "hour_continuity.json"
    path.write_text(json.dumps(rows, sort_keys=True, indent=2) + "\n")
    report = {"recorded_at_utc": datetime.now(UTC).isoformat(), "status": "completed_metadata_audit",
              "fixed_dates_et": DATES, "diagnostic_hour_utc": "11:00–12:00 UTC",
              "transport_mode": "bound_exact_requests_before_projection" if staged else "direct_exact_requests",
              "manifest_get_count": len(rows), "witness_sidecar_head_count": sum(
                  row.get("witness_stats_sidecar", {}).get("http_requests", 0) > 0 for row in rows),
              "witness_sidecar_body_get_count": sum(row.get("witness_stats_sidecar", {}).get("http_requests", 0) == 2 for row in rows),
              "manifest_status_counts": dict(Counter(row["manifest_status"] for row in rows)),
              "witness_stats_status_counts": dict(Counter(row.get("witness_stats_sidecar", {}).get("state", "not_attempted") for row in rows)),
              "source_docs": [FORMAT, GLOSSARY, PROVIDER_AUDIT],
              "input_files_sha256": bindings, "runner_sha256": digest(Path(__file__).read_bytes()),
              "files_sha256": {path.name: digest(path.read_bytes())},
              "continuity_established": False, "market_data_file_bytes_fetched": 0, "settlement_outcomes_read": False,
              "models_run": 0, "orders_placed": 0, "retries": 0,
              "limits": ["An archive layout check is not a continuity check and does not certify an exact recorder's subscription for a market.",
                         "Expected recorders, staged but unmerged captures and publisher-reported v3 merged contributors are distinct.",
                         "An HTTP 404 at a named path says nothing about the recorder's historical presence or outages.",
                         "Only source status, recorder identities and integrity information are kept. No alternative or guessed sidecar paths were probed."]}
    (output / "completion.json").write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "polymarket_nov21_24_v31_continuity_20261126")
    parser.add_argument("--staged-evidence", type=Path)
    args = parser.parse_args()
    run(args.output, args.staged_evidence)
