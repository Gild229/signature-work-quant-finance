import argparse
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUTPUT = ROOT / 'polymarket_later_settlement_key_candidates_20261126'
CLOCK = ROOT / 'polymarket_later_binance_candle_clock_20261126'
ROSTER = ROOT / 'polymarket_post_fee_threshold_identity_20261126'
DATES = ('2026-11-21', '2026-11-22', '2026-11-23', '2026-11-24')
RULE = '377a7fcdbfbde7f03601631b19ae532d9bc8c438876202a478458dd944fc6db5'
NY = ZoneInfo('America/New_York')
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
CANDIDATES = {
    'A': 'minute_ending_at_noon_boundary',
    'B': 'minute_opening_at_noon',
}
RECEIPT_PINS = {
    str(CLOCK / 'completion.json'): 'f7be856e78265b7f70406a163daaf20ccd5995a906bbca8fcb33d8fd94419499',
    str(ROSTER / 'completion.json'): 'f3e3f69d3e6b3c175cfea86b5400cd60c97fb60018ff1eb8e20c796ec055b70f',
}


def digest(payload):
    return sha256(payload).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_time(value):
    require(type(value) is str, 'Timestamp must be an explicit timezone-aware string')
    parsed = datetime.fromisoformat(value)
    require(parsed.tzinfo is not None and parsed.utcoffset() is not None, 'Timestamp has no timezone')
    return parsed.astimezone(UTC)


def millis(value):
    delta = value.astimezone(UTC) - EPOCH
    require(delta.microseconds % 1000 == 0, 'Timestamp has sub-millisecond precision')
    return delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000


def iso(value):
    return value.astimezone(UTC).isoformat(timespec='milliseconds')


def positive_decimal(value):
    require(type(value) is str, 'Prices and strikes must be exact decimal strings')
    try:
        result = Decimal(value)
    except InvalidOperation as error:
        raise ValueError('Invalid decimal') from error
    require(result.is_finite() and result > 0, 'Prices and strikes must be finite and positive')
    return result


def strict_close_above_strike(close_text, strike_text):
    return 'Yes' if positive_decimal(close_text) > positive_decimal(strike_text) else 'No'


def candidate_coordinates(day_text, candidate):
    require(candidate in CANDIDATES, 'Unknown candidate identifier')
    day = date.fromisoformat(day_text)
    require(day.isoformat() == day_text, 'Date must use canonical ISO form')
    noon = datetime.combine(day, time(12), NY)
    opening = noon - timedelta(minutes=1) if candidate == 'A' else noon
    end = opening + timedelta(minutes=1)
    marker = end - timedelta(milliseconds=1)
    return {
        'candidate_id': day_text + ':' + candidate,
        'candidate': candidate,
        'interpretation': CANDIDATES[candidate],
        'event_date_et': day_text,
        'time_zone': 'America/New_York',
        'symbol': 'BTCUSDT',
        'interval': '1m',
        'nominal_rule_noon_et': noon.isoformat(timespec='milliseconds'),
        'nominal_rule_noon_utc': iso(noon),
        'kline_open_et': opening.isoformat(timespec='milliseconds'),
        'kline_open_utc': iso(opening),
        'kline_open_ms': millis(opening),
        'binance_inclusive_close_marker_et': marker.isoformat(timespec='milliseconds'),
        'binance_inclusive_close_marker_utc': iso(marker),
        'binance_inclusive_close_marker_ms': millis(marker),
        'nominal_interval_end_exclusive_utc': iso(end),
        'nominal_interval_end_exclusive_ms': millis(end),
        'binance_timestamp_coordinates_observed': False,
        'historical_final_closed_message_observed': None,
        'historical_final_update_event_time_utc': None,
        'historical_final_update_receipt_time_utc': None,
        'historical_candle_first_available_time_utc': None,
        'oracle_resolution_time_utc': None,
        'redeemability_time_utc': None,
        'venue_key_authentication_status': 'not_authenticated',
        'selected_for_research': False,
        'actual_close_price_read': False,
    }


def require_authenticated_venue_key(candidate):
    require(candidate.get('venue_key_authentication_status') == 'authenticated',
            'Venue settlement key has not been independently authenticated')
    raise ValueError('This candidate adapter has no registered venue-key authentication provider')


