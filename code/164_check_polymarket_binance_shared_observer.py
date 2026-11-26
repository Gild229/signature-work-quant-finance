import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from uuid import uuid4


HERE = Path(__file__).resolve().parent
SPOT_PATH = HERE / '163_observe_binance_closed_spot_minute.py'
MARKET_PATH = HERE / '121_record_polymarket_public_book_observations.py'
SPOT = runpy.run_path(str(SPOT_PATH))
MARKET = runpy.run_path(str(MARKET_PATH))
ROOT = SPOT['ROOT']
OUTPUT = ROOT / 'polymarket_binance_shared_observer_transport_20261126'
SAMPLE = ROOT / 'polymarket_public_rest_execution_terms_sample_20261126'
ENDPOINT_SOURCE = 'https://docs.polymarket.com/market-data/realtime-data#market-stream'
WALL_LIMIT = 75
FRAME_LIMIT = 192


def require(holds, message):
    if not holds:
        raise ValueError(message)


def digest(body):
    return SPOT['digest'](body)


def encoded(value):
    return SPOT['encoded'](value)


def sample_roster():
    receipt_raw = (SAMPLE / 'completion.json').read_bytes()
    leaf = 'documented_sample_roster.json'
    sample = (SAMPLE / leaf).read_bytes()
    require(json.loads(receipt_raw)['files_sha256'][leaf] == digest(sample), 'The documented sample roster changed')
    payload = json.loads(sample)
    roster = {payload[side]: payload['condition_id'] for side in ('yes', 'no')}
    require(len(roster) == 2, 'Expected the two documented outcome identifiers')
    MARKET['validate_roster'](roster)
    prior = ROOT / 'polymarket_public_book_observer_remote_transport_check_20261126'
    prior_receipt = (prior / 'completion.json').read_bytes()
    checked = (prior / 'identity_preflight.json').read_bytes()
    preflight = json.loads(checked)
    require(json.loads(prior_receipt)['files_sha256']['identity_preflight.json'] == digest(checked)
            and preflight['sample_condition_id'] == payload['condition_id'] and preflight['example_overlap_found'] is False,
            'The preverified nonresearch condition does not match the current sample roster')
    return roster, {str(SAMPLE / leaf): digest(sample), str(SAMPLE / 'completion.json'): digest(receipt_raw),
                    str(prior / 'completion.json'): digest(prior_receipt), str(prior / 'identity_preflight.json'): digest(checked)}


def native_points(body, roster):
    if body == b'PONG':
        return ['application_pong'], []
    decoded = json.loads(body, object_pairs_hook=SPOT['PROFILE']['BRIDGE']['ACTION']['unique_dict'])
    entries = decoded if isinstance(decoded, list) else [decoded]
    points, types = [], []
    for row in entries:
        kind = row.get('event_type', 'unspecified')
        types.append(kind)
        asset = row.get('asset_id')
        if kind != 'book' or asset not in roster or row.get('market') != roster[asset]:
            continue
        _, venue_ms, levels, _ = MARKET['book_updates'](row, roster)
        sides = levels[asset]
        require(all(price.is_finite() and size.is_finite() and 0 < price < 1 and size > 0 for _, price, size in sides),
                'Unexpected native snapshot level')
        bids = [price for side, price, _ in sides if side == 'bids']
        asks = [price for side, price, _ in sides if side == 'asks']
        if not bids or not asks or max(bids) >= min(asks):
            continue
        points.append({'asset_id': asset, 'native_timestamp_ms': venue_ms, 'bids': len(bids), 'asks': len(asks),
                       'direct_snapshot': row})
    return types, points


def ensure_handoff(state, roster):
    if not state['spot'] or state['native_books'].keys() != roster.keys():
        return False
    marker = SPOT['clock_sample']()
    bound = marker['monotonic_before_wall_read_ns']
    sources = [state['spot'], *[book['transport_receipt'] for book in state['native_books'].values()]]
    require(all(item['receive_clock']['monotonic_after_wall_read_ns'] < bound for item in sources),
            'A selected frame is not known before the host handoff marker')
    state['transport_handoff'] = {'marker': marker, 'spot_raw_frame_sha256': state['spot']['sha256'],
        'market_raw_frame_sha256_by_asset': {asset: item['transport_receipt']['sha256'] for asset, item in state['native_books'].items()},
        'scope': 'as-received source points for the excluded official example; no executable book inferred'}
    return True


async def source_reader(source, websocket, state, roster, planned_minute):
    for _ in range(FRAME_LIMIT):
        data = await websocket.recv()
        when = SPOT['clock_sample']()
        if state.get('transport_handoff') is not None:
            return 'other_reader_recorded_handoff'
        raw = data.encode() if isinstance(data, str) else data
        item = {'source': source, 'receive_clock': when, 'sha256': digest(raw), 'bytes': len(raw),
                'sequence': len(state['transport_frames'])}
        state['transport_frames'].append(item)
        if source == 'binance':
            kind, payload = SPOT['parse_native'](raw)
            item['kind'] = kind
            if payload is None:
                return 'binance_shutdown_notice'
            item['native_final_flag'] = payload['native_final_flag']
            item['native_open_ms'] = payload['open_ms']
            if payload['native_final_flag'] and payload['nominal_end_exclusive_ms'] == planned_minute:
                state['spot'] = {**item, 'actual_closed_frame_utf8': raw.decode()}
        else:
            types, points = native_points(raw, roster)
            item['message_types'] = types
            for point in points:
                state['native_books'][point['asset_id']] = {**point, 'transport_receipt': dict(item),
                                                           'source_frame_utf8': raw.decode()}
        if ensure_handoff(state, roster):
            return 'both_sources_received_before_same_process_marker'
    return f'{source}_frame_cap'


