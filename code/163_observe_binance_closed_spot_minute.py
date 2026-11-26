import argparse
import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import distribution
import json
from pathlib import Path
import runpy
import ssl
from tempfile import TemporaryDirectory
import time
from uuid import uuid4


HERE = Path(__file__).resolve().parent
PROFILE_PATH = HERE / '162_rehearse_polymarket_common_spot_availability.py'
PROFILE = runpy.run_path(str(PROFILE_PATH))
ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
OUTPUT = ROOT / 'binance_public_closed_minute_transport_20261126'
PREVIOUS = ROOT / 'polymarket_public_book_observer_remote_transport_check_20261126/completion.json'
ENDPOINT = 'wss://data-stream.binance.vision:443/ws/btcusdt@kline_1m'
AUTHORITY = 'https://developers.binance.com/en/docs/products/spot/faqs/market_data_only'
MILLISECOND = 1_000_000
MINUTE_MS = 60_000
RECEIVE_LIMIT_SECONDS = 75
FRAME_LIMIT = 64
FRAME_BYTES = 1024


def require(holds, message):
    if not holds:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def clock_sample():
    before = time.monotonic_ns()
    wall = time.time_ns()
    after = time.monotonic_ns()
    return {'host_wall_unix_ns': wall, 'monotonic_before_wall_read_ns': before, 'monotonic_after_wall_read_ns': after}