def artificial_candle(candidate, close='100', **changes):
    end = parse_time(candidate['nominal_interval_end_exclusive_utc'])
    candle = {
        'data_class': 'artificial_fixture',
        'candidate_id': candidate['candidate_id'],
        'symbol': 'BTCUSDT',
        'interval': '1m',
        'open_time_ms': candidate['kline_open_ms'],
        'close_time_ms': candidate['binance_inclusive_close_marker_ms'],
        'closed': True,
        'final_update_event_time_utc': iso(end + timedelta(milliseconds=100)),
        'final_update_receipt_time_utc': iso(end + timedelta(milliseconds=200)),
        'close': close,
    }
    candle.update(changes)
    return candle


def artificial_candidate_label(candidate, candle, strike):
    require(candle.get('data_class') == 'artificial_fixture', 'Only artificial candle fixtures are permitted')
    require(candle.get('candidate_id') == candidate['candidate_id'], 'Candle refers to a different candidate')
    require(candle.get('symbol') == 'BTCUSDT' and candle.get('interval') == '1m', 'Wrong instrument or interval')
    require(candle.get('closed') is True, 'Partial or unauthenticated-finality candle')
    for name, field in [('open_time_ms', 'kline_open_ms'), ('close_time_ms', 'binance_inclusive_close_marker_ms')]:
        require(type(candle.get(name)) is int and candle[name] == candidate[field], 'Candle clock does not match candidate')
    require(candle['close_time_ms'] - candle['open_time_ms'] == 59999, 'Inconsistent one-minute clock')
    event_time = parse_time(candle.get('final_update_event_time_utc'))
    receipt_time = parse_time(candle.get('final_update_receipt_time_utc'))
    end = parse_time(candidate['nominal_interval_end_exclusive_utc'])
    require(event_time >= end, 'Final update is before the nominal interval has ended')
    require(receipt_time >= event_time, 'Fixture receipt precedes its normalized event clock')
    return strict_close_above_strike(candle['close'], strike)


def fixture_checks():
    checks = []
    def equal(name, actual, expected):
        require(actual == expected, 'Fixture failed: ' + name)
        checks.append({'name': name, 'passed': True, 'observed': actual, 'expected': expected})
    def rejected(name, function):
        try:
            function()
        except ValueError as error:
            checks.append({'name': name, 'passed': True, 'rejection': str(error)})
        else:
            raise ValueError('Expected fixture rejection: ' + name)
    a = candidate_coordinates('2026-11-24', 'A')
    b = candidate_coordinates('2026-11-24', 'B')
    equal('equality_resolves_no_artificial', artificial_candidate_label(a, artificial_candle(a, '100.00'), '100'), 'No')
    equal('strictly_above_resolves_yes_artificial', artificial_candidate_label(a, artificial_candle(a, '100.01'), '100'), 'Yes')
    equal('strictly_below_resolves_no_artificial', artificial_candidate_label(a, artificial_candle(a, '99.99'), '100'), 'No')
    equal('decimal_difference_beyond_binary_float_precision', strict_close_above_strike('100.00000000000000000001', '100'), 'Yes')
    equal('candidate_a_artificial_close', artificial_candidate_label(a, artificial_candle(a, '99'), '100'), 'No')
    equal('candidate_b_different_artificial_close', artificial_candidate_label(b, artificial_candle(b, '101'), '100'), 'Yes')
    equal('alternate_candidate_keys_differ_by_one_minute', b['kline_open_ms'] - a['kline_open_ms'], 60000)
    equal('inclusive_marker_precedes_exclusive_boundary', a['nominal_interval_end_exclusive_ms'] - a['binance_inclusive_close_marker_ms'], 1)
    rejected('partial_candle_rejected', lambda: artificial_candidate_label(a, artificial_candle(a, closed=False), '100'))
    rejected('integer_finality_flag_rejected', lambda: artificial_candidate_label(a, artificial_candle(a, closed=1), '100'))
    rejected('inconsistent_close_marker_rejected', lambda: artificial_candidate_label(a, artificial_candle(a, close_time_ms=a['binance_inclusive_close_marker_ms'] + 1), '100'))
    rejected('wrong_candidate_candle_rejected', lambda: artificial_candidate_label(a, artificial_candle(b), '100'))
    rejected('early_final_update_rejected', lambda: artificial_candidate_label(a, artificial_candle(a, final_update_event_time_utc=a['binance_inclusive_close_marker_utc']), '100'))
    rejected('receipt_before_event_rejected', lambda: artificial_candidate_label(a, artificial_candle(a, final_update_receipt_time_utc=a['nominal_interval_end_exclusive_utc']), '100'))
    rejected('unknown_final_update_time_rejected', lambda: artificial_candidate_label(a, artificial_candle(a, final_update_event_time_utc=None), '100'))
    rejected('timezone_naive_update_rejected', lambda: artificial_candidate_label(a, artificial_candle(a, final_update_event_time_utc='2026-11-24T17:00:01'), '100'))
    rejected('real_data_not_accepted_by_artificial_label_helper', lambda: artificial_candidate_label(a, artificial_candle(a, data_class='real'), '100'))
    rejected('float_price_rejected', lambda: strict_close_above_strike(100.01, '100'))
    rejected('nan_price_rejected', lambda: strict_close_above_strike('NaN', '100'))
    rejected('infinite_price_rejected', lambda: strict_close_above_strike('Infinity', '100'))
    rejected('zero_strike_rejected', lambda: strict_close_above_strike('100', '0'))
    rejected('unauthenticated_venue_key_rejected', lambda: require_authenticated_venue_key(a))
    forged = deepcopy(a)
    forged['venue_key_authentication_status'] = 'authenticated'
    rejected('boolean_or_string_assertion_cannot_authenticate_key', lambda: require_authenticated_venue_key(forged))
    for day, expected in [('2026-03-07', '17:00:00'), ('2026-03-08', '16:00:00'), ('2026-10-31', '16:00:00'), ('2026-11-01', '17:00:00')]:
        got = parse_time(candidate_coordinates(day, 'B')['kline_open_utc']).strftime('%H:%M:%S')
        equal('new_york_dst_noon_' + day, got, expected)
    spring = candidate_coordinates('2026-03-08', 'B')['kline_open_ms'] - candidate_coordinates('2026-03-07', 'B')['kline_open_ms']
    autumn = candidate_coordinates('2026-11-01', 'B')['kline_open_ms'] - candidate_coordinates('2026-10-31', 'B')['kline_open_ms']
    equal('spring_noon_to_noon_is_23_hours', spring, 23 * 3600000)
    equal('autumn_noon_to_noon_is_25_hours', autumn, 25 * 3600000)
    return {'data_class': 'artificial_fixtures_only', 'passed': len(checks), 'failed': 0, 'checks': checks}


