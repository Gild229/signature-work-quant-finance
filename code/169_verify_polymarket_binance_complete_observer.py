import argparse
from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
DEFAULT_INPUT = ROOT / 'polymarket_binance_complete_observer_20261126'
OBSERVER = HERE / '121_record_polymarket_public_book_observations.py'
PRODUCER = HERE / '168_record_polymarket_binance_complete_observer.py'
REPLAY = HERE / '50_rehearse_polymarket_book_replay.py'
SCHEMA = 'polymarket_binance_complete_observer_v1'
MARKET_ENDPOINT = 'wss://ws-subscriptions-clob.polymarket.com/ws/market'
SPOT_ENDPOINT = 'wss://data-stream.binance.vision:443/ws/btcusdt@kline_1m'
ZERO = '0' * 64
TYPES = {'book', 'price_change', 'last_trade_price', 'tick_size_change', 'best_bid_ask'}
OUTCOMES = {'outcome_prices', 'outcomePrices', 'winning_asset_id', 'winning_outcome', 'resolution', 'payouts'}


def require(value, message):
    if not value:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'Duplicate JSON object key')
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError('Nonfinite JSON constant: ' + value)


def decode(value):
    return json.loads(value, object_pairs_hook=unique, parse_constant=reject_constant)


def integer(value, message, minimum=0):
    require(type(value) is int and value >= minimum, message)
    return value


def hex_digest(value):
    return isinstance(value, str) and len(value) == 64 and all(x in '0123456789abcdef' for x in value)


def signed(row):
    return row | {'sha256': digest(canonical(row).encode('utf-8'))}


def load_lines(path):
    raw = path.read_bytes()
    require(raw and raw.endswith(b'\n'), 'Journal is empty or has an incomplete final line')
    return [decode(line) for line in raw.splitlines()]


def projection(frames):
    result = []
    previous = ZERO
    for frame in frames:
        source, kind, payload = (frame[key] for key in ('source', 'kind', 'payload'))
        if source == 'host' and kind == 'started':
            payload = {'schema': 'polymarket_public_book_observer_v1', 'session_id': payload['session_id'],
                       'roster': payload['roster'], 'heartbeat_seconds': payload['heartbeat_seconds'],
                       'endpoint': payload['polymarket_endpoint']}
        elif source == 'host' and kind == 'terminated':
            pass
        elif source != 'polymarket':
            continue
        elif kind == 'received_text':
            payload = payload['raw_text']
        elif kind == 'excluded_received':
            kind = 'transport_error'
        row = signed({'local_sequence': len(result), 'kind': kind, 'payload': payload,
                      'previous_sha256': previous, 'utc_epoch_ns': frame['clock']['host_wall_unix_ns'],
                      'monotonic_ns': frame['clock']['monotonic_after_wall_read_ns']})
        result.append(row)
        previous = row['sha256']
    return result


