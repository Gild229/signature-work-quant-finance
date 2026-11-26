import argparse
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re


SIDES = ("bids", "asks")
DIGEST = re.compile("[0-9a-f]{64}")


@dataclass(frozen=True)
class Stream:
    source: str
    session: str
    condition: str
    asset: str


@dataclass(frozen=True)
class Coverage:
    stream: Stream
    from_capture_utc: datetime
    through_capture_utc: datetime
    first_sequence: int
    last_sequence: int
    completeness_evidence_sha256: str
    normalized_segment_sha256: str


@dataclass(frozen=True)
class Message:
    stream: Stream
    sequence: int
    venue_at: datetime
    captured_at: datetime
    kind: str
    levels: tuple
    source_record_sha256: str


@dataclass(frozen=True)
class ReplayState:
    stream: Stream
    bids: tuple
    asks: tuple
    seed_clocks: tuple
    bid_clocks: tuple
    ask_clocks: tuple
    evidence_id: str


def is_utc(value):
    return value.utcoffset() == timedelta(0)


def payload_digest(messages):
    serialized = [
        [message.stream.source, message.stream.session, message.stream.condition, message.stream.asset,
         message.sequence, message.venue_at.isoformat(), message.captured_at.isoformat(), message.kind,
         message.levels, message.source_record_sha256]
        for message in messages
    ]
    return sha256(json.dumps(serialized, separators=(",", ":"), default=str, allow_nan=False).encode()).hexdigest()


def apply_message(levels, message):
    if message.kind == "reset":
        if message.levels:
            raise ValueError("Reset events cannot carry levels")
        return None
    if (message.kind not in {"snapshot", "size_updates"} or not isinstance(message.levels, tuple)
            or message.kind == "size_updates" and not message.levels):
        raise ValueError("Unknown normalized market message")
    if message.kind == "snapshot":
        fresh = dict(zip(SIDES, ({}, {}), strict=True))
    else:
        fresh = {side: dict(entries) for side, entries in levels.items()} if levels is not None else None
    seen = set()
    for level in message.levels:
        if not isinstance(level, tuple) or len(level) != 3:
            raise ValueError("Expected a normalized side, price and size")
        side, price, size = level
        if (side not in SIDES or not isinstance(price, Decimal) or not isinstance(size, Decimal)
                or not price.is_finite() or not size.is_finite()):
            raise ValueError("Expected exact finite price and size")
        allowed_size = size > 0 if message.kind == "snapshot" else size >= 0
        if not 0 < price < 1 or not allowed_size or (side, price) in seen:
            raise ValueError("Invalid price-size message")
        seen.add((side, price))
        if fresh is not None:
            if size:
                fresh[side][price] = size
            else:
                fresh[side].pop(price, None)
    return fresh