def read_pinned(path, expected, hashes):
    payload = path.read_bytes()
    require(digest(payload) == expected, 'Input evidence hash changed: ' + str(path))
    hashes[str(path)] = expected
    return json.loads(payload)


def inputs():
    hashes = {}
    clock_receipt = read_pinned(CLOCK / 'completion.json', RECEIPT_PINS[str(CLOCK / 'completion.json')], hashes)
    roster_receipt = read_pinned(ROSTER / 'completion.json', RECEIPT_PINS[str(ROSTER / 'completion.json')], hashes)
    require(clock_receipt['status'] == 'completed_timestamp_only', 'Clock audit was not complete')
    require(roster_receipt['operative_clause_sha256'] == RULE, 'Wrong settlement-rule family')
    clocks = read_pinned(CLOCK / 'candle_clock_rows.json', clock_receipt['artifacts']['candle_clock_rows.json']['sha256'], hashes)
    retrievals = read_pinned(CLOCK / 'request_receipts.json', clock_receipt['artifacts']['request_receipts.json']['sha256'], hashes)
    rosters = read_pinned(ROSTER / 'event_rosters.json', roster_receipt['files_sha256']['event_rosters.json'], hashes)
    selected = [row for row in rosters if row['event_date_et'] in DATES]
    require(sorted(row['event_date_et'] for row in selected) == list(DATES), 'Missing or repeated requested event')
    return clocks, retrievals, selected, hashes


