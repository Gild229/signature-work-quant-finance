import argparse
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import runpy


BRIDGE_PATH = Path(__file__).with_name('151_rehearse_polymarket_observer_commitment_bridge.py')
BRIDGE = runpy.run_path(str(BRIDGE_PATH))
OBSERVER = BRIDGE['OBSERVER']
CONDITIONS = BRIDGE['CONDITIONS']
ROSTER = BRIDGE['asset_roster'](CONDITIONS)
EVENT = 'artificial_dual_source_event'
SYMBOL = 'BTCUSDT'
INTERVAL = '1m'
INTERVAL_MS = 60_000
NS_PER_MS = 1_000_000
BASE_MS = 946_684_800_000
ANCHOR_MS = BASE_MS + INTERVAL_MS + 500
ARMS = ('agent', 'kalman')
VENUE_KLINE_DOC = 'https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams#klinecandlestick-streams-for-utc'


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return BRIDGE['canonical'](value)


@dataclass(frozen=True)
class Source:
    profile: str
    collector: str
    session: str


@dataclass(frozen=True)
class UtcBounds:
    earliest_ns: int
    latest_ns: int

    def __post_init__(self):
        require(type(self.earliest_ns) is int and type(self.latest_ns) is int and
                0 < self.earliest_ns <= self.latest_ns, 'invalid_utc_uncertainty_bounds')


@dataclass(frozen=True)
class Received:
    source: Source
    local_monotonic_ns: int
    receipt_utc: UtcBounds
    native_bytes: bytes
    native_sha256: str


SPOT = Source('binance_spot_raw_btcusdt_kline_1m_default_milliseconds', 'artificial_spot_receiver',
              'artificial_spot_session')
MARKET = Source('polymarket_market_native_book_default_milliseconds', 'artificial_market_receiver',
                'artificial_market_session')


def prefix(records, source, cutoff):
    admitted = sorted((row for row in records if row.receipt_utc.latest_ns < cutoff.earliest_ns),
                      key=lambda row: row.local_monotonic_ns)
    for row in admitted:
        require(row.source == source, 'admitted_receipt_source_or_session_mismatch')
        require(type(row.local_monotonic_ns) is int and row.local_monotonic_ns > 0 and
                digest(row.native_bytes) == row.native_sha256, 'admitted_receipt_or_payload_unbound')
    for earlier, later in zip(admitted, admitted[1:]):
        require(earlier.local_monotonic_ns < later.local_monotonic_ns and
                earlier.receipt_utc.earliest_ns <= later.receipt_utc.latest_ns, 'source_receipt_order_unverified')
    return admitted


def exact_body(row):
    return json.loads(row.native_bytes, object_pairs_hook=BRIDGE['ACTION']['unique_dict'])


def receipt_reference(row):
    return {'source': asdict(row.source), 'local_monotonic_ns_within_session': row.local_monotonic_ns,
            'receipt_utc_ns_bounds': asdict(row.receipt_utc), 'native_sha256': row.native_sha256}


def parse_kline(payload):
    kline = payload['k']
    require(payload['e'] == 'kline' and payload['s'] == kline['s'] == SYMBOL and kline['i'] == INTERVAL,
            'wrong_native_spot_event_symbol_or_interval')
    opened, closed, event_ms = kline['t'], kline['T'], payload['E']
    require(all(type(value) is int for value in (opened, closed, event_ms))
            and opened > 0 and opened % INTERVAL_MS == 0 and closed + 1 == opened + INTERVAL_MS
            and event_ms >= opened, 'invalid_explicit_millisecond_kline_clock')
    final = kline['x']
    require(type(final) is bool, 'non_boolean_native_final_flag')
    end = closed + 1
    require(not final or event_ms >= end, 'synthetic_venue_final_precedes_bar_end')
    names = {'open_usdt': 'o', 'high_usdt': 'h', 'low_usdt': 'l', 'close_usdt': 'c',
             'base_volume_btc': 'v', 'quote_volume_usdt': 'q'}
    values = {name: kline[field] for name, field in names.items()}
    require(all(isinstance(text, str) for text in values.values()), 'non_text_native_spot_amount')
    try:
        parsed = tuple(Decimal(text) for text in values.values())
    except InvalidOperation as error:
        raise ValueError('invalid_native_spot_amount') from error
    require(all(value.is_finite() for value in parsed), 'invalid_native_spot_amount')
    op, high, lo, end_price, volume, quote = parsed
    require(0 < lo <= min(op, end_price) <= max(op, end_price) <= high and volume >= 0 and quote >= 0,
            'invalid_native_spot_amount')
    return {'symbol': SYMBOL, 'interval': INTERVAL, 'venue_event_ms': event_ms, 'open_ms': opened,
            'native_close_ms': closed, 'nominal_end_exclusive_ms': end, 'native_final_flag': final, **values}