def replay(stream, messages, query_utc, coverage):
    if not is_utc(query_utc):
        raise ValueError("Use an explicit UTC query clock")
    if coverage is None:
        return "unverified_capture_coverage", None
    if (stream != coverage.stream or not all(is_utc(clock) for clock in (coverage.from_capture_utc, coverage.through_capture_utc))
            or not coverage.from_capture_utc < coverage.through_capture_utc
            or type(coverage.first_sequence) is not int or type(coverage.last_sequence) is not int
            or not 0 <= coverage.first_sequence <= coverage.last_sequence
            or not DIGEST.fullmatch(coverage.completeness_evidence_sha256)
            or not DIGEST.fullmatch(coverage.normalized_segment_sha256)):
        raise ValueError("Invalid bound coverage metadata")
    if not coverage.from_capture_utc <= query_utc <= coverage.through_capture_utc:
        return "query_outside_evidenced_capture_coverage", None
    if any(message.stream != stream or not is_utc(message.captured_at) for message in messages):
        raise ValueError("Each message must bind to the same source, session, condition and asset with UTC capture")
    if len(messages) != coverage.last_sequence - coverage.first_sequence + 1:
        return "incomplete_certified_segment", None
    for sequence, message in enumerate(messages, coverage.first_sequence):
        if type(message.sequence) is not int or message.sequence != sequence:
            return "missing_or_conflicting_stream_sequence", None
        if not coverage.from_capture_utc <= message.captured_at <= coverage.through_capture_utc:
            raise ValueError("Message is outside the certified stream segment")
    if any(before.captured_at > after.captured_at for before, after in zip(messages, messages[1:])):
        return "capture_order_conflict", None
    if any(message.captured_at == query_utc for message in messages):
        return "capture_time_tie", None
    if payload_digest(messages) != coverage.normalized_segment_sha256:
        return "normalized_payload_digest_mismatch", None

    levels, seed_clocks, side_clocks = None, None, {}
    used_ids = set()
    last = None
    for message in messages:
        if message.captured_at >= query_utc:
            break
        if (not is_utc(message.venue_at) or message.venue_at > message.captured_at
                or last and last.venue_at > message.venue_at):
            return "venue_clock_conflict", None
        identifier = message.source_record_sha256
        if not DIGEST.fullmatch(identifier) or identifier in used_ids:
            return "invalid_or_reused_record_identity", None
        used_ids.add(identifier)
        try:
            levels = apply_message(levels, message)
        except (ValueError, ArithmeticError):
            return "malformed_market_message", None
        clocks = (message.venue_at, message.captured_at)
        if message.kind == "snapshot":
            seed_clocks = clocks
            side_clocks = dict.fromkeys(SIDES, clocks)
        elif levels is not None:
            for side, _, _ in message.levels:
                side_clocks[side] = clocks
        last = message

    if levels is None:
        return "no_full_snapshot_since_start_or_reset", None
    if not (levels["bids"] or levels["asks"]):
        return "observed_empty_book", None
    if not (levels["bids"] and levels["asks"]):
        return "observed_one_sided_book", None
    if max(levels["bids"]) >= min(levels["asks"]):
        return "locked_or_crossed_reconstructed_book", None
    proof = ":".join((coverage.completeness_evidence_sha256, coverage.normalized_segment_sha256, query_utc.isoformat()))
    return "reconstructed_displayed_book", ReplayState(
        stream, tuple(sorted(levels["bids"].items(), reverse=True)), tuple(sorted(levels["asks"].items())),
        seed_clocks, side_clocks["bids"], side_clocks["asks"], sha256(proof.encode()).hexdigest(),
    )


def fixture_levels(*values):
    return tuple((side, Decimal(price), Decimal(size)) for side, price, size in values)


