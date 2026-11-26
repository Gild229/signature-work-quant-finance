import argparse
import asyncio
from collections import Counter
from datetime import UTC, datetime
from importlib.metadata import distribution
import json
import os
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from time import monotonic_ns, time_ns


HERE = Path(__file__).resolve().parent
CORE = HERE / '194_rehearse_polymarket_recording_through_exit.py'
FIXTURE = runpy.run_path(str(CORE))
CHECKER, ROOT, encode, digest, require, BEFORE, AFTER, ARMS = (FIXTURE[key] for key in (
    'CHECKER', 'ROOT', 'encode', 'digest', 'require', 'BEFORE', 'AFTER', 'ARMS'))
OUTPUT = ROOT / 'polymarket_loopback_capture_20261126'
PRIORSHA = '5561204b501add2616fa477c62f39bf68d42cfbecc762a470880ef5302613a61'
WS_METADATA = '551e4ae9e806fcfa49dbe190e21c9df8293581e22544c2d0a6f841e6a7e71254'
CASES = ('complete', 'market_disconnect', 'method_timeout')
SOURCES = ('polymarket', 'binance')


def clock():
    before = monotonic_ns()
    wall = time_ns()
    return {BEFORE: before, AFTER: monotonic_ns(), 'host_wall_unix_ns': wall}


class SyncedJournal(FIXTURE['Journal']):
    def __init__(self, destination, metadata):
        self.destination = destination
        super().__init__(metadata, clock)

    def write(self, source, kind, payload=None):
        record = super().write(source, kind, payload)
        self.destination.write(encode(record))
        self.destination.flush()
        os.fsync(self.destination.fileno())
        return record


async def receive(source, websocket, journal, notifications, closed):
    async for raw in websocket:
        require(isinstance(raw, str) and len(raw.encode()) <= 65536, 'Unexpected loopback fixture payload')
        journal.receive(source, raw)
        notifications.put_nowait(digest(raw.encode()))
    journal.write(source, 'peer_closed', {'code': websocket.close_code, 'reason': websocket.close_reason})
    closed.set()


async def run_case(case, path):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    old, session, _, _ = CHECKER['artificial_fixture']()
    roster = session['roster']
    metadata = {'session_id': f'artificial-loopback-{case}', 'scope': 'artificial_fixture_only', 'case': case,
                'transport': 'localhost_websocket', 'polymarket_endpoint': 'loopback://polymarket', 'roster': roster,
                'planned_minute_end_ms': session['planned_minute_end_ms'], 'heartbeat_seconds': 10, 'formal_protocol_selected': False}
    inboxes = {source: asyncio.Queue() for source in SOURCES}
    closed = {source: asyncio.Event() for source in SOURCES}
    connected = {source: asyncio.Event() for source in SOURCES}
    channels = {}

    async def attach(socket):
        source = socket.request.path.removeprefix('/')
        require(socket.remote_address[0] == '127.0.0.1' and source in connected and source not in channels,
                'Unexpected loopback peer or path')
        channels[source] = socket
        connected[source].set()
        await socket.wait_closed()

    with path.open('xb') as file:
        journal = SyncedJournal(file, metadata)

        async def send(source, raw):
            expected = digest(raw.encode())
            journal.write('host', 'fixture_emitted', {'source': source, 'raw_sha256': expected})
            await channels[source].send(raw)
            require(await inboxes[source].get() == expected, 'Observed frame differed from the loopback send')

        def market(ask, timestamp):
            return encode([{'asset_id': asset, 'market': condition, 'event_type': 'book', 'timestamp': str(timestamp),
                            'bids': [{'price': '0.2', 'size': '4'}], 'asks': [{'price': ask, 'size': '5'}]}
                           for asset, condition in roster.items()]).decode().strip()

        started, release, finished = ({arm: asyncio.Event() for arm in ARMS} for _ in range(3))
        async with asyncio.timeout(8), serve(attach, '127.0.0.1', 0, max_size=65536, ping_interval=None) as server:
            hosts = {sock.getsockname()[0] for sock in server.sockets}
            require(hosts == {'127.0.0.1'}, 'Test listener must be loopback only')
            port = server.sockets[0].getsockname()[1]
            async with connect(f'ws://127.0.0.1:{port}/polymarket', proxy=None, ping_interval=None) as poly, connect(
                    f'ws://127.0.0.1:{port}/binance', proxy=None, ping_interval=None) as btc, asyncio.TaskGroup() as group:
                await asyncio.gather(*(signal.wait() for signal in connected.values()))
                for source, socket in zip(SOURCES, (poly, btc), strict=True):
                    require(socket.remote_address[0] == '127.0.0.1', 'Fixture client was redirected')
                    journal.write(source, 'connected', {'transport': 'loopback', 'host': '127.0.0.1'})
                    group.create_task(receive(source, socket, journal, inboxes[source], closed[source]))
                journal.write('polymarket', 'subscribed', sorted(roster))
                await send('polymarket', market('0.4', 100_000))
                spot = old[7]['payload']['raw_text']
                await send('binance', spot)
                cutoff = journal.write('host', 'predictor_cutoff')
                packet, _ = FIXTURE['view_at'](journal.frames, metadata, cutoff)
                workers = {arm: group.create_task(FIXTURE['mock_method'](arm, packet, release[arm], started[arm], finished[arm], journal))
                           for arm in ARMS}
                await asyncio.gather(*(signal.wait() for signal in started.values()))
                await send('polymarket', market('0.55', 121_000))
                await send('binance', spot)
                require(all(not signal.is_set() for signal in finished.values()), 'The messages were not received while both methods waited')
                release['kalman'].set()
                await finished['kalman'].wait()
                if case == 'method_timeout':
                    planned = monotonic_ns() + 25_000_000
                    try:
                        await asyncio.wait_for(finished['agent'].wait(), (planned - monotonic_ns()) / 1e9)
                    except TimeoutError:
                        journal.write('host', 'method_deadline', {'planned_monotonic_ns': planned})
                        journal.write('host', 'method_timeout', {'arm': 'agent'})
                    else:
                        raise AssertionError('Unreleased mock method unexpectedly completed')
                else:
                    release['agent'].set()
                    await finished['agent'].wait()
                    journal.write('host', 'method_deadline')
                    journal.write('host', 'modeled_arrival')
                    if case == 'market_disconnect':
                        await channels['polymarket'].close(code=1000, reason='fixture_disconnect')
                        await closed['polymarket'].wait()
                        await send('binance', spot)
                    else:
                        await send('polymarket', market('0.65', 122_000))
                    journal.write('host', 'modeled_exit')
                if case == 'method_timeout':
                    workers['agent'].cancel()
                for source in SOURCES:
                    await channels[source].close(code=1000, reason='fixture_complete')
                await asyncio.gather(*(signal.wait() for signal in closed.values()))
        journal.write('host', 'terminated', case)