def validate_envelope(frames, session, projected, completion):
    require(len(frames) >= 2, 'Incomplete session envelope')
    allowed = {'host': {'started', 'planned_minute', 'common_marker', 'terminated'},
               'polymarket': {'connected', 'subscribed', 'ping_sent', 'received_text', 'excluded_received'},
               'binance': {'connected', 'received_text', 'excluded_received'}}
    counts = Counter()
    previous, previous_after = ZERO, -1
    connections = set()
    subscribed = False
    for index, row in enumerate(frames):
        require(set(row) == {'sequence', 'source', 'kind', 'clock', 'payload', 'previous_sha256', 'sha256'},
                'Unexpected combined record fields')
        require(type(row['sequence']) is int and row['sequence'] == index, 'Noncontiguous combined sequence')
        require(row['previous_sha256'] == previous, 'Combined parent hash mismatch')
        unsigned = {key: value for key, value in row.items() if key != 'sha256'}
        require(row['sha256'] == signed(unsigned)['sha256'], 'Combined record hash mismatch')
        previous = row['sha256']
        clock = row['clock']
        require(set(clock) == {'host_wall_unix_ns', 'monotonic_before_wall_read_ns', 'monotonic_after_wall_read_ns'},
                'Unexpected clock sample fields')
        before = integer(clock['monotonic_before_wall_read_ns'], 'Invalid monotonic lower bound')
        after = integer(clock['monotonic_after_wall_read_ns'], 'Invalid monotonic upper bound')
        integer(clock['host_wall_unix_ns'], 'Invalid host wall clock', 1)
        require(previous_after <= before <= after, 'Clock samples overlap or regress')
        previous_after = after
        source, kind, payload = (row[key] for key in ('source', 'kind', 'payload'))
        require(source in allowed and kind in allowed[source], 'Unknown source or record kind')
        counts[(source, kind)] += 1
        require(kind != 'started' or index == 0, 'Duplicated session start')
        require(kind != 'terminated' or index == len(frames) - 1, 'Records occur after termination')
        if kind == 'connected':
            require(source not in connections, 'Reconnect outside single-session contract')
            require(payload.get('tls_version') in {'TLSv1.2', 'TLSv1.3'}
                    and hex_digest(payload.get('peer_certificate_sha256')), 'Invalid retained TLS metadata')
            connections.add(source)
        if kind == 'subscribed':
            require(not subscribed and 'polymarket' in connections, 'Invalid subscription order')
            require(payload == canonical({'assets_ids': sorted(session['roster']), 'type': 'market'}),
                    'Subscription differs from exact roster')
            subscribed = True
        if kind in {'received_text', 'excluded_received', 'ping_sent'}:
            require(source in connections, 'Application event precedes connection')
            if source == 'polymarket':
                require(subscribed, 'Polymarket application event precedes subscription')
        if kind == 'ping_sent':
            require(payload is None, 'Unexpected ping payload')
        if kind == 'received_text':
            require(set(payload) == {'raw_text', 'raw_sha256', 'raw_bytes'}
                    and isinstance(payload['raw_text'], str), 'Invalid raw text envelope')
            raw = payload['raw_text'].encode('utf-8')
            require(type(payload['raw_bytes']) is int and payload['raw_bytes'] == len(raw)
                    and payload['raw_sha256'] == digest(raw), 'Raw application byte digest or length mismatch')
        if kind == 'excluded_received':
            require(hex_digest(payload.get('raw_sha256')) and isinstance(payload.get('error_class'), str),
                    'Invalid excluded-message diagnosis')
            integer(payload.get('raw_bytes'), 'Invalid excluded-message byte count')
    start, finish = frames[0], frames[-1]
    require(start['source'] == finish['source'] == 'host' and start['kind'] == 'started'
            and finish['kind'] == 'terminated', 'Missing start-to-termination envelope')
    metadata = start['payload']
    require(metadata['schema'] == SCHEMA and metadata['polymarket_endpoint'] == MARKET_ENDPOINT
            and metadata['binance_endpoint'] == SPOT_ENDPOINT, 'Unrecognized endpoint or schema')
    require(isinstance(metadata['session_id'], str) and metadata['session_id'], 'Missing session identity')
    require(isinstance(metadata['roster'], dict) and len(metadata['roster']) == 2
            and len(set(metadata['roster'].values())) == 1, 'Expected exact two-token example roster')
    for asset, condition in metadata['roster'].items():
        require(isinstance(asset, str) and asset.isdecimal() and isinstance(condition, str)
                and condition.startswith('0x') and hex_digest(condition[2:]), 'Invalid roster identifiers')
    integer(metadata['heartbeat_seconds'], 'Invalid heartbeat', 1)
    require(session == metadata | {'planned_minute_end_ms': session['planned_minute_end_ms'],
                                  'common_marker_sequence': session['common_marker_sequence']},
            'Session and started metadata differ')
    require(projected == projection(frames), '121 journal is not the exact complete source projection')
    require(completion['state'] == finish['payload']['reason'], 'Completion and termination disagree')
    received = {source: counts[(source, 'received_text')] for source in ('polymarket', 'binance')}
    require(completion['received_messages_by_source'] == received, 'Producer message counts disagree')
    excluded = sum(counts[(source, 'excluded_received')] for source in ('polymarket', 'binance'))
    require(completion['excluded_application_payloads'] == excluded, 'Excluded-message counts disagree')
    require(completion['connection_attempts_by_source'] == {'polymarket': 1, 'binance': 1}
            or completion['state'] != 'common_marker_recorded', 'Unexpected successful connection attempts')
    return counts