def build_candidates(clocks, retrievals, rosters):
    coordinates, bindings = [], []
    identities = set()
    for event in sorted(rosters, key=lambda row: row['event_date_et']):
        day = event['event_date_et']
        require(event['rule_status'] == 'exact_later_rule' and event['operative_clause_sha256'] == RULE, 'Event rule mismatch')
        require(event['noon_binance_candle_key_verified'] is False, 'Source scope changed to a selected minute')
        require(len(event['contracts']) == 11, 'Expected exactly 11 original conditions per event')
        request_rows = [row for row in retrievals if row['date'] == day]
        require(len(request_rows) == 1, 'Missing or repeated original timestamp retrieval')
        request = request_rows[0]
        require(request['status'] == 'two_clock_rows_verified' and request['headers']['status'] == 200, 'Timestamp retrieval failed')
        require(request['only_response_columns_materialized'] == [0, 6] and request['raw_body_saved'] is False, 'Unexpected source materialization scope')
        require(request['query']['symbol'] == 'BTCUSDT' and request['query']['interval'] == '1m', 'Timestamp instrument mismatch')
        candidate_ids = []
        for code, name in CANDIDATES.items():
            row = candidate_coordinates(day, code)
            observations = [value for value in clocks if value['date'] == day and value['candidate'] == name]
            require(len(observations) == 1, 'Missing or repeated observed candidate clock')
            observation = observations[0]
            require(observation['polymarket_operational_selection_authenticated'] is False, 'Timestamp evidence selected an operational key')
            require(observation['historical_publication_or_receipt_time_authenticated'] is False, 'Unexpected historical availability authentication')
            require(observation['open_time_ms'] == row['kline_open_ms'] and observation['close_time_ms'] == row['binance_inclusive_close_marker_ms'], 'Observed Binance timestamps disagree with ZoneInfo coordinates')
            for source, target in [('open_time_utc', 'kline_open_utc'), ('close_time_utc_inclusive_ms', 'binance_inclusive_close_marker_utc'), ('interval_end_exclusive_utc', 'nominal_interval_end_exclusive_utc')]:
                require(parse_time(observation[source]) == parse_time(row[target]), 'Source timestamp strings disagree')
            require(parse_time(event['metadata_noon_reference_utc']) == parse_time(row['nominal_rule_noon_utc']), 'Event planned noon is inconsistent')
            row.update({
                'binance_timestamp_coordinates_observed': True,
                'source_clock_candidate': name,
                'retrospective_timestamp_lookup_finished_utc': request['request_finished_utc'],
                'retrospective_lookup_is_historical_availability': False,
                'original_timestamp_request_url': request['url'],
                'event_slug': event['event_slug'],
                'operative_clause_sha256': RULE,
            })
            coordinates.append(row)
            candidate_ids.append(row['candidate_id'])
        for contract in event['contracts']:
            identity = contract['condition_id']
            require(re.fullmatch(r'0x[0-9a-f]{64}', identity) is not None and identity not in identities, 'Invalid or repeated condition identity')
            identities.add(identity)
            require(contract['yes_asset_id'].isdigit() and contract['no_asset_id'].isdigit() and contract['yes_asset_id'] != contract['no_asset_id'], 'Invalid token identity')
            positive_decimal(contract['strike_usdt'])
            require(parse_time(contract['planned_end_metadata_utc']) == parse_time(event['metadata_noon_reference_utc']), 'Contract planned end does not match nominal noon')
            bindings.append({
                'event_date_et': day,
                'event_slug': event['event_slug'],
                'market_id': contract['market_id'],
                'market_slug': contract['market_slug'],
                'condition_id': identity,
                'yes_asset_id': contract['yes_asset_id'],
                'no_asset_id': contract['no_asset_id'],
                'strike_usdt': contract['strike_usdt'],
                'operative_clause_sha256': RULE,
                'candidate_ids': candidate_ids,
                'selected_candidate_id': None,
                'venue_key_authenticated': False,
                'actual_candle_close': None,
                'venue_settlement_outcome': None,
                'status': 'both_candidate_coordinates_only_real_labeling_blocked',
            })
    require(len(coordinates) == 8 and len(bindings) == 44, 'Unexpected candidate or contract count')
    return coordinates, bindings


