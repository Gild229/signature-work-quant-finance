import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from uuid import uuid4


HERE = Path(__file__).resolve().parent
TRANSPORT_PATH = HERE / '164_check_polymarket_binance_shared_observer.py'
TRANSPORT = runpy.run_path(str(TRANSPORT_PATH))
SPOT, MARKET = TRANSPORT['SPOT'], TRANSPORT['MARKET']
ROOT = TRANSPORT['ROOT']
OUTPUT = ROOT / 'polymarket_binance_complete_observer_20261126'
SCHEMA = 'polymarket_binance_complete_observer_v1'
HEARTBEAT = 10
READ_LIMIT = 75
FRAME_LIMIT = 192
REGULAR_MARKET_TYPES = {'book', 'price_change', 'last_trade_price', 'tick_size_change', 'best_bid_ask'}
OUTCOME_FIELDS = {'outcome_prices', 'outcomePrices', 'winning_asset_id', 'winning_outcome', 'resolution', 'payouts'}
CANONICAL = MARKET['canonical']
DIGEST = TRANSPORT['digest']
CLOCK = SPOT['clock_sample']
REQUIRE = TRANSPORT['require']


def market_events(raw, roster):
    if raw == b'PONG':
        return []
    body = json.loads(raw, object_pairs_hook=SPOT['PROFILE']['BRIDGE']['ACTION']['unique_dict'])
    events = body if isinstance(body, list) else [body]
    REQUIRE(events and all(isinstance(event, dict) for event in events), 'Invalid market event batch')
    for event in events:
        kind = event.get('event_type')
        REQUIRE(kind in REGULAR_MARKET_TYPES and not (event.keys() & OUTCOME_FIELDS), 'Market event outside transport scope')
        condition = event['market']
        REQUIRE(condition in roster.values(), 'Market event outside bound condition')
        if kind in {'book', 'price_change'}:
            MARKET['book_updates'](event, roster)
        else:
            REQUIRE(event.get('asset_id') in roster and roster[event['asset_id']] == condition,
                    'Unexpected token in ancillary market event')
    return events


class Capture:
    def __init__(self, destination, metadata):
        self.destination = destination
        self.metadata = metadata
        self.sequence = 0
        self.previous = MARKET['HASH_ZERO']
        self.seeded = set()
        self.update_after_seeds = False
        self.final_sequence = None
        self.planned_minute_end_ms = None
        self.marker_sequence = None
        self.attempts = dict.fromkeys(('polymarket', 'binance'), 0)
        self.messages = dict.fromkeys(('polymarket', 'binance'), 0)
        self.spot_open_ms = set()
        self.rejected_messages = 0
        self.write('host', 'started', metadata)

    def write(self, source, kind, payload=None, clock=None):
        row = {'sequence': self.sequence, 'source': source, 'kind': kind, 'clock': clock or CLOCK(),
               'payload': payload, 'previous_sha256': self.previous}
        raw = CANONICAL(row).encode()
        self.previous = DIGEST(raw)
        self.sequence += 1
        self.destination.write(CANONICAL(row | {'sha256': self.previous}) + '\n')
        self.destination.flush()
        return row['sequence']

    def receive(self, source, frame, clock):
        raw = frame.encode() if isinstance(frame, str) else frame
        summary = {'raw_sha256': DIGEST(raw), 'raw_bytes': len(raw)}
        try:
            if not isinstance(frame, str):
                raise ValueError('Unexpected binary application message')
            if source == 'polymarket':
                events = market_events(raw, self.metadata['roster'])
            else:
                kind, point = SPOT['parse_native'](raw)
                REQUIRE(kind == 'kline' or raw and kind == 'server_shutdown', 'Unknown spot application message')
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            self.rejected_messages += 1
            self.write(source, 'excluded_received', summary | {'error_class': type(error).__name__}, clock)
            return 'out_of_scope_or_malformed_application_message'
        sequence = self.write(source, 'received_text', summary | {'raw_text': frame}, clock)
        self.messages[source] += 1
        if source == 'polymarket':
            _, initial_books = TRANSPORT['native_points'](raw, self.metadata['roster'])
            seeded_before_frame = self.seeded == self.metadata['roster'].keys()
            self.seeded.update(book['asset_id'] for book in initial_books)
            if seeded_before_frame:
                self.update_after_seeds |= any(event['event_type'] == 'price_change'
                    and any(row['asset_id'] in self.seeded for row in event['price_changes']) for event in events)
        elif point is None:
            return 'binance_shutdown_notice'
        else:
            self.spot_open_ms.add(point['open_ms'])
            if point['native_final_flag'] and point['nominal_end_exclusive_ms'] == self.planned_minute_end_ms:
                if self.final_sequence is not None:
                    return 'duplicate_binance_final_before_common_marker'
                self.final_sequence = sequence
        if self.marker_sequence is None and self.final_sequence is not None and self.update_after_seeds:
            self.marker_sequence = self.write('host', 'common_marker', {
                'binance_final_sequence': self.final_sequence, 'planned_minute_end_ms': self.planned_minute_end_ms})
        return None