def expected_close_boundary(clock):
    return ((clock['host_wall_unix_ns'] // MILLISECOND) // MINUTE_MS + 1) * MINUTE_MS


def parse_native(raw):
    payload = json.loads(raw, object_pairs_hook=PROFILE['BRIDGE']['ACTION']['unique_dict'])
    if isinstance(payload, dict) and payload.get('e') == 'serverShutdown':
        return 'server_shutdown', None
    return 'kline', PROFILE['parse_kline'](payload)


def fixture_checks():
    options = ((False, 'provisional_frame'), (True, 'closed_frame'))
    for value, name in options:
        event, result = parse_native(PROFILE['fixture_kline'](value))
        require(event == 'kline' and result['native_final_flag'] is value and result['nominal_end_exclusive_ms'] - result['open_ms'] == MINUTE_MS,
                f'Malformed artificial trial: {name}')
    require(parse_native(b'{"e":"serverShutdown"}')[0] == 'server_shutdown', 'Shutdown event was misclassified')
    return ['provisional_frame', 'closed_frame', 'notice_without_retry']


def validate_runtime():
    previous_bytes = PREVIOUS.read_bytes()
    previous = json.loads(previous_bytes)
    dependency = previous['dependency']
    metadata = distribution('websockets')
    files = [item for item in metadata.files if item.name == 'METADATA' and item.parent.name.startswith('websockets-')]
    require(len(files) == 1 and metadata.version == dependency['version'], 'Project WebSocket runtime identity changed')
    metadata_hash = digest(metadata.locate_file(files[0]).read_bytes())
    require(metadata_hash == dependency['metadata_sha256'], 'Unexpected WebSocket distribution metadata')
    ca_file = Path(previous['tls']['ca_file'])
    ca_hash = digest(ca_file.read_bytes())
    require(ca_hash == previous['tls']['ca_file_sha256'], 'Expected prior verified system certificate bundle')
    context = ssl.create_default_context(cafile=str(ca_file))
    require(context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED, 'Require TLS peer verification')
    return context, {'websockets_version': metadata.version, 'websockets_metadata_sha256': metadata_hash,
                     'local_ca_sha256': ca_hash, 'prior_transport_receipt_sha256': digest(previous_bytes)}


async def collect(tls, state, frames):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

    class DirectConnection(connect):
        def process_redirect(self, error):
            return error

    state['requested_at_local_clock'] = clock_sample()
    try:
        async with DirectConnection(ENDPOINT, ssl=tls, proxy=None, open_timeout=10, close_timeout=2,
                                    ping_interval=None, max_size=FRAME_BYTES) as connection:
            state['connected_clock'] = clock_sample()
            transport_tls = connection.transport.get_extra_info('ssl_object')
            certificate = transport_tls.getpeercert(binary_form=True)
            state['tls'] = {'negotiated_version': transport_tls.version(), 'peer_certificate_sha256': digest(certificate),
                            'hostname_verified_by_tls_context': tls.check_hostname}
            cutoff = expected_close_boundary(state['connected_clock'])
            state['planned_minute_end_ms'] = cutoff
            async with asyncio.timeout(RECEIVE_LIMIT_SECONDS):
                for sequence in range(FRAME_LIMIT):
                    frame = await connection.recv()
                    actual_receipt = clock_sample()
                    raw = frame.encode('utf-8') if isinstance(frame, str) else frame
                    stamp = {'sequence': sequence, 'application_receipt_clock': actual_receipt,
                             'raw_frame_sha256': digest(raw), 'frame_bytes': len(raw)}
                    frames.append(stamp)
                    try:
                        kind, parsed = parse_native(raw)
                    except (ValueError, KeyError, TypeError) as error:
                        return 'native_feed_unexpected_payload', type(error).__name__
                    stamp['message_kind'] = kind
                    if parsed is None:
                        return 'native_server_shutdown', None
                    stamp.update({key: parsed[key] for key in ('open_ms', 'native_close_ms', 'nominal_end_exclusive_ms',
                                                             'venue_event_ms', 'native_final_flag')})
                    if parsed['native_final_flag'] and parsed['nominal_end_exclusive_ms'] == cutoff:
                        stamp['raw_closed_frame_utf8'] = raw.decode('utf-8')
                        return 'planned_native_closed_minute_received', None
                return 'bounded_frame_limit_without_expected_close', None
    except InvalidStatus as error:
        return 'initial_tls_websocket_handshake_rejected', error.response.status_code
    except ConnectionClosed as error:
        return 'peer_closed_without_expected_minute', error.rcvd.code if error.rcvd is not None else None
    except TimeoutError:
        return 'bounded_attempt_timeout', None
    except (OSError, WebSocketException) as error:
        return 'single_transport_attempt_failed', type(error).__name__
    finally:
        state['terminated_clock'] = clock_sample()


def verify_application_order(frames):
    for previous, current in zip(frames, frames[1:]):
        before = previous['application_receipt_clock']['monotonic_after_wall_read_ns']
        after = current['application_receipt_clock']['monotonic_before_wall_read_ns']
        require(before <= after, 'Observed process receive order cannot be reconciled')
    for frame in frames:
        clocks = frame['application_receipt_clock']
        require(clocks['monotonic_before_wall_read_ns'] <= clocks['monotonic_after_wall_read_ns'], 'Invalid clock sampling sandwich')


def run(output):
    checks = fixture_checks()
    tls, runtime = validate_runtime()
    output.mkdir(parents=False, exist_ok=False)
    state = {'session_id': str(uuid4()), 'endpoint': ENDPOINT, 'scope': 'read-only transport feasibility check'
             }
    frames = []
    terminal, failure = asyncio.run(collect(tls, state, frames))
    verify_application_order(frames)
    final = next((frame for frame in frames if 'raw_closed_frame_utf8' in frame), None)
    if final is not None:
        require(digest(final['raw_closed_frame_utf8'].encode()) == final['raw_frame_sha256'], 'Final raw-frame identity mismatch')
        local_clock = final['application_receipt_clock']['host_wall_unix_ns']
        end_ms = final['nominal_end_exclusive_ms']
        final_timing = {'open_ms': final['open_ms'], 'nominal_end_exclusive_ms': end_ms, 'venue_event_ms': final['venue_event_ms'],
                        'host_application_receive_unix_ns': local_clock, 'venue_event_minus_nominal_end_ms': final['venue_event_ms'] - end_ms,
                        'host_wall_receive_minus_nominal_end_ns': local_clock - end_ms * MILLISECOND,
                        'host_wall_receive_minus_venue_event_ns': local_clock - final['venue_event_ms'] * MILLISECOND}
    else:
        final_timing = None
    with TemporaryDirectory(prefix='sw-binance-spot-check-', dir=output.parent) as scratch:
        folder = Path(scratch)
        file = 'timing_and_receipt_by_message.json'
        raw_log = encoded({'session': state, 'frames': frames})
        (folder / file).write_bytes(raw_log)
        summary = {'state': terminal, 'failure_detail': failure, 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'scope': 'Binance spot transport preflight only, excluded from evaluation', 'official_public_endpoint_source': AUTHORITY,
                   'venue_schema_source': PROFILE['VENUE_KLINE_DOC'], 'endpoint': ENDPOINT,
                   'runtime': runtime, 'connection_attempts': 1, 'reconnects': 0,
                   'max_receive_seconds': RECEIVE_LIMIT_SECONDS, 'accepted_application_message_count': len(frames),
                   'expected_native_final_rows_observed': int(final is not None), 'selected_frame_timing': final_timing,
                   'closed_raw_frame_kept_locally': final is not None, 'other_raw_frames_retained': 0,
                   'independent_utc_clock_calibration_verified': False, 'one_way_latency_verified': False,
                   'retained_historical_information_availability_verified': False,
                   'research_predictions_or_portfolio_runs': 0, 'formal_prospective_trials_started': 0,
                   'orders_sent': 0, 'model_calls': 0, 'settlement_outcomes_read': False,
                   'artificial_parser_checks': checks, 'files_sha256': {file: digest(raw_log)},
                   'runner_sha256': digest(Path(__file__).read_bytes()), 'schema_parser_sha256': digest(PROFILE_PATH.read_bytes()),
                   'limits': ['Clock differences are computed from uncalibrated local wall time and venue-provided event time.',
                              'One observed transport point gives no guarantee of delivery, complete collection, historical availability or rights to redistribute the live stream.']}
        (folder / 'completion.json').write_bytes(encoded(summary))
        for path in folder.iterdir():
            path.rename(output / path.name)
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    if args.run:
        result = run(args.output)
        print(result['state'], result['accepted_application_message_count'], result['expected_native_final_rows_observed'])
    else:
        print(json.dumps({'artificial_parser_checks': fixture_checks(), 'network_requests': 0}))


if __name__ == '__main__':
    main()