def native_spot(raw):
    payload = decode(raw)
    require(isinstance(payload, dict) and payload.get('e') == 'kline' and payload.get('s') == 'BTCUSDT',
            'Unexpected spot application event')
    point = payload['k']
    require(point['s'] == 'BTCUSDT' and point['i'] == '1m', 'Unexpected spot symbol or interval')
    opened = integer(point['t'], 'Invalid candle open timestamp', 1)
    closed = integer(point['T'], 'Invalid candle close marker', 1)
    event = integer(payload['E'], 'Invalid spot event timestamp', 1)
    require(opened % 60_000 == 0 and closed + 1 == opened + 60_000 and event >= opened,
            'Inconsistent native minute interval')
    require(type(point['x']) is bool, 'Native final flag is not a boolean')
    require(not point['x'] or event >= closed + 1, 'Final message precedes nominal candle boundary')
    values = {}
    for key in ('o', 'h', 'l', 'c', 'v', 'q'):
        require(isinstance(point[key], str), 'Native spot decimal is not a string')
        values[key] = Decimal(point[key])
        require(values[key].is_finite(), 'Nonfinite native spot decimal')
    require(Decimal(0) < values['l'] <= min(values['o'], values['c'])
            <= max(values['o'], values['c']) <= values['h'] and values['v'] >= 0 and values['q'] >= 0,
            'Invalid native spot OHLC or volume relationship')
    return {'open_ms': opened, 'close_marker_ms': closed, 'nominal_end_exclusive_ms': closed + 1,
            'native_event_ms': event, 'native_final_flag': point['x']}


def level(price, size, snapshot):
    require(isinstance(price, str) and isinstance(size, str), 'Book level is not native decimal text')
    price, size = Decimal(price), Decimal(size)
    require(price.is_finite() and size.is_finite() and Decimal(0) < price < Decimal(1)
            and (size > 0 if snapshot else size >= 0), 'Invalid native book level')
    return price, size


def independent_books(frames, projected, roster, cutoff):
    projected_by_clock = {row['monotonic_ns']: row for row in projected}
    require(len(projected_by_clock) == len(projected), 'Projection clocks are not uniquely locatable')
    state, sources, side_sources, watermarks = {}, {}, {}, {}
    counts = Counter()
    seeded = set()
    update_after_seeds = False
    application_sequences = []
    for frame in frames:
        if frame['clock']['monotonic_after_wall_read_ns'] >= cutoff:
            continue
        if frame['source'] != 'polymarket' or frame['kind'] != 'received_text':
            continue
        application_sequences.append(frame['sequence'])
        raw = frame['payload']['raw_text']
        if raw == 'PONG':
            counts['pong'] += 1
            continue
        body = decode(raw)
        events = body if isinstance(body, list) else [body]
        require(events and all(isinstance(event, dict) for event in events), 'Invalid market event batch')
        seeded_before_frame = set(roster) == seeded
        record = projected_by_clock[frame['clock']['monotonic_after_wall_read_ns']]
        for event in events:
            kind = event.get('event_type')
            require(kind in TYPES and not (event.keys() & OUTCOMES), 'Unexpected or outcome-bearing market event')
            require(event.get('market') in roster.values(), 'Market condition is outside roster')
            counts['native_' + kind] += 1
            if kind not in {'book', 'price_change'}:
                require(event.get('asset_id') in roster and roster[event['asset_id']] == event['market'],
                        'Ancillary market event token mismatch')
                continue
            raw_time = event['timestamp']
            require((type(raw_time) is int or isinstance(raw_time, str) and raw_time.isdecimal())
                    and int(raw_time) > 0, 'Invalid native market timestamp')
            venue_ms = int(raw_time)
            updates = {}
            if kind == 'book':
                asset = event['asset_id']
                require(roster.get(asset) == event['market'], 'Book token differs from condition binding')
                updates[asset] = []
                for side in ('bids', 'asks'):
                    require(isinstance(event[side], list), 'Book side is not a list')
                    updates[asset].extend((side, *level(row['price'], row['size'], True)) for row in event[side])
                seeded.add(asset)
            else:
                require(isinstance(event['price_changes'], list) and event['price_changes'], 'Empty native changes')
                for row in event['price_changes']:
                    asset = row['asset_id']
                    if asset not in roster:
                        counts['unsubscribed_same_condition_changes_ignored'] += 1
                        continue
                    require(roster[asset] == event['market'], 'Changed token differs from condition binding')
                    require(row['side'] in {'BUY', 'SELL'}, 'Invalid native change side')
                    side = 'bids' if row['side'] == 'BUY' else 'asks'
                    updates.setdefault(asset, []).append((side, *level(row['price'], row['size'], False)))
                if seeded_before_frame and updates:
                    update_after_seeds = True
            for asset, rows in updates.items():
                require(venue_ms >= watermarks.get(asset, 0), 'Native market timestamp regression')
                require(rows and len({(side, price) for side, price, _ in rows}) == len(rows),
                        'Empty or duplicate native level operation')
                if kind == 'book':
                    book = {'bids': {}, 'asks': {}}
                else:
                    require(asset in state, 'Delta has no retained initial seed')
                    book = {side: dict(levels) for side, levels in state[asset].items()}
                for side, price, size in rows:
                    if size == 0:
                        book[side].pop(price, None)
                    else:
                        book[side][price] = size
                state[asset] = book
                watermarks[asset] = venue_ms
                source = {'market_timestamp_ms': venue_ms, 'local_sequence': record['local_sequence'],
                          'record_sha256': record['sha256'], 'received_utc_epoch_ns': record['utc_epoch_ns'],
                          'received_monotonic_ns': record['monotonic_ns']}
                sources[asset] = source
                touched = {'bids', 'asks'} if kind == 'book' else {side for side, _, _ in rows}
                side_sources.setdefault(asset, {}).update({side: source for side in touched})
                counts['token_snapshots' if kind == 'book' else 'token_update_batches'] += 1
    require(seeded == set(roster) and update_after_seeds, 'Missing both seeds followed by a target update')
    views = {}
    for asset, condition in roster.items():
        book = state.get(asset)
        require(book is not None, 'Missing current token state')
        bid, ask = max(book['bids'], default=None), min(book['asks'], default=None)
        status = 'missing_side' if bid is None or ask is None else 'locked_or_crossed' if bid >= ask else 'two_sided_local_view'
        views[asset] = {'condition_id': condition, 'status': status, 'source': sources[asset],
                        'side_sources': side_sources[asset],
                        'bids': [[str(p), str(book['bids'][p])] for p in sorted(book['bids'], reverse=True)],
                        'asks': [[str(p), str(book['asks'][p])] for p in sorted(book['asks'])]}
    return views, dict(counts), application_sequences


