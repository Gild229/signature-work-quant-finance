import argparse
import asyncio
from copy import deepcopy
from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
REPLAY_PATH = HERE / '184_replay_polymarket_observed_common_input.py'
REPLAY = runpy.run_path(str(REPLAY_PATH))
CHECKER = REPLAY['CHECKER']
OBSERVER = runpy.run_path(str(CHECKER['OBSERVER']))
ROOT, digest, encode, require = (REPLAY[key] for key in ('ROOT', 'digest', 'encode', 'require'))
OUTPUT = ROOT / 'polymarket_recording_through_exit_20261126'
BEFORE = 'monotonic_before_wall_read_ns'
AFTER = 'monotonic_after_wall_read_ns'
PHASES = ('predictor_cutoff', 'method_deadline', 'modeled_arrival', 'modeled_exit')
ARMS = ('agent', 'kalman')


class Journal:
    def __init__(self, metadata, clock):
        self.frames = []
        self.metadata = metadata
        self.clock = clock
        self.write('host', 'started', metadata)

    def write(self, source, kind, payload=None):
        previous = self.frames[-1] if self.frames else None
        row = {'sequence': len(self.frames), 'source': source, 'kind': kind, 'clock': self.clock(), 'payload': payload,
               'previous_sha256': previous['sha256'] if previous else CHECKER['ZERO']}
        require(row['clock'][BEFORE] <= row['clock'][AFTER] and (previous is None or previous['clock'][AFTER] <= row['clock'][BEFORE]),
                'Local receipt clock bracket regressed')
        signed = CHECKER['signed'](row)
        self.frames.append(signed)
        return signed

    def receive(self, source, raw):
        if raw is None:
            self.write(source, 'peer_closed', 'fixture_end_of_stream')
        else:
            body = raw.encode()
            self.write(source, 'received_text', {'raw_text': raw, 'raw_sha256': digest(body), 'raw_bytes': len(body)})


async def read_source(source, receive, journal):
    while True:
        raw, recorded = await receive()
        journal.receive(source, raw)
        recorded.set()
        if raw is None:
            return


def view_at(frames, metadata, mark):
    boundary = mark['clock'][BEFORE]
    projected = CHECKER['projection'](frames)
    if mark['kind'] == 'predictor_cutoff':
        packet, lineage = REPLAY['build_packet'](OBSERVER, frames, projected, metadata, boundary)
        packet['schema'] = 'artificial_dual_source_predictor_fixture_v1'
        packet['scope'] = 'artificial_fixture_only'
        return packet, lineage
    _, market_prefix = REPLAY['prefix'](frames, projected, boundary)
    books, _, _ = REPLAY['market_block'](OBSERVER, market_prefix, metadata['roster'], boundary)
    return books


async def mock_method(arm, packet, release, started, finished, journal):
    raw = encode(packet)
    request = {'arm': arm, 'predictor_sha256': digest(raw), 'task': 'artificial_transcription_only'}
    journal.write('host', 'method_request', request)
    started.set()
    await release.wait()
    response = {'arm': arm, 'predictor_sha256': digest(raw), 'fixture_status': 'acknowledged'}
    journal.write('host', 'method_finalized', request | {'response_sha256': digest(encode(response))})
    finished.set()