def finalized_spot(records, cutoff, expected_opens_ms):
    selected = {}
    for row in prefix(records, SPOT, cutoff):
        kline = parse_kline(exact_body(row))
        key = kline['open_ms']
        if (key not in expected_opens_ms or not kline['native_final_flag']
                or kline['nominal_end_exclusive_ms'] * NS_PER_MS >= cutoff.earliest_ns):
            continue
        require(key not in selected, 'duplicate_admitted_native_final')
        selected[key] = {**kline, 'receipt': receipt_reference(row)}
    return [selected[key] for key in expected_opens_ms if key in selected]


def market_observation(records, cutoff):
    observed = None
    for row in prefix(records, MARKET, cutoff):
        payload = exact_body(row)
        require(isinstance(payload, list) and len(payload) == len(ROSTER), 'incomplete_artificial_market_snapshot')
        require(all(event['event_type'] == 'book' for event in payload) and
                {event['asset_id'] for event in payload} == ROSTER.keys(), 'wrong_artificial_market_native_roster')
        for event in payload:
            OBSERVER['book_updates'](event, ROSTER)
        observed = {'receipt': receipt_reference(row), 'native_book_snapshots': sorted(payload, key=lambda event: event['asset_id'])}
    return observed


def common_context(cutoff, spot, market, expected_opens_ms):
    require(SPOT.collector != MARKET.collector and SPOT.session != MARKET.session, 'independent_clock_namespaces_required')
    require(isinstance(expected_opens_ms, tuple) and expected_opens_ms and
            all(type(value) is int and value > 0 and value % INTERVAL_MS == 0 for value in expected_opens_ms)
            and tuple(sorted(set(expected_opens_ms))) == expected_opens_ms, 'invalid_artificial_spot_bar_roster')
    spot_rows = finalized_spot(spot, cutoff, expected_opens_ms)
    book = market_observation(market, cutoff)
    payload = {'artifact_scope': 'artificial_dual_source_receipt_cutoff', 'event_group': EVENT,
               'exclusive_decision_cutoff_utc_ns_bounds': asdict(cutoff), 'spot_expected_open_ms': list(expected_opens_ms),
               'spot_profile': asdict(SPOT), 'market_profile': asdict(MARKET), 'spot_final_rows': spot_rows,
               'retained_market_observation': book, 'both_source_inputs_available': book is not None
               and len(spot_rows) == len(expected_opens_ms)}
    body = canonical(payload)
    return {'context': payload, 'context_sha256': digest(body), 'arms': {arm: digest(body) for arm in ARMS}}


def make_receipt(source, monotonic, earliest_ms, latest_ms, raw):
    body = raw if isinstance(raw, bytes) else canonical(raw)
    return Received(source, monotonic, UtcBounds(earliest_ms * NS_PER_MS, latest_ms * NS_PER_MS), body, digest(body))


def fixture_kline(final, **changes):
    native = {'e': 'kline', 'E': BASE_MS + (INTERVAL_MS + 7 if final else INTERVAL_MS - 7), 's': SYMBOL,
              'k': {'t': BASE_MS, 'T': BASE_MS + INTERVAL_MS - 1, 's': SYMBOL, 'i': INTERVAL, 'x': final,
                    'o': '4.00', 'h': '4.50', 'l': '3.90', 'c': '4.40', 'v': '10.00', 'q': '42.00', **changes}}
    return canonical(native)


