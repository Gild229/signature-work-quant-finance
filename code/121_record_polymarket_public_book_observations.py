import argparse
import asyncio
import base64
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import time
from uuid import uuid4


ENDPOINT = 'wss://ws-subscriptions-clob.polymarket.com/ws/market'
SCHEMA = 'polymarket_public_book_observer_v1'
BOOK_REPLAY = Path(__file__).with_name('50_rehearse_polymarket_book_replay.py')
HASH_ZERO = '0' * 64


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def validate_roster(roster):
    if not roster or not isinstance(roster, dict):
        raise ValueError('Supply a nonempty object of token IDs to condition IDs')
    for asset, condition in roster.items():
        if not re.fullmatch('[1-9][0-9]{0,77}', asset) or not re.fullmatch('0x[0-9a-f]{64}', condition):
            raise ValueError('Invalid token or condition ID')


class Journal:
    def __init__(self, destination):
        self.file = destination.open('x', encoding='utf-8')
        self.sequence = 0
        self.previous = HASH_ZERO

    def write(self, kind, payload=None):
        record = {'local_sequence': self.sequence, 'utc_epoch_ns': time.time_ns(),
                  'monotonic_ns': time.monotonic_ns(), 'kind': kind, 'payload': payload,
                  'previous_sha256': self.previous}
        digest = hashlib.sha256(canonical(record).encode()).hexdigest()
        self.file.write(canonical(record | {'sha256': digest}) + '\n')
        self.file.flush()
        self.sequence += 1
        self.previous = digest

    def close(self, reason):
        try:
            self.write('terminated', {'reason': reason})
            os.fsync(self.file.fileno())
        finally:
            self.file.close()


async def receive(socket, journal, duration, heartbeat):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + duration
    next_ping = loop.time() + heartbeat
    pong_due = None
    while (now := loop.time()) < deadline:
        if pong_due is not None and now >= pong_due:
            return 'pong_deadline_missed'
        if now >= next_ping and pong_due is None:
            await socket.send('PING')
            journal.write('ping_sent')
            next_ping = loop.time() + heartbeat
            pong_due = next_ping
        wake = min(deadline, next_ping if pong_due is None else pong_due)
        try:
            frame = await asyncio.wait_for(socket.recv(), timeout=max(0, wake - loop.time()))
        except TimeoutError:
            continue
        if isinstance(frame, bytes):
            journal.write('received_binary', base64.b64encode(frame).decode('ascii'))
        else:
            journal.write('received_text', frame)
        if frame == 'PONG':
            pong_due = None
    return 'duration_elapsed'


async def capture(destination, roster, duration, *, endpoint=ENDPOINT, heartbeat=10):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, WebSocketException

    validate_roster(roster)
    if not math.isfinite(duration) or duration <= 0 or not math.isfinite(heartbeat) or heartbeat <= 0:
        raise ValueError('Capture duration and heartbeat cadence must be finite and positive')
    journal = Journal(destination)
    reason = 'interrupted'
    try:
        journal.write('started', {'schema': SCHEMA, 'session_id': str(uuid4()), 'endpoint': endpoint,
                                  'roster': roster, 'duration_seconds': duration, 'heartbeat_seconds': heartbeat})
        async with connect(endpoint, ping_interval=None, open_timeout=10, close_timeout=2, proxy=None) as socket:
            journal.write('connected')
            subscription = canonical({'assets_ids': sorted(roster), 'type': 'market'})
            await socket.send(subscription)
            journal.write('subscribed', subscription)
            reason = await receive(socket, journal, duration, heartbeat)
    except ConnectionClosed as failure:
        journal.write('peer_closed', {'code': None if failure.rcvd is None else failure.rcvd.code})
        reason = 'peer_closed'
    except (OSError, TimeoutError, WebSocketException) as failure:
        journal.write('transport_error', {'class': type(failure).__name__})
        reason = 'transport_error'
    finally:
        journal.close(reason)
    return reason