def verify_session(frames):
    require(frames[0]['kind'] == 'started' and frames[-1]['kind'] == 'terminated', 'Missing closed fixture journal envelope')
    prior = CHECKER['ZERO']
    clock_end = 0
    for index, row in enumerate(frames):
        require(row == CHECKER['signed']({key: value for key, value in row.items() if key != 'sha256'})
                and row['previous_sha256'] == prior and row['sequence'] == index
                and clock_end <= row['clock'][BEFORE] <= row['clock'][AFTER], 'Clock, record order, or hash binding changed')
        prior = row['sha256']
        clock_end = row['clock'][AFTER]
        if row['kind'] == 'received_text':
            raw = row['payload']['raw_text'].encode()
            require(digest(raw) == row['payload']['raw_sha256'] and len(raw) == row['payload']['raw_bytes'], 'Recorded frame bytes differ')
    phase_rows = [row for row in frames if row['kind'] in PHASES]
    require(tuple(row['kind'] for row in phase_rows) == PHASES, 'Expected each fixed fixture marker once in order')
    boundaries = [row['clock'][BEFORE] for row in phase_rows]
    require(sorted(set(boundaries)) == boundaries, 'Fixture phase boundaries must increase strictly')
    marks = {row['kind']: row for row in phase_rows}
    metadata = frames[0]['payload']
    require(metadata['scope'] == 'artificial_fixture_only' and not metadata['formal_protocol_selected'], 'Unsupported session scope')
    for row in phase_rows:
        require(row['payload']['scheduled_receipt_boundary_ns'] == row['clock'][BEFORE], 'Applied boundary differs from the fixture schedule')
    prediction, lineage = view_at(frames, metadata, marks['predictor_cutoff'])
    packet_sha = digest(encode(prediction))
    requests = {row['payload']['arm']: row for row in frames if row['kind'] == 'method_request'}
    finals = {row['payload']['arm']: row for row in frames if row['kind'] == 'method_finalized'}
    require(len(requests) == len(finals) == 2 and set(requests) == set(finals) == set(ARMS)
            and sum(row['kind'] in {'method_request', 'method_finalized'} for row in frames) == 4, 'Duplicate or missing method evidence')
    methods = {}
    for arm in ARMS:
        start, end = requests[arm], finals[arm]
        require(start['payload']['predictor_sha256'] == end['payload']['predictor_sha256'] == packet_sha
                and marks['predictor_cutoff']['clock'][AFTER] < start['clock'][BEFORE] <= end['clock'][BEFORE]
                and start['sequence'] < end['sequence'], 'Method used a different prefix or invalid order')
        expected_response = {'arm': arm, 'predictor_sha256': packet_sha, 'fixture_status': 'acknowledged'}
        require(end['payload']['response_sha256'] == digest(encode(expected_response)), 'Fixture acknowledgement differs')
        methods[arm] = 'received_before_deadline' if end['clock'][AFTER] < marks['method_deadline']['clock'][BEFORE] else 'late'
    leg_views = {phase: view_at(frames, metadata, marks[phase]) for phase in ('modeled_arrival', 'modeled_exit')}
    return {'predictor': prediction, 'predictor_lineage': lineage, 'predictor_sha256': packet_sha, 'method_statuses': methods,
            'arrival_display': leg_views['modeled_arrival'], 'exit_display': leg_views['modeled_exit'],
            'both_fixture_methods_ready_for_arrival': all(status == 'received_before_deadline' for status in methods.values()),
            'phase_frame_index': {key: row['sequence'] for key, row in marks.items()},
            'phase_prefix_sha256': {key: digest(encode([frame for frame in frames if frame['clock'][AFTER] < row['clock'][BEFORE]]))
                                    for key, row in marks.items()}}


async def fixture(*, late=False, lost_market=False):
    old_frames, session, _, _ = CHECKER['artificial_fixture']()
    roster = session['roster']
    metadata = {key: session[key] for key in ('roster', 'heartbeat_seconds', 'planned_minute_end_ms', 'polymarket_endpoint')}
    metadata |= {'session_id': 'artificial-recording-through-exit', 'scope': 'artificial_fixture_only', 'formal_protocol_selected': False}
    now = 0

    def clock():
        ns = now * 1_000_000
        return {BEFORE: ns, AFTER: ns, 'host_wall_unix_ns': 1_800_000_000_000_000_000 + ns + (now % 7) * 1_000}

    journal = Journal(metadata, clock)
    queues = {source: asyncio.Queue() for source in ('polymarket', 'binance')}

    async def ingest(source, at, raw):
        nonlocal now
        now = at
        recorded = asyncio.Event()
        await queues[source].put((raw, recorded))
        await recorded.wait()

    def mark(kind, at):
        nonlocal now
        now = at
        return journal.write('host', kind, {'scheduled_receipt_boundary_ns': at * 1_000_000})

    def books(price, stamp):
        return encode([{'asset_id': asset, 'market': condition, 'event_type': 'book', 'timestamp': str(stamp),
                        'bids': [{'price': '0.20', 'size': '4'}], 'asks': [{'price': price, 'size': '5'}]}
                       for asset, condition in roster.items()]).decode().strip()

    started, release, finished = ({arm: asyncio.Event() for arm in ARMS} for _ in range(3))
    async with asyncio.TaskGroup() as tasks:
        for name, channel in queues.items():
            tasks.create_task(read_source(name, channel.get, journal))
        journal.write('polymarket', 'subscribed', sorted(roster))
        await ingest('polymarket', 20, books('0.40', 100_000))
        await ingest('binance', 30, old_frames[7]['payload']['raw_text'])
        await ingest('polymarket', 50, books('0.45', 110_000))
        cutoff = mark('predictor_cutoff', 50)
        packet, _ = view_at(journal.frames, metadata, cutoff)
        now = 60
        for arm in ARMS:
            tasks.create_task(mock_method(arm, packet, release[arm], started[arm], finished[arm], journal))
        await asyncio.gather(*(event.wait() for event in started.values()))
        await ingest('polymarket', 70, books('0.55', 121_000))
        journal.write('polymarket', 'ping_sent')
        await ingest('polymarket', 72, 'PONG')
        await ingest('binance', 74, old_frames[7]['payload']['raw_text'])
        require(all(not event.is_set() for event in finished.values()), 'Mailbox feed was not interleaved with outstanding methods')
        now = 80
        release['kalman'].set()
        await finished['kalman'].wait()
        if not late:
            now = 90
            release['agent'].set()
            await finished['agent'].wait()
        mark('method_deadline', 100)
        if late:
            now = 101
            release['agent'].set()
            await finished['agent'].wait()
        mark('modeled_arrival', 110)
        if lost_market:
            await ingest('polymarket', 130, None)
        else:
            await ingest('polymarket', 130, books('0.65', 122_000))
        mark('modeled_exit', 150)
        if not lost_market:
            await ingest('polymarket', 160, books('0.75', 123_000))
            await ingest('polymarket', 170, None)
        await ingest('binance', 171, None)
        now = 180
        journal.write('host', 'terminated', 'artificial_session_finished')
    return journal.frames, verify_session(journal.frames)


