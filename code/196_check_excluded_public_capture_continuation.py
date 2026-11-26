import argparse
import asyncio
from collections import Counter
from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from time import monotonic_ns
from uuid import uuid4


HERE = Path(__file__).resolve().parent
PRODUCER = HERE / '168_record_polymarket_binance_complete_observer.py'
REPLAY_PATH = HERE / '184_replay_polymarket_observed_common_input.py'
BASE = runpy.run_path(str(PRODUCER))
REPLAY = runpy.run_path(str(REPLAY_PATH))
CHECKER = REPLAY['CHECKER']
ROOT, CLOCK, digest, require = (BASE[key] for key in ('ROOT', 'CLOCK', 'DIGEST', 'REQUIRE'))
SPOT, MARKET = BASE['SPOT'], BASE['MARKET']
OUTPUT = ROOT / 'polymarket_excluded_public_capture_continuation_20261126'
ROSTER = ROOT / 'polymarket_development_token_crosswalk_20261126'
ROSTER_PIN = '6bad39a7d6e913f9e4eade7c39278181008b4f1c0962bdd5d637007ba7b832ef'
OFFSETS = (5, 10, 15)
BEFORE = 'monotonic_before_wall_read_ns'
AFTER = 'monotonic_after_wall_read_ns'


class ExtendedCapture(BASE['Capture']):
    def __init__(self, destination, metadata):
        self.ready = asyncio.Event()
        self.ready_clock = None
        super().__init__(destination, metadata)

    def write(self, source, kind, payload=None, clock=None):
        sampled = clock or CLOCK()
        index = super().write(source, kind, payload, sampled)
        if kind == 'common_marker':
            self.ready_clock = sampled
            self.ready.set()
        return index

    def receive(self, source, frame, clock):
        already_ready = self.ready.is_set()
        reason = super().receive(source, frame, clock)
        if already_ready and reason == 'duplicate_binance_final_before_common_marker':
            return None
        return reason


def excluded_roster():
    roster, sources = BASE['TRANSPORT']['sample_roster']()
    receipt_path = ROSTER / 'completion.json'
    receipt = receipt_path.read_bytes()
    require(digest(receipt) == ROSTER_PIN, 'Development token roster version changed')
    path = ROSTER / 'token_crosswalk.json'
    body = path.read_bytes()
    require(digest(body) == json.loads(receipt)['files_sha256'][path.name], 'Development token identities changed')
    conditions = [condition for event in json.loads(body) for condition in event['conditions']]
    tokens = {row[field] for row in conditions for field in ('yes_asset_id', 'no_asset_id')}
    require(len(tokens) == 396 and len(roster) == 2 and not set(roster) & tokens
            and not set(roster.values()) & {row['condition_id'] for row in conditions}, 'Public sample is not disjoint from the research roster')
    return roster, sources | {str(receipt_path): ROSTER_PIN, str(path): digest(body)}