def decode_levels(values, side):
    if not isinstance(values, list):
        raise ValueError('Expected a list of levels')
    return [(side, Decimal(row['price']), Decimal(row['size'])) for row in values]


def book_updates(event, roster):
    kind = event['event_type']
    market = event['market']
    ignored = 0
    if kind == 'book':
        by_asset = {event['asset_id']: decode_levels(event['bids'], 'bids') + decode_levels(event['asks'], 'asks')}
    else:
        if kind != 'price_change':
            raise ValueError('Unexpected market payload')
        if market not in roster.values():
            raise ValueError('Price update did not match a subscribed condition')
        by_asset = defaultdict(list)
        changes = event['price_changes']
        if not isinstance(changes, list) or not changes:
            raise ValueError('Empty or malformed change batch')
        for row in changes:
            asset = row['asset_id']
            if asset not in roster:
                ignored += 1
                continue
            side = {'BUY': 'bids', 'SELL': 'asks'}[row['side']]
            by_asset[asset].append((side, Decimal(row['price']), Decimal(row['size'])))
    if any(roster.get(asset) != market for asset in by_asset):
        raise ValueError('Order book did not match the subscribed condition and token')
    venue_ms = int(event['timestamp'])
    if venue_ms <= 0:
        raise ValueError('Expected a positive venue epoch millisecond')
    normalized = 'snapshot' if kind == 'book' else 'size_updates'
    return normalized, venue_ms, by_asset, ignored