def derive():
    frames, complete = asyncio.run(fixture())
    late_frames, missed = asyncio.run(fixture(late=True))
    lost_frames, disconnected = asyncio.run(fixture(lost_market=True))
    token = next(iter(complete['predictor']['market']))
    phase = complete['phase_frame_index']
    broken = deepcopy(frames)
    broken[phase['predictor_cutoff'] - 1]['payload']['raw_text'] += ' '
    rejected = False
    try:
        verify_session(broken)
    except ValueError as error:
        rejected = str(error) == 'Clock, record order, or hash binding changed'
    checks = {
        'receipt_tied_with_prediction_boundary_is_excluded': complete['predictor']['market'][token]['asks'][0][0] == '0.40',
        'post_prediction_update_enters_arrival_while_both_methods_waited': complete['arrival_display'][token]['asks'][0][0] == '0.55',
        'same_binance_minute_received_after_cutoff_is_excluded': complete['predictor']['btc_spot_finalized_1m'] is not None
            and complete['predictor_lineage']['source_application_records']['binance'] == 1,
        'exit_uses_its_own_prefix_and_excludes_later_frame': complete['exit_display'][token]['asks'][0][0] == '0.65',
        'both_requests_bind_identical_prediction': complete['both_fixture_methods_ready_for_arrival'],
        'late_response_preserved_and_does_not_move_arrival': missed['method_statuses']['agent'] == 'late'
            and not missed['both_fixture_methods_ready_for_arrival']
            and missed['arrival_display'] == complete['arrival_display'],
        'disconnect_only_removes_subsequent_market_view': disconnected['arrival_display'] == complete['arrival_display']
            and disconnected['exit_display'][token]['status'] == 'no_current_observation',
        'different_wall_offsets_do_not_change_monotonic_prefix': len({row['clock']['host_wall_unix_ns'] - row['clock'][BEFORE] for row in frames}) > 1,
        'heartbeat_and_both_sources_remain_in_combined_journal': any(row['kind'] == 'ping_sent' for row in frames)
            and {row['source'] for row in frames[phase['predictor_cutoff'] + 1:] if row['kind'] == 'received_text'} == {'binance', 'polymarket'},
        'tampered_frame_is_rejected': rejected,
    }
    require(all(checks.values()), f'Lifecycle fixture failed: {[key for key, value in checks.items() if not value]}')
    journals = {'combined_fixture_journal.jsonl': frames, 'late_fixture_journal.jsonl': late_frames,
                'disconnect_fixture_journal.jsonl': lost_frames}
    files = {name: b''.join(encode(row) for row in rows) for name, rows in journals.items()}
    files['fixture_phase_views.json'] = encode({'complete': complete, 'missed_deadline': missed, 'disconnected': disconnected})
    return checks, files


def run(output, verify):
    checks, files = derive()
    status = {'state': 'artificial_dual_source_capture_preserved_through_exit', 'checks': checks,
              'source_code_sha256': {str(path): digest(path.read_bytes()) for path in (Path(__file__), REPLAY_PATH,
                                     REPLAY['CHECKER_PATH'], Path(CHECKER['OBSERVER']), Path(OBSERVER['BOOK_REPLAY']))},
              'files_sha256': {name: digest(raw) for name, raw in files.items()}, 'live_feed_connections': 0,
              'model_inference_calls': 0, 'orders_sent': 0, 'formal_prospective_trials_started': 0, 'formal_protocol_selected': False,
              'limits': ['The streams, model acknowledgements, clocks and phase times are artificial.',
                         'Local monotonic replay tests do not prove synchronized venue clocks, exchange coverage, effective fees or actual fills.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require(all((output / name).read_bytes() == raw for name, raw in files.items())
                and saved == status | {'recorded_at_utc': saved['recorded_at_utc']}, 'Saved lifecycle fixture does not reproduce')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-capture-through-exit-', dir=output.parent) as scratch:
        stage = Path(scratch) / output.name
        stage.mkdir()
        receipt = status | {'recorded_at_utc': datetime.now(UTC).isoformat()}
        for name, raw in (files | {'completion.json': encode(receipt)}).items():
            (stage / name).write_bytes(raw)
        stage.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    result = run(args.output, args.verify)
    print(json.dumps({'state': result['state'], 'checks': result['checks'], 'live_feed_connections': result['live_feed_connections']}, indent=2))