def expect_error(reason, operation):
    try:
        operation()
    except ValueError as error:
        return str(error) == reason
    return False


def fixture():
    cutoff = UtcBounds(ANCHOR_MS * NS_PER_MS, (ANCHOR_MS + 10) * NS_PER_MS)
    expected = (BASE_MS,)
    draft = make_receipt(SPOT, 8, ANCHOR_MS - 505, ANCHOR_MS - 501, fixture_kline(False))
    close = make_receipt(SPOT, 10, ANCHOR_MS - 20, ANCHOR_MS - 10, fixture_kline(True))
    market = make_receipt(MARKET, 999_000_000, ANCHOR_MS - 18, ANCHOR_MS - 5,
                          BRIDGE['snapshot'](ANCHOR_MS - 21, '0.6').encode())

    def project(spot=(draft, close), books=(market,), target=cutoff):
        return common_context(target, spot, books, expected)

    def absent(spot):
        return project(spot)['context']['spot_final_rows'] == []

    late_mutation = make_receipt(SPOT, 12, ANCHOR_MS + 1, ANCHOR_MS + 4, b'intentionally unread spot suffix')
    late_market = make_receipt(MARKET, 999_000_020, ANCHOR_MS + 5, ANCHOR_MS + 6, b'intentionally unread market suffix')
    at_cutoff = make_receipt(SPOT, 10, ANCHOR_MS, ANCHOR_MS, fixture_kline(True))
    late_final = make_receipt(SPOT, 10, ANCHOR_MS + 1, ANCHOR_MS + 2, fixture_kline(True))
    uncertain = make_receipt(SPOT, 10, ANCHOR_MS - 3, ANCHOR_MS, fixture_kline(True))
    positive = project()
    late = project(spot=(draft, late_final))
    target_moved = UtcBounds((ANCHOR_MS - 12) * NS_PER_MS, (ANCHOR_MS + 10) * NS_PER_MS)
    tests = {
        'valid_final_and_two_native_market_tokens_in_both_arms': positive['context']['both_source_inputs_available']
        and len(positive['context']['retained_market_observation']['native_book_snapshots']) == 2,
        'genuine_boolean_false_never_finalizes': absent((draft,)),
        'native_final_exactly_at_receipt_cutoff_not_admitted': absent((draft, at_cutoff)),
        'native_final_received_after_cutoff_not_admitted': not late['context']['spot_final_rows'],
        'receipt_uncertainty_touching_earliest_cutoff_not_admitted': absent((draft, uncertain)),
        'uncertain_decision_cutoff_uses_earliest_bound': not project(target=target_moved)['context']['spot_final_rows'],
        'late_change_in_neither_stream_changes_paired_input': project((draft, close, late_mutation), (market, late_market)) == positive,
        'all_arm_hashes_bind_one_shared_context': all(value == positive['context_sha256'] for value in positive['arms'].values()),
        'same_earlier_venue_event_is_not_receipt_proof': parse_kline(exact_body(late_final))['venue_event_ms'] < ANCHOR_MS
        and not late['context']['both_source_inputs_available'],
        'spot_keeps_distinct_native_base_and_quote_volume': positive['context']['spot_final_rows'][0]['base_volume_btc'] == '10.00'
        and positive['context']['spot_final_rows'][0]['quote_volume_usdt'] == '42.00',
        'independent_monotonic_values_have_distinct_origins': positive['context']['spot_final_rows'][0]['receipt'][
            'local_monotonic_ns_within_session'] < positive['context']['retained_market_observation']['receipt'][
            'local_monotonic_ns_within_session'] and positive['context']['both_source_inputs_available'],
        'market_point_at_earliest_cutoff_is_unavailable': not project(books=(replace(market, receipt_utc=cutoff),))[
            'context']['both_source_inputs_available'],
        'wrong_collector_session_refused': expect_error('admitted_receipt_source_or_session_mismatch', lambda: project(
            spot=(replace(close, source=replace(SPOT, session=MARKET.session)),))),
        'admitted_payload_hash_mismatch_refused': expect_error('admitted_receipt_or_payload_unbound', lambda: project(
            spot=(replace(close, native_sha256='0' * 64),))),
        'string_true_refused': expect_error('non_boolean_native_final_flag', lambda: project(
            spot=(make_receipt(SPOT, 10, ANCHOR_MS - 20, ANCHOR_MS - 10, fixture_kline('true')),))),
        'wrong_spot_symbol_refused': expect_error('wrong_native_spot_event_symbol_or_interval', lambda: project(
            spot=(make_receipt(SPOT, 10, ANCHOR_MS - 20, ANCHOR_MS - 10, fixture_kline(True, s='ETHUSDT')),))),
        'wrong_wire_units_refused': expect_error('invalid_explicit_millisecond_kline_clock', lambda: project(
            spot=(make_receipt(SPOT, 10, ANCHOR_MS - 20, ANCHOR_MS - 10, fixture_kline(True, T=(BASE_MS + 59_999) * 1000)),))),
        'duplicate_before_cutoff_final_is_ambiguous': expect_error('duplicate_admitted_native_final', lambda: project(
            spot=(close, replace(close, local_monotonic_ns=11)))),
        'invalid_utc_uncertainty_bounds_refused': expect_error('invalid_utc_uncertainty_bounds', lambda: UtcBounds(2, 1)),
        'nominal_end_equal_to_cutoff_excludes_this_bar': not project(spot=(replace(close, receipt_utc=UtcBounds(
            (BASE_MS + 59_900) * NS_PER_MS, (BASE_MS + 59_990) * NS_PER_MS)),),
            target=UtcBounds((BASE_MS + INTERVAL_MS) * NS_PER_MS, (BASE_MS + INTERVAL_MS) * NS_PER_MS))['context']['spot_final_rows'],
    }
    require(all(tests.values()), f'failed_artificial_availability_controls: {tests}')
    return {'checks': tests, 'shared_positive': positive, 'shared_late_final': late}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    result = fixture()
    args.output.mkdir(exist_ok=False)
    detail = args.output / 'artificial_common_spot_availability.json'
    detail.write_bytes(canonical(result) + b'\n')
    paths = (Path(__file__).resolve(), BRIDGE_PATH, BRIDGE['BOOK_PATH'], BRIDGE['BOOK']['OBSERVER_SOURCE'])
    receipt = {'state': 'dual_source_artificial_common_spot_cutoff_verified',
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'artificial_checks_passed': len(result['checks']),
               'venue_kline_authority': VENUE_KLINE_DOC, 'spot_native_profile': asdict(SPOT),
               'venue_time_units': 'explicit default milliseconds only', 'collector_time_units': 'clock-specific monotonic ns plus supplied UTC interval ns',
               'source_files_sha256': {str(path): digest(path.read_bytes()) for path in paths},
               'files_sha256': {detail.name: digest(detail.read_bytes())},
               'public_connections_opened': 0, 'network_requests': 0, 'market_inputs_read': 0,
               'model_calls': 0, 'orders_sent': 0, 'outcomes_read': 0, 'formal_protocol_frozen': False,
               'limits': ['Only artificial native messages, source identities, and UTC uncertainty witnesses were used.',
                          'The supplied receipt intervals and source namespaces are assumptions of the fixture. This does not authenticate UTC synchronization, TLS, market continuity, or first historical availability.',
                          'This uses direct synthetic market snapshots only. It does not resolve a contract, interpret receipt age, select factors, or establish executable prices.',
                          'The two arm hashes pin one shared observation packet. Late and ambiguous receipt suffixes do not change that packet.']}
    (args.output / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(f'{len(result["checks"])} artificial dual-source availability checks passed')


if __name__ == '__main__':
    main()