async def collect(capture, tls):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

    class DirectConnection(connect):
        def process_redirect(self, error):
            return error

    def settings(source, endpoint):
        capture.attempts[source] += 1
        return DirectConnection(endpoint, ssl=tls, proxy=None, open_timeout=10, close_timeout=2, ping_interval=None, max_size=65536)

    def connected(source, socket):
        peer = socket.transport.get_extra_info('ssl_object')
        capture.write(source, 'connected', {'tls_version': peer.version(),
                                             'peer_certificate_sha256': digest(peer.getpeercert(binary_form=True))})

    async def reader(source, socket):
        for _ in range(512):
            raw = await socket.recv()
            rest = capture.receive(source, raw, CLOCK())
            if rest is not None:
                return rest
        return f'{source}_frame_limit_reached'

    async def checkpoints():
        await capture.ready.wait()
        for seconds in OFFSETS:
            target = capture.ready_clock[AFTER] + seconds * 10**9
            while (remaining := target - monotonic_ns()) > 0:
                await asyncio.sleep(remaining / 10**9)
            capture.write('host', 'transport_checkpoint', {'seconds_after_local_readiness': seconds,
                                                           'planned_monotonic_ns': target})
        return 'bounded_continuation_finished'

    try:
        async with settings('polymarket', MARKET['ENDPOINT']) as poly:
            connected('polymarket', poly)
            async with settings('binance', SPOT['ENDPOINT']) as btc:
                connected('binance', btc)
                capture.planned_minute_end_ms = SPOT['expected_close_boundary'](CLOCK())
                capture.write('host', 'planned_minute', {'planned_minute_end_ms': capture.planned_minute_end_ms})
                subscription = BASE['CANONICAL']({'assets_ids': sorted(capture.metadata['roster']), 'type': 'market'})
                await poly.send(subscription)
                capture.write('polymarket', 'subscribed', subscription)
                tasks = [asyncio.create_task(operation) for operation in (reader('polymarket', poly), reader('binance', btc),
                                                                          BASE['ping_market'](poly, capture), checkpoints())]
                try:
                    finished, _ = await asyncio.wait(tasks, timeout=90, return_when=asyncio.FIRST_COMPLETED)
                    if not finished:
                        return 'bounded_transport_timeout', None
                    reasons = [task.result() for task in tasks if task in finished]
                    if reasons == ['bounded_continuation_finished']:
                        return reasons[0], None
                    return 'early_transport_end', reasons
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    except InvalidStatus as error:
        return 'websocket_handshake_rejected', error.response.status_code
    except ConnectionClosed as error:
        return 'websocket_peer_closed', error.rcvd.code if error.rcvd is not None else None
    except (OSError, TimeoutError, WebSocketException, ValueError, KeyError, TypeError, ArithmeticError) as error:
        return 'transport_or_payload_error', type(error).__name__


def replay(path, roster, status):
    frames = CHECKER['load_lines'](path)
    require(frames[0]['kind'] == 'started' and frames[-1]['kind'] == 'terminated'
            and frames[-1]['payload']['reason'] == status and frames[0]['payload']['roster'] == roster,
            'Combined envelope or excluded roster differs')
    prior, clock_end = CHECKER['ZERO'], 0
    for index, row in enumerate(frames):
        require(row['sequence'] == index and row['previous_sha256'] == prior
                and row == CHECKER['signed']({key: value for key, value in row.items() if key != 'sha256'})
                and clock_end <= row['clock'][BEFORE] <= row['clock'][AFTER], 'Persisted row monotonic order or digest differs')
        prior, clock_end = row['sha256'], row['clock'][AFTER]
        if row['kind'] == 'received_text':
            raw = row['payload']['raw_text'].encode()
            require(len(raw) == row['payload']['raw_bytes'] and digest(raw) == row['payload']['raw_sha256'], 'Native frame digest differs')
            if row['source'] == 'polymarket':
                BASE['market_events'](raw, roster)
            else:
                SPOT['parse_native'](raw)
    ready = [row for row in frames if row['kind'] == 'common_marker']
    points = [row for row in frames if row['kind'] == 'transport_checkpoint']
    values = [row['payload']['seconds_after_local_readiness'] for row in points]
    require(len(ready) <= 1 and values == list(OFFSETS[:len(points)]) and (not points or ready), 'Missing or duplicate transport phase')
    require(status != 'bounded_continuation_finished' or (len(ready) == 1 and values == list(OFFSETS)), 'Finished status lacks its markers')
    result = {'raw_application_frames': dict(Counter(row['source'] for row in frames if row['kind'] == 'received_text')),
              'observations_after_first_ready': None, 'diagnostic_checkpoints': []}
    if not ready:
        return result
    mark, = ready
    ref = frames[mark['payload']['binance_final_sequence']]
    require(ref['source'] == 'binance' and ref['kind'] == 'received_text' and ref['clock'][AFTER] < mark['clock'][BEFORE],
            'Initial readiness is missing its prior BTC message')
    final = CHECKER['native_spot'](ref['payload']['raw_text'])
    require(final['native_final_flag'] and final['nominal_end_exclusive_ms'] == mark['payload']['planned_minute_end_ms'],
            'Readiness minute differs from the planned native candle')

    def observed_until(end):
        raw = [row for row in frames if row['kind'] == 'received_text' and mark['clock'][AFTER] < row['clock'][BEFORE]
               and row['clock'][AFTER] < end]
        total = Counter(row['source'] for row in raw)
        poly_payloads = [row['payload']['raw_text'] for row in raw if row['source'] == 'polymarket']
        return {'binance_application_frames': total['binance'], 'polymarket_application_frames': total['polymarket'],
                'polymarket_non_heartbeat_frames': sum(value != 'PONG' for value in poly_payloads)}

    result['observations_after_first_ready'] = observed_until(frames[-1]['clock'][BEFORE])
    for point in points:
        start, target = point['clock'][BEFORE], point['payload']['planned_monotonic_ns']
        seconds = point['payload']['seconds_after_local_readiness']
        require(target == mark['clock'][AFTER] + seconds * 10**9 and start >= target, 'Measured checkpoint precedes its diagnostic target')
        result['diagnostic_checkpoints'].append({'seconds_after_local_readiness': seconds,
                                                  'local_scheduling_lag_ns': start - target, **observed_until(start)})
    return result