def verify_objects(frames, session, projected, completion, observer=None):
    counts = validate_envelope(frames, session, projected, completion)
    result = {'state': 'capture_incomplete', 'reconstruction_claimed': False,
              'capture_state': completion['state'], 'combined_records_verified': len(frames),
              'projected_records_verified': len(projected), 'all_retained_raw_text_digests_verified': True,
              'exact_complete_polymarket_projection_verified': True,
              'received_messages_by_source': completion['received_messages_by_source'],
              'excluded_application_payloads': completion['excluded_application_payloads']}
    if completion['state'] != 'common_marker_recorded':
        result['diagnosis'] = {'termination': frames[-1]['payload'], 'failure_detail': completion.get('failure_detail'),
                               'common_marker_sequence': session.get('common_marker_sequence')}
        return result
    require(completion['excluded_application_payloads'] == 0, 'Success contains excluded raw application messages')
    require(counts[('host', 'common_marker')] == counts[('host', 'planned_minute')] == 1,
            'Success lacks one unambiguous plan and common marker')
    marker = next(row for row in frames if row['kind'] == 'common_marker')
    plan = next(row for row in frames if row['kind'] == 'planned_minute')
    require(marker['sequence'] == session['common_marker_sequence'], 'Session marker reference mismatch')
    planned = integer(session['planned_minute_end_ms'], 'Invalid planned minute boundary', 1)
    require(planned % 60_000 == 0 and marker['payload']['planned_minute_end_ms'] == planned
            and plan['payload'] == {'planned_minute_end_ms': planned}, 'Plan and marker interval differ')
    cutoff = marker['clock']['monotonic_before_wall_read_ns']
    prefix = [row for row in frames if row['clock']['monotonic_after_wall_read_ns'] < cutoff]
    require([row['sequence'] for row in prefix] == list(range(marker['sequence'])), 'Marker does not select a strict complete prefix')
    require(not any(row['kind'] in {'received_text', 'excluded_received'} for row in frames[marker['sequence'] + 1:]),
            'Successful capture has application messages beyond its readiness marker')
    final_reference = integer(marker['payload']['binance_final_sequence'], 'Invalid final-frame reference')
    require(final_reference < marker['sequence'], 'Final frame is not strictly earlier than marker')
    spot_rows = []
    for row in prefix:
        if row['source'] == 'binance' and row['kind'] == 'received_text':
            require(row['sequence'] > plan['sequence'], 'Spot application message precedes planned minute')
            spot_rows.append((row, native_spot(row['payload']['raw_text'])))
    finals = [(row, point) for row, point in spot_rows if point['native_final_flag']
              and point['nominal_end_exclusive_ms'] == planned]
    require(len(finals) == 1 and finals[0][0]['sequence'] == final_reference,
            'Referenced frame is not the unique planned native final')
    require(sorted({point['open_ms'] for _, point in spot_rows}) == completion['all_spot_application_bar_open_ms_seen'],
            'Producer spot-minute exposure list differs from raw frames')
    final_row, final_point = finals[0]
    views, book_counts, market_sequences = independent_books(prefix, projected, session['roster'], cutoff)
    through = max(row['local_sequence'] for row in projected if row['monotonic_ns'] < cutoff)
    observer_verified = None
    observer_counts = None
    if observer is not None:
        existing, observer_counts, _ = observer['observe'](projected, session['roster'], through)
        require(existing == views, 'Independent Decimal replay differs from 121 current state or lineage')
        observer_verified = True
    summarized = {}
    for asset, view in views.items():
        summarized[asset] = {'condition_id': view['condition_id'], 'status': view['status'],
                             'normalized_view_sha256': digest(canonical(view).encode()),
                             'bid_level_count': len(view['bids']), 'ask_level_count': len(view['asks']),
                             'source': view['source'], 'side_sources': view['side_sources'],
                             'last_observed_side_age_ns_at_local_marker': {
                                 side: cutoff - source['received_monotonic_ns'] for side, source in view['side_sources'].items()}}
    result.update(state='verified_local_application_prefix_and_native_views', reconstruction_claimed=True,
                  marker_combined_sequence=marker['sequence'], marker_sha256=marker['sha256'],
                  common_marker_clock=marker['clock'], strict_prefix_record_count=len(prefix),
                  strict_prefix_raw_text_count=sum(row['kind'] == 'received_text' for row in prefix),
                  market_application_combined_sequences=market_sequences, projected_through_sequence=through,
                  independent_replay_counts=book_counts, independent_native_book_views=summarized,
                  independent_replay_matches_121=observer_verified, observer_121_counts=observer_counts,
                  native_finalized_spot={**final_point, 'combined_sequence': final_reference,
                                         'record_sha256': final_row['sha256'], 'raw_sha256': final_row['payload']['raw_sha256'],
                                         'local_receipt_clock': final_row['clock'],
                                         'receipt_to_common_marker_ns': cutoff - final_row['clock']['monotonic_after_wall_read_ns']},
                  all_raw_frames_in_this_retained_prefix_available=True,
                  claim_boundary='Retained locally delivered application prefix only; no exchange-wide completeness proof.',
                  freshness_policy_selected=False, execution_eligibility_established=False,
                  exchange_feed_completeness_verified=False, independent_utc_alignment_verified=False,
                  venue_order_arrival_authenticated=False, fee_and_minimum_terms_verified=False,
                  formal_prospective_trials_started=0, model_calls=0, orders_sent=0, returns_calculated=0)
    return result