def replay(path, expected_case):
    frames = [CHECKER['decode'](line) for line in path.read_bytes().splitlines()]
    metadata = frames[0]['payload']
    require(frames[0]['kind'] == 'started' and frames[-1]['kind'] == 'terminated' and frames[-1]['payload'] == expected_case
            and metadata['case'] == expected_case and metadata['transport'] == 'localhost_websocket', 'Loopback journal envelope changed')
    sent, received, marks, requests, finals, closed = Counter(), Counter(), {}, {}, {}, {}
    previous, clock_end = CHECKER['ZERO'], 0
    for index, row in enumerate(frames):
        require(row['sequence'] == index and row['previous_sha256'] == previous
                and row == CHECKER['signed']({key: value for key, value in row.items() if key != 'sha256'})
                and clock_end <= row['clock'][BEFORE] <= row['clock'][AFTER], 'Persisted record or monotonic bracket changed')
        previous, clock_end = row['sha256'], row['clock'][AFTER]
        kind, payload = row['kind'], row['payload']
        if kind == 'fixture_emitted':
            sent[payload['source'], payload['raw_sha256']] += 1
        elif kind == 'received_text':
            raw = payload['raw_text'].encode()
            require(len(raw) == payload['raw_bytes'] and digest(raw) == payload['raw_sha256'], 'Unverified application bytes')
            received[row['source'], payload['raw_sha256']] += 1
        elif kind in ('predictor_cutoff', 'method_deadline', 'modeled_arrival', 'modeled_exit'):
            require(kind not in marks, 'Duplicate phase marker')
            marks[kind] = row
        elif kind in ('method_request', 'method_finalized'):
            bucket = requests if kind == 'method_request' else finals
            require(payload['arm'] not in bucket, 'Duplicate artificial method record')
            bucket[payload['arm']] = row
        elif kind == 'peer_closed':
            require(row['source'] not in closed and payload['code'] == 1000, 'Unexpected close event')
            closed[row['source']] = row
    require(sent == received and {source for source, _ in received} == set(SOURCES) == closed.keys(), 'Loopback send/receive or close counts differ')
    names = ('predictor_cutoff', 'method_deadline') if expected_case == 'method_timeout' else FIXTURE['PHASES']
    require(tuple(marks) == names and set(requests) == set(ARMS), 'Expected explicit fixture phases and requests')
    cutoff, deadline = (marks[key] for key in ('predictor_cutoff', 'method_deadline'))
    packet, lineage = FIXTURE['view_at'](frames, metadata, cutoff)
    pin = digest(encode(packet))
    require(all(row['payload']['predictor_sha256'] == pin and cutoff['clock'][AFTER] < row['clock'][BEFORE]
                for row in requests.values()), 'Pair did not use one frozen predictor packet')
    require(set(finals) <= requests.keys() and all(requests[arm]['clock'][AFTER] < row['clock'][BEFORE]
                and row['clock'][AFTER] < deadline['clock'][BEFORE]
                and row['payload']['predictor_sha256'] == pin
                and row['payload']['response_sha256'] == digest(encode({'arm': arm, 'predictor_sha256': pin, 'fixture_status': 'acknowledged'}))
                for arm, row in finals.items()), 'A mock commitment failed its real recorder clock or digest check')
    waited_update = any(max(row['sequence'] for row in requests.values()) < row['sequence'] < min(row['sequence'] for row in finals.values())
                        for row in frames if row['kind'] == 'received_text' and row['source'] == 'polymarket')
    require(waited_update and packet['btc_spot_finalized_1m'] is not None and lineage['source_application_records']['binance'] == 1,
            'No concurrent update through a frozen predictor window was observed')
    token = next(iter(metadata['roster']))
    require(packet['market'][token]['asks'][0][0] == '0.4', 'Post-cutoff market view leaked into the predictor')
    output = {'frames': len(frames), 'application_receipts': sum(received.values()), 'predictor_sha256': pin,
              'methods_finalized': sorted(finals), 'close_reasons': {k: row['payload']['reason'] for k, row in closed.items()},
              'phase_receipt_ns_since_cutoff': {key: row['clock'][BEFORE] - cutoff['clock'][BEFORE] for key, row in marks.items()}}
    if expected_case == 'method_timeout':
        timeout = [item for item in frames if item['kind'] == 'method_timeout']
        require(finals.keys() == {'kalman'} and len(timeout) == 1 and timeout[0]['payload']['arm'] == 'agent', 'Timeout became a commitment')
        wait_slip = deadline['clock'][BEFORE] - deadline['payload']['planned_monotonic_ns']
        require(wait_slip >= 0, 'Timeout fixture marked before the planned deadline')
        return output | {'arrival_display': None, 'exit_display': None, 'deadline_scheduler_lag_ns': wait_slip}
    require(finals.keys() == set(ARMS), 'Missing mock commitment on the successful data path')
    arrival, exit_mark = (marks[key] for key in ('modeled_arrival', 'modeled_exit'))
    entry_views = FIXTURE['view_at'](frames, metadata, arrival)
    exit_views = FIXTURE['view_at'](frames, metadata, exit_mark)
    require(entry_views[token]['asks'][0][0] == '0.55', 'Arrival did not receive the intervening update')
    if expected_case == 'market_disconnect':
        require(arrival['sequence'] < closed['polymarket']['sequence'] < exit_mark['sequence']
                and all(row['status'] == 'no_current_observation' for row in exit_views.values()),
                'Disconnected market was carried into exit')
    else:
        require(exit_views[token]['asks'][0][0] == '0.65', 'Exit did not reconstruct its own view')
    return output | {'arrival_display': entry_views, 'exit_display': exit_views}