def run(output, verify):
    roster, sources = excluded_roster()
    path = output / 'frames.jsonl'
    source_code = {str(item): digest(item.read_bytes()) for item in (Path(__file__).resolve(), PRODUCER, REPLAY_PATH, REPLAY['CHECKER_PATH'])}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require(saved['source_files_sha256'] == sources and saved['source_code_sha256'] == source_code
                and saved['journal_sha256'] == digest(path.read_bytes()) and replay(path, roster, saved['state']) == saved['observations'],
                'Saved excluded capture did not reconstruct')
        return saved
    require(not output.exists(), 'Output already exists')
    tls, runtime = SPOT['validate_runtime']()
    metadata = {'schema': 'excluded_public_continuation_rehearsal_v1', 'session_id': str(uuid4()), 'roster': roster,
                'scope': 'known public nonresearch sample', 'polymarket_endpoint': MARKET['ENDPOINT'],
                'binance_endpoint': SPOT['ENDPOINT'], 'heartbeat_seconds': BASE['HEARTBEAT']}
    with TemporaryDirectory(prefix='sw-excluded-continuation-', dir=output.parent) as scratch:
        stage = Path(scratch) / output.name
        stage.mkdir()
        journal = stage / path.name
        with journal.open('x', encoding='utf-8') as file:
            capture = ExtendedCapture(file, metadata)
            print('Opening one bounded excluded-sample capture.', flush=True)
            state, detail = asyncio.run(collect(capture, tls))
            capture.write('host', 'terminated', {'reason': state})
        observations = replay(journal, roster, state)
        receipt = {'state': state, 'error_detail': detail, 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'source_files_sha256': sources, 'source_code_sha256': source_code, 'runtime': runtime,
                   'journal_sha256': digest(journal.read_bytes()), 'connection_attempts_by_source': capture.attempts,
                   'observations': observations, 'sample_excluded_from_eval': True, 'research_contracts_subscribed': 0,
                   'model_calls': 0, 'brokerage_orders_sent': 0, 'formal_prospective_trials_started': 0,
                   'limits': ['A brief public transport diagnostic after locally observed readiness, with no strategy or order.',
                              'A quiet market feed does not imply complete exchange-side observation. The diagnostic does not authenticate executable arrival or prices.']}
        (stage / 'completion.json').write_bytes(REPLAY['encode'](receipt))
        stage.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    receipt = run(args.output, args.verify)
    print(json.dumps({key: receipt[key] for key in ('state', 'error_detail', 'observations')}, sort_keys=True))