async def heartbeat(market, state):
    for _ in range(8):
        await asyncio.sleep(10)
        await market.send('PING')
        state['market_pings'].append(SPOT['clock_sample']())
    return 'application_heartbeat_budget_elapsed'


async def observe(roster, state, tls):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

    class DirectConnection(connect):
        def process_redirect(self, error):
            return error

    def settings(source, url):
        state['connection_attempts'][source] += 1
        return DirectConnection(url, ssl=tls, proxy=None, open_timeout=10, close_timeout=2, ping_interval=None, max_size=65_536)

    def connection_receipt(socket):
        peer = socket.transport.get_extra_info('ssl_object')
        return {'clock': SPOT['clock_sample'](), 'tls_version': peer.version(),
                'peer_certificate_sha256': digest(peer.getpeercert(binary_form=True))}

    try:
        async with settings('polymarket', MARKET['ENDPOINT']) as market:
            state['connected']['polymarket'] = connection_receipt(market)
            async with settings('binance', SPOT['ENDPOINT']) as spot:
                state['connected']['binance'] = connection_receipt(spot)
                state['planned_minute_end_ms'] = SPOT['expected_close_boundary'](SPOT['clock_sample']())
                await market.send(encoded({'assets_ids': sorted(roster), 'type': 'market'}).decode().strip())
                tasks = [asyncio.create_task(source_reader('polymarket', market, state, roster, state['planned_minute_end_ms'])),
                         asyncio.create_task(source_reader('binance', spot, state, roster, state['planned_minute_end_ms'])),
                         asyncio.create_task(heartbeat(market, state))]
                try:
                    done, _ = await asyncio.wait(tasks, timeout=WALL_LIMIT, return_when=asyncio.FIRST_COMPLETED)
                    terminals = [task.result() for task in tasks if task in done]
                    if state.get('transport_handoff') is not None:
                        return 'bounded_dual_source_host_handoff_observed', None
                    return 'incomplete_transport_window', terminals
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    except InvalidStatus as error:
        return 'public_handshake_rejected', error.response.status_code
    except ConnectionClosed as error:
        return 'peer_ended_transport', error.rcvd.code if error.rcvd is not None else None
    except (OSError, TimeoutError, WebSocketException, ValueError, KeyError, TypeError, ArithmeticError) as error:
        return 'bounded_transport_or_schema_failure', type(error).__name__
    finally:
        state['ended_at_local_clock'] = SPOT['clock_sample']()


def run(output):
    tls, runtime = SPOT['validate_runtime']()
    roster, bindings = sample_roster()
    output.mkdir(exist_ok=False)
    state = {'probe_id': str(uuid4()), 'scope': 'nonresearch official sample only', 'declared_example_roster': roster,
             'connection_attempts': {'polymarket': 0, 'binance': 0}, 'connected': {}, 'native_books': {}, 'spot': None,
             'market_pings': [], 'transport_frames': []}
    status, failure = asyncio.run(observe(roster, state, tls))
    with TemporaryDirectory(prefix='sw-joint-market-clock-', dir=output.parent) as scratch:
        stage = Path(scratch)
        record = encoded(state)
        (stage / 'same_process_transport_evidence.json').write_bytes(record)
        handoff = state.get('transport_handoff')
        receipt = {'state': status, 'failure_detail': failure, 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'both_connected': set(state['connected']) == {'polymarket', 'binance'}, 'source_paths_sha256': bindings,
                   'application_clock_handoff_observed': handoff is not None,
                   'polymarket_example_assets_with_native_two_sided_snapshots': len(state['native_books']),
                   'binance_planned_native_closed_minutes': int(state['spot'] is not None), 'reconnects': 0,
                   'connection_attempts_by_source': state['connection_attempts'], 'runtime': runtime,
                   'market_application_pongs': sum('application_pong' in row.get('message_types', []) for row in state['transport_frames']),
                   'polymarket_public_source': ENDPOINT_SOURCE, 'binance_public_source': SPOT['AUTHORITY'],
                   'sample_excluded_from_evaluation': True, 'research_contracts_subscribed': 0,
                   'formal_prospective_trials_started': 0, 'independent_utc_alignment_verified': False,
                   'feed_continuity_verified': False, 'fee_and_minimum_terms_verified': False,
                   'brokerage_orders_sent': 0, 'model_calls': 0, 'returns_calculated': 0,
                   'files_sha256': {'same_process_transport_evidence.json': digest(record)},
                   'runner_sha256': digest(Path(__file__).read_bytes()), 'parser_sha256': {
                       str(path): digest(path.read_bytes()) for path in (SPOT_PATH, MARKET_PATH)},
                   'limits': 'These are direct independently timed observations on one application monotonic clock. Quotes may have changed after the selected snapshots. No data have been assigned to an evaluation split.'}
        (stage / 'completion.json').write_bytes(encoded(receipt))
        for path in stage.iterdir():
            path.rename(output / path.name)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    if args.run:
        receipt = run(args.output)
        print(receipt['state'], receipt['polymarket_example_assets_with_native_two_sided_snapshots'], receipt['binance_planned_native_closed_minutes'])
    else:
        roster, _ = sample_roster()
        require(native_points(b'PONG', roster) == (['application_pong'], []), 'Heartbeat fixture failed')
        print(json.dumps({'bound_nonresearch_example_assets': len(roster), 'network_requests': 0}))


if __name__ == '__main__':
    main()