def run(output, verify):
    prior = ROOT / 'polymarket_recording_through_exit_20261126/completion.json'
    basis = prior.read_bytes()
    require(digest(basis) == PRIORSHA and digest(CORE.read_bytes()) == json.loads(basis)['source_code_sha256'][str(CORE)],
            'Artificial recorder foundation changed')
    if verify:
        archived = json.loads((output / 'completion.json').read_bytes())
        require(archived['runner_sha256'] == digest(Path(__file__).read_bytes())
                and archived['recorder_foundation_sha256'] == PRIORSHA
                and all(digest((output / name).read_bytes()) == pin for name, pin in archived['files_sha256'].items()),
                'Loopback verification source or preserved journal changed')
        require({case: replay(output / f'{case}.jsonl', case) for case in CASES} == archived['cases'],
                'The saved transport cases do not replay')
        return archived
    require(not output.exists(), 'Output already exists')
    package = distribution('websockets')
    metadata = [item for item in package.files if item.name == 'METADATA' and item.parent.name.startswith('websockets-')]
    require(package.version == '15.0.1' and len(metadata) == 1 and digest(package.locate_file(metadata[0]).read_bytes()) == WS_METADATA,
            'Use the preserved local WebSocket implementation')
    with TemporaryDirectory(prefix='sw-loopback-transport-', dir=output.parent) as scratch:
        stage = Path(scratch) / output.name
        stage.mkdir()
        cases = {}
        for case in CASES:
            path = stage / f'{case}.jsonl'
            asyncio.run(run_case(case, path))
            cases[case] = replay(path, case)
        receipt = {'state': 'local_websocket_lifecycle_fixture_replayed', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'cases': cases, 'loopback_connections': 2 * len(cases), 'external_connections': 0,
                   'model_inference_calls': 0, 'formal_trial_started': False, 'orders_sent': 0,
                   'runner_sha256': digest(Path(__file__).read_bytes()), 'recorder_foundation_sha256': PRIORSHA,
                   'websockets_version': package.version, 'websockets_metadata_sha256': WS_METADATA,
                   'files_sha256': {path.name: digest(path.read_bytes()) for path in stage.iterdir()},
                   'limits': ['Loopback sockets carried artificial frames and manual mock commitments.',
                              'Measured host receipt brackets establish journal order in the fixture. No external network latency, venue coverage, or execution is measured.']}
        (stage / 'completion.json').write_bytes(encode(receipt))
        stage.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    result = run(args.output, args.verify)
    print(json.dumps({'state': result['state'], 'cases': sorted(result['cases']),
                      'loopback_connections': result['loopback_connections'], 'external_connections': result['external_connections']}, sort_keys=True))