def artificial_fixture():
    roster = {'101': '0x' + 'a' * 64, '102': '0x' + 'a' * 64}
    metadata = {'schema': SCHEMA, 'session_id': 'artificial-fixture-only', 'roster': roster,
                'polymarket_endpoint': MARKET_ENDPOINT, 'binance_endpoint': SPOT_ENDPOINT, 'heartbeat_seconds': 10}
    frames = []
    def append(source, kind, payload):
        sequence = len(frames)
        frames.append(signed({'sequence': sequence, 'source': source, 'kind': kind, 'payload': payload,
                             'clock': {'host_wall_unix_ns': 1_800_000_000_000_000_000 + sequence * 10,
                                       'monotonic_before_wall_read_ns': 1000 + sequence * 10,
                                       'monotonic_after_wall_read_ns': 1001 + sequence * 10},
                             'previous_sha256': frames[-1]['sha256'] if frames else ZERO}))
    def text_frame(source, body):
        raw = canonical(body)
        append(source, 'received_text', {'raw_text': raw, 'raw_bytes': len(raw.encode()), 'raw_sha256': digest(raw.encode())})
    append('host', 'started', metadata)
    for source in ('polymarket', 'binance'):
        append(source, 'connected', {'tls_version': 'TLSv1.3', 'peer_certificate_sha256': 'b' * 64})
    append('host', 'planned_minute', {'planned_minute_end_ms': 120_000})
    append('polymarket', 'subscribed', canonical({'assets_ids': sorted(roster), 'type': 'market'}))
    text_frame('polymarket', [{'event_type': 'book', 'market': roster[asset], 'asset_id': asset,
                              'timestamp': '100000', 'bids': [{'price': '0.4', 'size': '2'}],
                              'asks': [{'price': '0.6', 'size': '3'}]} for asset in roster])
    text_frame('polymarket', {'event_type': 'price_change', 'market': roster['101'], 'timestamp': '110000',
                              'price_changes': [{'asset_id': '101', 'side': 'BUY', 'price': '0.4', 'size': '0'},
                                                {'asset_id': '101', 'side': 'BUY', 'price': '0.45', 'size': '4'},
                                                {'asset_id': '102', 'side': 'SELL', 'price': '0.6', 'size': '5'}]})
    text_frame('binance', {'e': 'kline', 'E': 120_001, 's': 'BTCUSDT',
                           'k': {'s': 'BTCUSDT', 'i': '1m', 't': 60_000, 'T': 119_999, 'x': True,
                                 'o': '100', 'h': '102', 'l': '99', 'c': '101', 'v': '2', 'q': '201'}})
    append('host', 'common_marker', {'binance_final_sequence': 7, 'planned_minute_end_ms': 120_000})
    append('host', 'terminated', {'reason': 'common_marker_recorded'})
    session = metadata | {'planned_minute_end_ms': 120_000, 'common_marker_sequence': 8}
    completion = {'state': 'common_marker_recorded', 'failure_detail': None, 'excluded_application_payloads': 0,
                  'received_messages_by_source': {'polymarket': 2, 'binance': 1},
                  'connection_attempts_by_source': {'polymarket': 1, 'binance': 1},
                  'all_spot_application_bar_open_ms_seen': [60_000]}
    return frames, session, projection(frames), completion