async def read_frames(source, socket, capture):
    for _ in range(FRAME_LIMIT):
        frame = await socket.recv()
        stamp = CLOCK()
        reason = capture.receive(source, frame, stamp)
        if reason is not None:
            return reason
        if capture.marker_sequence is not None:
            return 'common_marker_recorded'
    return f'{source}_frame_limit'


async def ping_market(socket, capture):
    while True:
        await asyncio.sleep(HEARTBEAT)
        capture.write('polymarket', 'ping_sent')
        await socket.send('PING')


async def collect(capture, tls):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

    class DirectConnection(connect):
        def process_redirect(self, error):
            return error

    def settings(source, endpoint):
        capture.attempts[source] += 1
        return DirectConnection(endpoint, ssl=tls, proxy=None, open_timeout=10, close_timeout=2,
                                ping_interval=None, max_size=65_536)

    def connected(source, socket):
        peer = socket.transport.get_extra_info('ssl_object')
        capture.write(source, 'connected', {'tls_version': peer.version(),
                      'peer_certificate_sha256': DIGEST(peer.getpeercert(binary_form=True))})

    try:
        async with settings('polymarket', MARKET['ENDPOINT']) as market:
            connected('polymarket', market)
            async with settings('binance', SPOT['ENDPOINT']) as spot:
                connected('binance', spot)
                capture.planned_minute_end_ms = SPOT['expected_close_boundary'](CLOCK())
                capture.write('host', 'planned_minute', {'planned_minute_end_ms': capture.planned_minute_end_ms})
                subscription = CANONICAL({'assets_ids': sorted(capture.metadata['roster']), 'type': 'market'})
                await market.send(subscription)
                capture.write('polymarket', 'subscribed', subscription)
                tasks = [asyncio.create_task(read_frames('polymarket', market, capture)),
                         asyncio.create_task(read_frames('binance', spot, capture)),
                         asyncio.create_task(ping_market(market, capture))]
                try:
                    done, _ = await asyncio.wait(tasks, timeout=READ_LIMIT, return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        return 'bounded_capture_timeout', None
                    statuses = [task.result() for task in tasks if task in done]
                    if capture.marker_sequence is not None and set(statuses) == {'common_marker_recorded'}:
                        return 'common_marker_recorded', None
                    return 'incomplete_application_prefix', statuses
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    except InvalidStatus as error:
        return 'public_websocket_handshake_rejected', error.response.status_code
    except ConnectionClosed as error:
        return 'public_websocket_closed', error.rcvd.code if error.rcvd is not None else None
    except (OSError, TimeoutError, WebSocketException, ValueError, KeyError, TypeError, ArithmeticError) as error:
        return 'bounded_transport_or_payload_failure', type(error).__name__


def project_market(frames, projected):
    previous = MARKET['HASH_ZERO']
    sequence = 0
    with frames.open(encoding='utf-8') as input_file, projected.open('x', encoding='utf-8') as output_file:
        for line in input_file:
            frame = json.loads(line)
            source, kind, payload = (frame[key] for key in ('source', 'kind', 'payload'))
            if source == 'host' and kind == 'started':
                payload = {key: payload[key] for key in ('session_id', 'roster', 'heartbeat_seconds')}
                payload.update(schema=MARKET['SCHEMA'], endpoint=MARKET['ENDPOINT'])
            elif source == 'host' and kind == 'terminated':
                pass
            elif source != 'polymarket':
                continue
            elif kind == 'received_text':
                payload = payload['raw_text']
            elif kind == 'excluded_received':
                kind = 'transport_error'
            clock = frame['clock']
            row = {'local_sequence': sequence, 'kind': kind, 'payload': payload, 'previous_sha256': previous,
                   'utc_epoch_ns': clock['host_wall_unix_ns'], 'monotonic_ns': clock['monotonic_after_wall_read_ns']}
            previous = DIGEST(CANONICAL(row).encode())
            output_file.write(CANONICAL(row | {'sha256': previous}) + '\n')
            sequence += 1


def run(output):
    tls, runtime = SPOT['validate_runtime']()
    roster, source_hashes = TRANSPORT['sample_roster']()
    if output.exists():
        raise FileExistsError(output)
    metadata = {'schema': SCHEMA, 'session_id': str(uuid4()), 'roster': roster,
                'polymarket_endpoint': MARKET['ENDPOINT'], 'binance_endpoint': SPOT['ENDPOINT'],
                'heartbeat_seconds': HEARTBEAT}
    with TemporaryDirectory(dir=output.parent, prefix='sw-raw-observer-') as temporary:
        stage = Path(temporary) / output.name
        stage.mkdir()
        frames_path = stage / 'frames.jsonl'
        with frames_path.open('x', encoding='utf-8') as frames:
            capture = Capture(frames, metadata)
            status, failure = asyncio.run(collect(capture, tls))
            capture.write('host', 'terminated', {'reason': status})
        project_market(frames_path, stage / 'polymarket_journal.jsonl')
        session = metadata | {'planned_minute_end_ms': capture.planned_minute_end_ms,
                              'common_marker_sequence': capture.marker_sequence}
        (stage / 'session.json').write_bytes(SPOT['encoded'](session))
        files = ('session.json', 'frames.jsonl', 'polymarket_journal.jsonl')
        receipt = {'state': status, 'failure_detail': failure, 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'sample_excluded_from_evaluation': True, 'research_contracts_subscribed': 0,
                   'formal_prospective_trials_started': 0, 'fee_and_minimum_terms_verified': False,
                   'brokerage_orders_sent': 0, 'model_calls': 0, 'returns_calculated': 0, 'reconnects': 0,
                   'independent_utc_alignment_verified': False, 'exchange_feed_completeness_verified': False,
                   'venue_order_arrival_authenticated': False, 'all_spot_application_bar_open_ms_seen': sorted(capture.spot_open_ms),
                   'connection_attempts_by_source': capture.attempts, 'received_messages_by_source': capture.messages,
                   'excluded_application_payloads': capture.rejected_messages,
                   'marker_basis': 'local readiness after both seeds, a later target update and the planned finalized minute',
                   'scope': 'official nonresearch example and public spot transport; no study cutoff or freshness rule',
                   'source_paths_sha256': source_hashes, 'runtime': runtime,
                   'files_sha256': {name: DIGEST((stage / name).read_bytes()) for name in files},
                   'runner_sha256': DIGEST(Path(__file__).read_bytes())}
        (stage / 'completion.json').write_bytes(SPOT['encoded'](receipt))
        stage.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    if not args.run:
        roster, _ = TRANSPORT['sample_roster']()
        assert market_events(b'PONG', roster) == []
        assert SPOT['fixture_checks']()
        print(json.dumps({'bound_example_assets': len(roster), 'requests_sent': 0}))
        return
    print(json.dumps(run(args.output), sort_keys=True))


if __name__ == '__main__':
    main()
