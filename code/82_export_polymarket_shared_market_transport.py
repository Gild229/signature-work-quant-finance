from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path


ROOT = Path("/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009")
SOURCE = ROOT / "polymarket_nov24_shared_input_20261126"
OUTPUT = ROOT / "polymarket_nov24_shared_market_transport_20261126"
SCHEMA = "polymarket_shared_market_transport_v1"
TICK = timedelta(milliseconds=1)
ROW_FIELDS = ("condition_index", "received_offset_ms", "reported_receive_lag_ms", "token_index",
              "reported_token_price", "reported_token_size", "reported_side")
SOURCE_FIELDS = ("condition_id", "strike_usdt", "asset_id", "token_side", "venue_at_utc", "received_at_utc",
                 "recv_lag_ms", "reported_token_price", "reported_token_size", "reported_side")
SIDES = ("yes", "no")


def digest(payload):
    return sha256(payload).hexdigest()


def compact_bytes(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode() + b"\n"


def make_transport(packet):
    if packet["schema"] != "polymarket_nov24_shared_market_input_v1":
        raise ValueError("Unexpected source packet schema")
    conditions = packet["conditions"]
    indexes = {row["condition_id"]: index for index, row in enumerate(conditions)}
    if len(indexes) != len(conditions):
        raise ValueError("Duplicate condition in shared market input")
    start = datetime.fromisoformat(packet["start_inclusive_utc"])
    cutoff = datetime.fromisoformat(packet["decision_time_utc"])
    if start.utcoffset() != timedelta(0) or cutoff.utcoffset() != timedelta(0) or not start < cutoff:
        raise ValueError("Expected ordered UTC information boundaries")
    rows = []
    last_received = None
    for row in packet["observations"]:
        received = datetime.fromisoformat(row["received_at_utc"])
        elapsed = received - start
        if (received.utcoffset() != timedelta(0) or not start <= received < cutoff
                or elapsed % TICK or (last_received is not None and received < last_received)):
            raise ValueError("Unexpected archive clock, precision or packet order")
        last_received = received
        rows.append([indexes[row["condition_id"]], elapsed // TICK, row["recv_lag_ms"],
                     SIDES.index(row["token_side"]), row["reported_token_price"], row["reported_token_size"],
                     row["reported_side"]])
    return {"schema_version": SCHEMA, "event_group": packet["event_group"], "event_date_et": packet["event_date_et"],
            "window_start_utc": packet["start_inclusive_utc"], "cutoff_exclusive_utc": packet["decision_time_utc"],
            "condition_index_base": 0, "token_index_order": list(SIDES), "conditions": conditions,
            "trade_columns": list(ROW_FIELDS), "trade_rows": rows}


def market_rows(transport):
    start = datetime.fromisoformat(transport["window_start_utc"])
    if (transport["schema_version"] != SCHEMA or transport["trade_columns"] != list(ROW_FIELDS)
            or transport["condition_index_base"] != 0 or tuple(transport["token_index_order"]) != SIDES):
        raise ValueError("Invalid compact market transport schema")
    for index, receive_ms, lag_ms, token_index, price, size, side in transport["trade_rows"]:
        contract, token_side = transport["conditions"][index], SIDES[token_index]
        yield (contract["condition_id"], contract["strike_usdt"], contract[f"{token_side}_asset_id"], token_side,
               (start + (receive_ms - lag_ms) * TICK).isoformat(), (start + receive_ms * TICK).isoformat(),
               lag_ms, price, size, side)


def main():
    receipt_path, input_path = SOURCE / "completion.json", SOURCE / "common_market_input.json"
    input_receipt_raw, input_raw = receipt_path.read_bytes(), input_path.read_bytes()
    receipt, packet = json.loads(input_receipt_raw), json.loads(input_raw)
    raw_digest = digest(input_raw)
    if receipt["packet_sha256"] != raw_digest or receipt["files_sha256"][input_path.name] != raw_digest:
        raise ValueError("Shared point-in-time packet differs from its evidence receipt")
    transport = make_transport(packet)
    compact = compact_bytes(transport)
    roundtrip = list(market_rows(json.loads(compact)))
    source = [tuple(row[key] for key in SOURCE_FIELDS) for row in packet["observations"]]
    if transport["conditions"] != packet["conditions"] or roundtrip != source:
        raise ValueError("The transport altered a condition or model-visible trade datum")
    OUTPUT.mkdir()
    dest = OUTPUT / "shared_market_transport.json"
    dest.write_bytes(compact)
    report = {"status": "verified_roundtrip_market_fields", "recorded_at_utc": datetime.now(UTC).isoformat(),
              "conditions": len(transport["conditions"]), "observations": len(roundtrip),
              "source_packet_bytes": len(input_raw), "compact_transport_bytes": len(compact),
              "input_files_sha256": {str(receipt_path): digest(input_receipt_raw), str(input_path): raw_digest},
              "files_sha256": {dest.name: digest(compact)}, "runner_sha256": digest(Path(__file__).read_bytes()),
              "forecasts_generated": False, "features_aggregated": False, "settlement_outcomes_read": False,
              "orders_simulated": 0, "strategy_returns_calculated": False,
              "lineage_mapping": "Observation array position maps to the same position in the bound source packet. Transaction, archive and generation identifiers remain in that source packet.",
              "limits": "Encoding of market observations for offline development. No prompt, feature representation, trade direction inference, forecast, execution rule or historical test is adopted."}
    (OUTPUT / "completion.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