def observe(records, roster, through_sequence):
    shared = runpy.run_path(str(BOOK_REPLAY))
    levels_by_asset = {}
    sources = {}
    side_sources = {}
    venue_watermarks = {}
    counters = Counter()
    last = None
    for record in records:
        last = record
        if record['local_sequence'] > through_sequence:
            continue
        kind = record['kind']
        if kind in {'peer_closed', 'transport_error', 'terminated', 'received_binary'}:
            levels_by_asset.clear()
            sources.clear()
            side_sources.clear()
            counters[kind] += 1
        if kind != 'received_text' or record['payload'] == 'PONG':
            continue
        try:
            decoded = json.loads(record['payload'], parse_float=Decimal)
            events = decoded if isinstance(decoded, list) else [decoded]
            for event in events:
                event_type = event['event_type']
                if event_type in {'last_trade_price', 'tick_size_change', 'best_bid_ask'}:
                    counters[event_type] += 1
                    continue
                update, venue_ms, assets, ignored = book_updates(event, roster)
                if ignored:
                    counters['unsubscribed_same_condition_price_changes_ignored'] += ignored
                for asset, levels in assets.items():
                    if venue_ms < venue_watermarks.get(asset, 0):
                        levels_by_asset.pop(asset, None)
                        sources.pop(asset, None)
                        side_sources.pop(asset, None)
                        counters['venue_time_regression_cleared_token'] += 1
                        continue
                    venue_watermarks[asset] = venue_ms
                    stream = shared['Stream']('public_market_websocket', '', roster[asset], asset)
                    venue_time = datetime.fromtimestamp(venue_ms // 1000, UTC) + timedelta(milliseconds=venue_ms % 1000)
                    captured_time = datetime.fromtimestamp(record['utc_epoch_ns'] / 10**9, UTC)
                    message = shared['Message'](stream, record['local_sequence'], venue_time, captured_time,
                                                update, tuple(levels), record['sha256'])
                    new_book = shared['apply_message'](levels_by_asset.get(asset), message)
                    if new_book is None:
                        counters['unseeded_delta'] += 1
                        continue
                    levels_by_asset[asset] = new_book
                    sources[asset] = {'market_timestamp_ms': venue_ms, 'local_sequence': record['local_sequence'],
                                      'record_sha256': record['sha256'], 'received_utc_epoch_ns': record['utc_epoch_ns'],
                                      'received_monotonic_ns': record['monotonic_ns']}
                    touched = ('bids', 'asks') if update == 'snapshot' else {side for side, _, _ in levels}
                    per_side = side_sources.setdefault(asset, {})
                    per_side.update({side: sources[asset] for side in touched})
                    counters[update] += 1
        except (ValueError, TypeError, KeyError, ArithmeticError, OSError):
            levels_by_asset.clear()
            sources.clear()
            side_sources.clear()
            counters['unusable_text_cleared_state'] += 1

    observed = {}
    for asset, condition in roster.items():
        book = levels_by_asset.get(asset)
        if book is None:
            observed[asset] = {'condition_id': condition, 'status': 'no_current_observation',
                               'source': None, 'side_sources': None, 'bids': None, 'asks': None}
            continue
        bid, ask = max(book['bids'], default=None), min(book['asks'], default=None)
        if bid is None or ask is None:
            status = 'missing_side'
        elif bid >= ask:
            status = 'locked_or_crossed'
        else:
            status = 'two_sided_local_view'
        observed[asset] = {'condition_id': condition, 'status': status, 'source': sources[asset],
                           'side_sources': side_sources[asset],
                           'bids': [[str(p), str(book['bids'][p])] for p in sorted(book['bids'], reverse=True)],
                           'asks': [[str(p), str(book['asks'][p])] for p in sorted(book['asks'])]}
    return observed, dict(counters), last


def load_capture(path):
    previous = None
    with path.open(encoding='utf-8') as source:
        for sequence, line in enumerate(source):
            record = json.loads(line)
            signed = record.pop('sha256')
            parent = HASH_ZERO if previous is None else previous['sha256']
            if (record['local_sequence'] != sequence or record['previous_sha256'] != parent
                    or previous is not None and record['monotonic_ns'] < previous['monotonic_ns']
                    or not line.endswith('\n')
                    or signed != hashlib.sha256(canonical(record).encode()).hexdigest()):
                raise ValueError('Journal order, timestamp or digest was altered')
            if sequence == 0 and (record['kind'] != 'started' or record['payload']['schema'] != SCHEMA):
                raise ValueError('Unexpected journal start or schema')
            if previous is not None and (record['kind'] == 'started' or previous['kind'] == 'terminated'):
                raise ValueError('Do not concatenate sessions')
            previous = record | {'sha256': signed}
            yield previous
    if previous is None or previous['kind'] != 'terminated':
        raise ValueError('Journal has no complete start-to-termination envelope')


def audit(path, through_sequence):
    records = load_capture(path)
    metadata = next(records)['payload']
    roster = metadata['roster']
    validate_roster(roster)
    views, counters, last = observe(records, roster, through_sequence)
    if last is None or not 0 <= through_sequence <= last['local_sequence']:
        raise ValueError('Choose a local sequence present in this capture')
    return {'session_id': metadata['session_id'], 'terminal_record_sha256': last['sha256'],
            'through_local_sequence': through_sequence, 'records': last['local_sequence'] + 1,
            'termination_reason': last['payload']['reason'], 'observed_books': views,
            'diagnostics': counters, 'exchange_stream_completeness_verified': False,
            'historical_order_arrival_authenticated': False, 'orders_simulated': 0}


def main():
    parser = argparse.ArgumentParser()
    operations = parser.add_subparsers(dest='command', required=True)
    record = operations.add_parser('capture')
    record.add_argument('--roster', type=Path, required=True)
    record.add_argument('--duration-seconds', type=float, required=True)
    record.add_argument('--output', type=Path, required=True)
    replay = operations.add_parser('audit')
    replay.add_argument('capture_log', type=Path)
    replay.add_argument('--through-local-sequence', type=int, required=True)
    args = parser.parse_args()
    if args.command == 'capture':
        reason = asyncio.run(capture(args.output, json.loads(args.roster.read_text()), args.duration_seconds))
        print(reason)
        if reason != 'duration_elapsed':
            raise SystemExit(2)
    else:
        print(json.dumps(audit(args.capture_log, args.through_local_sequence), indent=2))


if __name__ == '__main__':
    main()