def resign(frames):
    for index, row in enumerate(frames):
        row['sequence'] = index
        row['previous_sha256'] = ZERO if index == 0 else frames[index - 1]['sha256']
        row.pop('sha256', None)
        row['sha256'] = digest(canonical(row).encode())


def replace_raw(frame, value):
    raw = value if isinstance(value, str) else canonical(value)
    frame['payload'] = {'raw_text': raw, 'raw_bytes': len(raw.encode()), 'raw_sha256': digest(raw.encode())}


def fixture_checks(observer):
    passed = []
    fixture = artificial_fixture()
    result = verify_objects(*fixture, observer=observer)
    require(result['independent_replay_matches_121'] is True and result['native_finalized_spot']['native_final_flag'] is True,
            'Valid fixture did not reconstruct')
    views, _, _ = independent_books(fixture[0][:8], fixture[2], fixture[1]['roster'], 1080)
    require(views['101']['bids'] == [['0.45', '4']] and views['102']['asks'] == [['0.6', '5']],
            'Absolute level update or zero removal is incorrect')
    passed.append('valid_native_seed_absolute_update_zero_removal_and_121_agreement')
    def rejected(name, change, rehash=True, reproject=True):
        frames, session, projected, completion = deepcopy(artificial_fixture())
        change(frames, session, projected, completion)
        if rehash:
            resign(frames)
        if reproject:
            projected = projection(frames)
        try:
            verify_objects(frames, session, projected, completion, observer=observer)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            passed.append(name)
            return
        raise AssertionError('Invalid fixture accepted: ' + name)
    rejected('tampered_record_hash', lambda f, s, p, c: f[5]['clock'].update(host_wall_unix_ns=99), rehash=False)
    rejected('tampered_raw_payload', lambda f, s, p, c: f[5]['payload'].update(raw_text='{}'))
    rejected('wrong_raw_byte_count', lambda f, s, p, c: f[5]['payload'].update(raw_bytes=1))
    rejected('omitted_projected_update', lambda f, s, p, c: p.pop(5), reproject=False)
    rejected('mismatched_session', lambda f, s, p, c: s.update(session_id='other'))
    rejected('overlapping_clock_sample', lambda f, s, p, c: f[7]['clock'].update(monotonic_before_wall_read_ns=1060))
    rejected('final_reference_is_marker', lambda f, s, p, c: f[8]['payload'].update(binance_final_sequence=8))
    rejected('mismatched_minute_plan', lambda f, s, p, c: f[8]['payload'].update(planned_minute_end_ms=180_000))
    def mutate_spot(frames, field, value):
        body = decode(frames[7]['payload']['raw_text'])
        body['k'][field] = value
        replace_raw(frames[7], body)
    rejected('provisional_is_not_final', lambda f, s, p, c: mutate_spot(f, 'x', False))
    rejected('string_true_is_not_boolean', lambda f, s, p, c: mutate_spot(f, 'x', 'true'))
    rejected('inconsistent_close_marker', lambda f, s, p, c: mutate_spot(f, 'T', 120_000))
    def early_final(frames, *_):
        body = decode(frames[7]['payload']['raw_text'])
        body['E'] = 119_999
        replace_raw(frames[7], body)
    rejected('final_before_boundary', early_final)
    def mutate_change(frames, field, value):
        body = decode(frames[6]['payload']['raw_text'])
        body[field] = value
        replace_raw(frames[6], body)
    rejected('wrong_market_condition', lambda f, s, p, c: mutate_change(f, 'market', '0x' + 'c' * 64))
    rejected('venue_timestamp_regression', lambda f, s, p, c: mutate_change(f, 'timestamp', '99999'))
    rejected('empty_update_batch', lambda f, s, p, c: mutate_change(f, 'price_changes', []))
    def duplicate_level(frames, *_):
        body = decode(frames[6]['payload']['raw_text'])
        body['price_changes'].append(body['price_changes'][0])
        replace_raw(frames[6], body)
    rejected('duplicate_level_operation', duplicate_level)
    def missing_seed(frames, *_):
        body = decode(frames[5]['payload']['raw_text'])
        replace_raw(frames[5], body[:1])
    rejected('unseeded_target_delta', missing_seed)
    rejected('duplicate_json_key', lambda f, s, p, c: replace_raw(f[7], '{"e":"kline","e":"kline"}'))
    rejected('nonfinite_json_constant', lambda f, s, p, c: replace_raw(f[7], '{"e":NaN}'))
    incomplete = list(deepcopy(artificial_fixture()))
    incomplete[0] = incomplete[0][:7] + [incomplete[0][-1]]
    incomplete[0][-1]['payload']['reason'] = 'bounded_capture_timeout'
    resign(incomplete[0])
    incomplete[1]['common_marker_sequence'] = None
    incomplete[2] = projection(incomplete[0])
    incomplete[3].update(state='bounded_capture_timeout', received_messages_by_source={'polymarket': 2, 'binance': 0})
    result = verify_objects(*incomplete, observer=observer)
    require(result['state'] == 'capture_incomplete' and not result['reconstruction_claimed']
            and 'independent_native_book_views' not in result, 'Incomplete capture claimed native reconstruction')
    passed.append('incomplete_capture_retains_diagnosis_without_reconstruction')
    excluded = deepcopy(incomplete)
    excluded[0][6]['kind'] = 'excluded_received'
    excluded[0][6]['payload'].pop('raw_text')
    excluded[0][6]['payload']['error_class'] = 'ValueError'
    excluded[0][-1]['payload']['reason'] = 'incomplete_application_prefix'
    resign(excluded[0])
    excluded[2] = projection(excluded[0])
    excluded[3].update(state='incomplete_application_prefix', excluded_application_payloads=1,
                       received_messages_by_source={'polymarket': 1, 'binance': 0})
    result = verify_objects(*excluded, observer=observer)
    require(result['state'] == 'capture_incomplete' and not result['reconstruction_claimed']
            and result['excluded_application_payloads'] == 1, 'Excluded application content was treated as complete')
    passed.append('excluded_payload_keeps_diagnosis_without_native_state_claim')
    crossed = list(deepcopy(artificial_fixture()))
    body = decode(crossed[0][6]['payload']['raw_text'])
    body['price_changes'][1]['price'] = '0.7'
    replace_raw(crossed[0][6], body)
    resign(crossed[0])
    crossed[2] = projection(crossed[0])
    result = verify_objects(*crossed, observer=observer)
    require(result['independent_native_book_views']['101']['status'] == 'locked_or_crossed'
            and not result['execution_eligibility_established'], 'Reconstruction was confused with executable quality')
    passed.append('locked_crossed_book_reconstructed_without_execution_eligibility')
    return {'evidence_type': 'artificial_fixtures_only', 'passed': len(passed), 'cases': passed}