def documentation():
    return {
        'evidence_kind': 'primary_documentation_review_without_market_results',
        'review_date_utc': '2026-11-26',
        'raw_document_bodies_saved': False,
        'sources': [
            {'url': 'https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market#klinecandlestick-data', 'supports': 'Kline open-time identity and separate open, close-price and inclusive close-time fields; request times use UTC.'},
            {'url': 'https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md#klinecandlestick-streams-for-utc', 'supports': 'Kline start t, close marker T, event time E and finality flag x are separate.'},
            {'url': 'https://www.binance.com/en-GB/support/faq/how-to-use-tradingview-on-binance-website-8419126024404348a1c6e4039fbed3fe', 'supports': 'Chart timezone is configurable; this does not authenticate the Polymarket reference key.'},
            {'url': 'https://docs.polymarket.com/concepts/resolution', 'supports': 'Per-market rules govern resolution; clarification, proposal, dispute, resolution and redemption are distinct.'},
            {'url': 'https://docs.polymarket.com/market-data/market-details#market-clarifications', 'supports': 'Clarifications carry text, contract scope and on-chain posting time.'},
        ],
        'interpretation_limit': 'Literal closing-at-noon supports candidate A as a reading, not an independently authenticated operational venue key. Candidate B represents the alternative chart-labelled-noon reading. Neither is selected.',
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--self-test-only', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    tests = fixture_checks()
    if args.self_test_only:
        print(json.dumps({'artificial_checks_passed': tests['passed'], 'failed': tests['failed']}))
        return
    clocks, retrievals, rosters, source_hashes = inputs()
    coordinates, bindings = build_candidates(clocks, retrievals, rosters)
    script = Path(__file__).resolve()
    if args.verify_existing:
        completion = json.loads((args.output / 'completion.json').read_bytes())
        require(completion['runner_sha256'] == digest(script.read_bytes()), 'Stored runner hash differs')
        require(completion['input_files_sha256'] == source_hashes, 'Stored input bindings differ')
        for name, expected in completion['files_sha256'].items():
            require(digest((args.output / name).read_bytes()) == expected, 'Stored artifact hash differs: ' + name)
        require(json.loads((args.output / 'candidate_coordinates.json').read_bytes()) == coordinates, 'Candidate replay differs')
        require(json.loads((args.output / 'contract_candidate_bindings.json').read_bytes()) == bindings, 'Roster replay differs')
        require(json.loads((args.output / 'artificial_checks.json').read_bytes()) == tests, 'Fixture replay differs')
        print(json.dumps({'verified': True, 'candidate_clocks': len(coordinates), 'conditions': len(bindings), 'artificial_checks_passed': tests['passed']}))
        return
    require(not args.output.exists(), 'Output already exists; use --verify-existing')
    args.output.mkdir(parents=True)
    artifacts = {'candidate_coordinates.json': coordinates, 'contract_candidate_bindings.json': bindings,
                 'artificial_checks.json': tests, 'primary_documentation.json': documentation()}
    artifact_hashes = {}
    for name, value in artifacts.items():
        payload = canonical(value) + b'\n'
        (args.output / name).write_bytes(payload)
        artifact_hashes[name] = digest(payload)
    completion = {
        'schema': 'polymarket_settlement_key_candidates_v1',
        'state': 'offline_candidates_and_artificial_boundaries_checked_no_operational_key_selected',
        'recorded_at_utc': datetime.now(UTC).isoformat(),
        'runner': str(script), 'runner_sha256': digest(script.read_bytes()),
        'input_files_sha256': source_hashes, 'files_sha256': artifact_hashes,
        'requested_event_dates_et': list(DATES), 'events': 4, 'conditions': 44,
        'candidate_clock_rows': 8, 'condition_candidate_pairs': 88,
        'timestamp_only_source_rows_reused': 8,
        'counts_by_date': {day: {'conditions': 11, 'candidate_clocks': 2, 'condition_candidate_pairs': 22} for day in DATES},
        'artificial_checks_passed': tests['passed'], 'artificial_checks_failed': tests['failed'],
        'selected_venue_settlement_key': None, 'authenticated_venue_settlement_keys': 0,
        'actual_candle_prices_read': False, 'actual_settlement_outcomes_read': False,
        'real_market_labels_generated': 0, 'network_calls': 0, 'model_calls': 0,
        'brokerage_orders': 0, 'strategy_returns_computed': False,
        'limitations': [
            'This is a candidate-coordinate adapter, not a verified venue settlement rule or a formal evaluation choice.',
            'The old timestamp-only retrieval is not a record of historical first publication or receipt.',
            'Final closed-message observation, update/receipt/availability, oracle resolution and redeemability remain unknown.',
            'Artificial outcome differences illustrate why the minute matters; they are not observed market outcomes.',
            'An authentication string cannot authorize real labels: this adapter has no registered venue-key authentication provider.',
            'Documentation URLs are primary references reviewed previously in this turn; no document bodies were captured by this offline runner.',
        ],
    }
    (args.output / 'completion.json').write_bytes(canonical(completion) + b'\n')
    print(json.dumps({'state': completion['state'], 'candidate_clocks': 8, 'conditions': 44,
                      'artificial_checks_passed': tests['passed'], 'completion_sha256': digest((args.output / 'completion.json').read_bytes())}))


if __name__ == '__main__':
    main()