def check_artificial():
    origin = datetime(2000, 1, 1, tzinfo=UTC)
    starts, capture, changed, reset_at, refreshed, query = (origin + timedelta(seconds=i) for i in (0, 1, 2, 3, 4, 5))
    stream = Stream("fixture_source", "fixture_session", "fixture_condition", "fixture_asset")
    seed = Message(stream, 7, capture, capture, "snapshot",
                   fixture_levels(("bids", "0.40", "6"), ("asks", "0.45", "12")), "b" * 64)
    update = Message(stream, 8, changed, changed, "size_updates",
                     fixture_levels(("asks", "0.45", "0"), ("asks", "0.47", "8"), ("bids", "0.40", "2")), "c" * 64)
    reset = Message(stream, 9, reset_at, reset_at, "reset", (), "d" * 64)
    restored = replace(seed, sequence=10, venue_at=refreshed, captured_at=refreshed, source_record_sha256="e" * 64)
    coverage = Coverage(stream, starts, query, 7, 8, "a" * 64, payload_digest([seed, update]))

    def fixture_replay(*messages, at=query, evidenced=True):
        evidence = replace(coverage, last_sequence=coverage.first_sequence + len(messages) - 1,
                           normalized_segment_sha256=payload_digest(messages)) if evidenced else None
        return replay(stream, messages, at, evidence)

    def state(*messages, at=query, evidenced=True):
        return fixture_replay(*messages, at=at, evidenced=evidenced)[0]

    status, book = replay(stream, [seed, update], query, coverage)
    assert status == "reconstructed_displayed_book" and book.seed_clocks == (capture, capture)
    assert book.ask_clocks == book.bid_clocks == (changed, changed)
    assert book.asks == ((Decimal("0.47"), Decimal("8")),) and book.bids == ((Decimal("0.40"), Decimal("2")),)
    assert replay(stream, [seed, update], query, coverage)[1].evidence_id == book.evidence_id
    assert state(seed, update, evidenced=False) == "unverified_capture_coverage"
    assert state(seed, update, at=query + timedelta(microseconds=1)) == "query_outside_evidenced_capture_coverage"
    assert replay(stream, [seed], query, coverage)[0] == "incomplete_certified_segment"
    changed_payload = replace(update, levels=fixture_levels(("asks", "0.47", "3")))
    assert replay(stream, [seed, changed_payload], query, coverage)[0] == "normalized_payload_digest_mismatch"
    ask_only = fixture_replay(seed, changed_payload)[1]
    assert ask_only.bid_clocks == (capture, capture) and ask_only.ask_clocks == (changed, changed)
    assert state(seed, replace(update, sequence=9)) == "missing_or_conflicting_stream_sequence"
    assert state(seed, replace(update, sequence=7)) == "missing_or_conflicting_stream_sequence"
    assert state(seed, replace(update, source_record_sha256=seed.source_record_sha256)) == "invalid_or_reused_record_identity"
    assert state(seed, replace(update, venue_at=query)) == "venue_clock_conflict"
    assert state(seed, replace(update, venue_at=starts)) == "venue_clock_conflict"
    assert state(replace(update, sequence=7), replace(seed, sequence=8)) == "capture_order_conflict"
    assert state(seed, update, at=changed) == "capture_time_tie"
    assert state(seed, update, at=capture + timedelta(microseconds=1)) == "reconstructed_displayed_book"
    assert replay(stream, [seed, update], capture + timedelta(microseconds=1), coverage)[1].asks == (
        (Decimal("0.45"), Decimal("12")),
    )
    assert state(seed, update, reset) == "no_full_snapshot_since_start_or_reset"
    assert state(seed, update, reset, restored) == "reconstructed_displayed_book"
    assert state(seed, update, reset, replace(update, sequence=10, venue_at=refreshed, captured_at=refreshed,
                                             source_record_sha256="f" * 64)) == "no_full_snapshot_since_start_or_reset"
    assert state(replace(seed, levels=())) == "observed_empty_book"
    assert state(replace(seed, levels=(seed.levels[0],))) == "observed_one_sided_book"
    assert state(seed, replace(update, levels=fixture_levels(("bids", "0.46", "3")))) == "locked_or_crossed_reconstructed_book"
    invalid = replace(update, levels=fixture_levels(("asks", "0.45", "0"), ("asks", "0.45", "3")))
    assert state(seed, invalid) == "malformed_market_message"
    assert state(seed, replace(update, levels=())) == "malformed_market_message"
    assert state(seed, replace(update, levels=(("asks", "0.44", "3"),))) == "malformed_market_message"
    foreign = replace(stream, asset="other_asset")
    try:
        state(seed, replace(update, stream=foreign))
    except ValueError:
        pass
    else:
        raise AssertionError("Accepted a message for another token")
    return ["apply_whole_size_update_and_zero_removal", "deterministic_evidence_binding", "no_unverified_coverage",
            "query_within_coverage", "missing_tail_messages", "bound_normalized_payload", "no_refresh_of_untouched_side",
            "sequence_gap", "duplicate_sequence", "duplicate_record_identity",
            "venue_after_capture",
            "venue_reversal", "capture_reversal", "strict_query_tie", "no_future_levels", "reset_invalidation",
            "snapshot_after_reset", "delta_after_reset_cannot_seed", "observed_empty", "observed_one_sided", "crossed_result",
            "atomic_rejection_of_duplicate_levels", "reject_empty_update", "reject_untyped_levels", "reject_other_asset"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    checks = check_artificial()
    result = {"recorded_at_utc": datetime.now(UTC).isoformat(), "state": "synthetic_book_replay_rehearsal_complete",
              "runner": str(Path(__file__).resolve()), "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
              "artificial_checks": checks, "artificial_checks_passed": len(checks),
              "prerequisite": "A provider adapter must independently establish complete capture through the query, bind the raw records, and supply independently verified first and last sequence and normalized segment digest. Do not derive the sequence endpoints from a possibly incomplete supplied list.",
              "clock_scope": "Saved clocks identify the seed and the most recent update on each side. They do not date every displayed level. This prototype does not decide freshness, tradability or fills.",
              "public_source_semantics": {
                  "market_message_schema": "https://docs.polymarket.com/asyncapi.json",
                  "candidate_provider_schema": "https://github.com/rocklabs-io/polymarket-dataset#1-clob-orderbook-events",
                  "coverage_limits": "Public schema documentation alone provides neither an independently verified sequence range nor a covered-through observation for the requested assets.",
              },
              "archive_provider_adapter_available": False, "market_messages_consumed": 0, "market_orders_simulated": 0,
              "market_returns_calculated": False, "formal_protocol_frozen": False}
    with args.output.open("x") as output:
        json.dump(result, output, indent=2, allow_nan=False)
        output.write("\n")
    print(f"{len(checks)} artificial book replay checks")


if __name__ == "__main__":
    main()