def run(input_dir):
    paths = {name: input_dir / name for name in ('completion.json', 'session.json', 'frames.jsonl', 'polymarket_journal.jsonl')}
    completion = decode(paths['completion.json'].read_bytes())
    hashes = {name: digest(path.read_bytes()) for name, path in paths.items()}
    require(completion['files_sha256'] == {name: hashes[name] for name in hashes if name != 'completion.json'},
            'Producer file binding differs from actual inputs')
    require(completion['runner_sha256'] == digest(PRODUCER.read_bytes()), 'Producer code differs from captured version')
    source_hashes = completion['source_paths_sha256']
    for path, expected in source_hashes.items():
        require(digest(Path(path).read_bytes()) == expected, 'Bound identity source changed: ' + path)
    require(completion['sample_excluded_from_evaluation'] is True
            and completion['research_contracts_subscribed'] == completion['formal_prospective_trials_started']
            == completion['brokerage_orders_sent'] == completion['model_calls'] == completion['returns_calculated'] == 0,
            'Capture does not retain the nonresearch transport scope')
    session = decode(paths['session.json'].read_bytes())
    frames, projected = load_lines(paths['frames.jsonl']), load_lines(paths['polymarket_journal.jsonl'])
    roster_paths = [Path(path) for path in source_hashes if Path(path).name == 'documented_sample_roster.json']
    require(len(roster_paths) == 1, 'Missing unique documented nonresearch sample roster binding')
    bound = decode(roster_paths[0].read_bytes())
    require({bound['yes']: bound['condition_id'], bound['no']: bound['condition_id']} == session['roster'],
            'Capture roster differs from bound public example')
    observer = runpy.run_path(str(OBSERVER))
    require(list(observer['load_capture'](paths['polymarket_journal.jsonl'])) == projected,
            '121 parser did not retain exact validated projection')
    checks = fixture_checks(observer)
    result = verify_objects(frames, session, projected, completion, observer)
    result.update(verified_at_utc=datetime.now(UTC).isoformat(), input_directory=str(input_dir),
                  input_files_sha256=hashes, identity_sources_sha256=source_hashes,
                  code_paths_sha256={str(path): digest(path.read_bytes()) for path in (Path(__file__), PRODUCER, OBSERVER, REPLAY)},
                  offline_artificial_checks=checks, network_requests_sent=0,
                  methodological_limits=['No hypothesis, cohort, execution rule, freshness threshold or fee parameter was selected.',
                                         'Monotonic local readiness is separate from exchange event time and unknown UTC clock offset.',
                                         'Hash chains bind the retained bytes; they do not prove venue-wide delivery completeness.',
                                         'Observed side ages are diagnostics, not admission decisions.',
                                         'No trading intention, fill, return, settlement result or model output was computed.'])
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input-dir', type=Path, default=DEFAULT_INPUT)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        print(canonical(fixture_checks(runpy.run_path(str(OBSERVER)))))
        return
    output = args.output or args.input_dir / 'independent_verification.json'
    if output.exists():
        raise FileExistsError(output)
    try:
        result = run(args.input_dir)
    except (ValueError, KeyError, TypeError, ArithmeticError, OSError) as error:
        result = {'state': 'rejected_capture', 'reconstruction_claimed': False, 'error_class': type(error).__name__,
                  'diagnosis': str(error), 'input_directory': str(args.input_dir), 'network_requests_sent': 0,
                  'verifier_sha256': digest(Path(__file__).read_bytes())}
    output.write_text(json.dumps(result, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + '\n', encoding='utf-8')
    print(canonical({'state': result['state'], 'output': str(output), 'output_sha256': digest(output.read_bytes()),
                     'reconstruction_claimed': result['reconstruction_claimed']}))
    if result['state'] == 'rejected_capture':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
