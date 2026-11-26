import argparse
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
EARLIER_CODE = HERE / '182_verify_polymarket_development_reproduction.py'
BASE = runpy.run_path(str(EARLIER_CODE))
PROJECT, EVIDENCE, digest, compact, require = (BASE[key] for key in ('PROJECT', 'EVIDENCE', 'digest', 'compact', 'require'))
PINS = {
    'earlier_reproduction': ('development_reproduction', '8d95deb4f311010df54c60f4612635319ceb62ba79d92e081c64131631be1dc2'),
    'order': ('probability_threshold_order', '2b16f9c152911aca81da200ea4c1c12099cded6de2f750e71d2437ecf4c4287a'),
    'observer': ('observed_common_input', '0d075a19d1b394b1cb699fb185b9d6f8b47d117968f61c6233a74270f117a702'),
    'capacity': ('action_serialization_capacity', '079efb0b0ee4e7554d7ac75c56758a1136a9db039a7bba0c5425b8375ce26979'),
    'short_api': ('indexed_action_api', 'b839302e1d24e5d8b2b9bf111c3f59ff1d178b69ed18fd0e71d472c2abcfdb25'),
    'long_api': ('full_context_action_runtime', '63cc1fc263a9adbf4bb793154eecbefefc686e34e7fb749e9c7519126ab6cc2a'),
    'round_trip': ('committed_round_trip', '1f964b534b1bd43ed17bfe62d925f93e21d79ded7e717b56d664ebd85c83674f'),
}


def load_inputs():
    receipts, folders, allowed = {}, {}, {}
    for key, (leaf, pin) in PINS.items():
        folder = EVIDENCE / f'polymarket_{leaf}_20261126'
        completion = folder / 'completion.json'
        raw = completion.read_bytes()
        require(BASE['raw_digest'](raw) == pin, f'Archived receipt has changed: {key}')
        document = json.loads(raw)
        folders[key], receipts[key], allowed[completion] = folder, document, pin
        for field in ('files_sha256', 'source_files_sha256', 'source_code_sha256'):
            for filename, expected in document.get(field, {}).items():
                path = Path(filename)
                require(path.is_absolute() or field == 'files_sha256', f'Unresolved source path: {filename}')
                path = (folder / path).resolve()
                require(allowed.setdefault(path, expected) == expected, f'Conflicting source digests: {filename}')
    require(digest(EARLIER_CODE) == receipts['earlier_reproduction']['runner_sha256'], 'Earlier offline guard code changed')
    model_extensions = BASE['NATIVE_MODEL_EXTENSIONS']
    replay_files = {path: pin for path, pin in allowed.items() if path.suffix not in model_extensions and not path.name.endswith('.tar.gz')}
    return receipts, folders, replay_files


def deny_subprocess(event, _arguments):
    if event == 'subprocess.Popen':
        raise PermissionError('Recent evidence replay does not start subprocesses')


def utc(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() == timedelta(0), 'Transport timestamp must be explicit UTC')
    return stamp


def transport_checks(request, reply, trace, *, long=False):
    response_key = 'raw_response_sha256' if long else 'response_sha256'
    duration_key = 'measured_round_trip_ns' if long else 'local_round_trip_ns'
    elapsed = trace[duration_key]
    require(trace['http_status'] == 200 and type(elapsed) is int and elapsed > 0 and 0 < len(reply) <= 65536,
            'Stored request did not complete within the fixture response constraints')
    require(trace['request_sha256'] == BASE['raw_digest'](request) and trace[response_key] == BASE['raw_digest'](reply),
            'Transport bytes disagree with the recorded wire digests')
    start, end = (utc(trace[name]) for name in ('request_at_utc', 'received_at_utc'))
    require(start < end, 'Transport receive time must follow its request')
    delta = end - start
    wall_ns = (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000
    return {'saved_monotonic_duration_ns': elapsed, 'wall_duration_ns': wall_ns,
            'wall_minus_saved_monotonic_ns': wall_ns - elapsed}


def check_long_transport(request, reply, start, trace, receipt, timeout):
    require(trace == receipt['transport'] and start == {'request_at_utc': trace['request_at_utc'],
                                                        'request_sha256': trace['request_sha256'],
                                                        'timeout_seconds': timeout},
            'Long-request start, transport and completion disagree')
    return transport_checks(request, reply, trace, long=True)


def rejects(check, reason, *args, **kwargs):
    try:
        check(*args, **kwargs)
    except ValueError as error:
        require(str(error) == reason, f'Unexpected negative transport result: {error}')
        return True
    raise AssertionError(f'Expected transport rejection: {reason}')


def replay(scratch, destination, receipts, folders, allowed):
    sys.addaudithook(deny_subprocess)
    seen = BASE['restrict'](scratch, destination, allowed, None)
    load = BASE['script']
    order = load('183_audit_polymarket_probability_threshold_order.py', receipts['order']['runner_sha256'])['run'](
        PROJECT, folders['order'], True)
    observer = load('184_replay_polymarket_observed_common_input.py', receipts['observer']['runner_sha256'])['run'](
        folders['observer'], True)
    capacity = load('185_measure_polymarket_action_serialization_capacity.py', receipts['capacity']['runner_sha256'])['verify'](
        folders['capacity'])
    short = load('186_check_polymarket_indexed_action_api.py', receipts['short_api']['runner_sha256'])['verify'](folders['short_api'])
    long_code = load('187_rehearse_polymarket_full_context_action_runtime.py', receipts['long_api']['runner_sha256'])
    long = long_code['verify'](folders['long_api'])
    sale_copy = scratch / 'sale'
    sale_copy.mkdir()
    for leaf in ('completion.json', *receipts['round_trip']['files_sha256']):
        path = folders['round_trip'] / leaf
        raw = path.read_bytes()
        require(BASE['raw_digest'](raw) == allowed[path], f'Archived fixture changed: {leaf}')
        (sale_copy / leaf).write_bytes(raw)
    sale_name = '188_rehearse_polymarket_committed_round_trip.py'
    sale = load(sale_name, receipts['round_trip']['source_code_sha256'][str(HERE / sale_name)])['run'](sale_copy, True)

    short_dir = folders['short_api']
    short_traces = {name: transport_checks((short_dir / f'{name}_request.json').read_bytes(),
                                           (short_dir / f'{name}_response.json').read_bytes(),
                                           json.loads((short_dir / f'{name}_transport.json').read_bytes()))
                    for name in short['responses']}
    long_dir = folders['long_api']
    request, reply = ((long_dir / f'{leaf}.json').read_bytes() for leaf in ('request', 'response'))
    start, trace = (json.loads((long_dir / f'{leaf}.json').read_bytes()) for leaf in ('started', 'transport'))
    timeout = long_code['TIMEOUT']
    long_trace = check_long_transport(request, reply, start, trace, long, timeout)
    raw_timing = json.loads(reply, parse_float=Decimal)['timings']
    usage = long['validation']['actual_usage']
    require(raw_timing['prompt_n'] == usage['prompt_tokens'] and raw_timing['predicted_n'] == usage['completion_tokens']
            and raw_timing['cache_n'] == usage['prompt_tokens_details']['cached_tokens'] == 0,
            'Long-request runtime and usage counts disagree')
    server_timing = {key: str(raw_timing[key]) for key in ('prompt_ms', 'predicted_ms')}
    negative_checks = {
        'changed_request_digest_rejected': rejects(transport_checks, 'Transport bytes disagree with the recorded wire digests',
                                                    request, reply, trace | {'request_sha256': '0' * 64}, long=True),
        'changed_raw_response_rejected': rejects(transport_checks, 'Transport bytes disagree with the recorded wire digests',
                                                 request, reply + b' ', trace, long=True),
        'reversed_receive_time_rejected': rejects(transport_checks, 'Transport receive time must follow its request',
                                                 request, reply, trace | {'received_at_utc': '2000-01-01T00:00:00+00:00'}, long=True),
        'mismatched_start_record_rejected': rejects(check_long_transport, 'Long-request start, transport and completion disagree',
                                                    request, reply, start | {'timeout_seconds': timeout + 1}, trace, long, timeout),
        'changed_completion_duration_rejected': rejects(check_long_transport, 'Long-request start, transport and completion disagree',
                                                        request, reply, start, trace,
                                                        long | {'transport': trace | {'measured_round_trip_ns': 1}}, timeout),
    }

    rechecked_pins = sorted(seen.intersection(allowed))
    for path in rechecked_pins:
        require(digest(path) == allowed[path], f'Pinned input changed during replay: {path.name}')
    require(observer['sample_excluded_from_evaluation'] and observer['formal_input_admissions'] == 0
            and not capacity['action_serialization_adopted'] and not short['format_adopted'] and not sale['formal_protocol_selected'],
            'Evidence scope no longer matches the development-only handoff')
    return {'state': 'recent_development_evidence_verified_offline', 'recorded_at_utc': datetime.now(UTC).isoformat(),
            'receipt_sha256': {str(folders[key] / 'completion.json'): pin for key, (_, pin) in PINS.items()},
            'runner_sha256': digest(Path(__file__)), 'rechecked_pinned_file_count': len(rechecked_pins),
            'threshold_order_diagnostic': order['coverage'],
            'excluded_observer': {key: observer[key] for key in ('checked_receipt_cutoffs', 'token_books_in_shared_packet',
                                                                'finalized_btc_minutes_in_shared_packet')},
            'stored_tokenizer_report': {'rosters': capacity['development_rosters_checked'], 'retokenized': False},
            'saved_local_api': {'short_artificial_responses': short_traces, 'long_artificial_response': long_trace,
                                'saved_server_timings_ms': server_timing, 'long_usage': usage,
                                'long_exact_slots': long['validation']['fictional_slots_exact']},
            'artificial_round_trip_checks': len(sale['checks']), 'transport_rejection_checks': negative_checks,
            'new_inference_calls': 0, 'new_market_requests': 0, 'formal_scoring_runs': 0, 'orders_sent': 0,
            'limits': ['Checks preserved local durations against their records; underlying monotonic start and stop ticks were not saved.',
                       'The wall interval difference is descriptive and does not establish exchange clock accuracy or a deadline.',
                       'Capacity summaries are regenerated from saved token counts. No tokenizer, weights or model server are used.',
                       'This replay does not repeat the earlier numerical reconstruction or produce strategy evidence.']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--receipt', type=Path)
    args = parser.parse_args()
    destination = args.receipt.resolve() if args.receipt else None
    if destination is not None:
        require(destination.parent.is_dir() and not destination.exists(), 'Provide a new receipt path in an existing folder')
    inputs = load_inputs()
    with TemporaryDirectory(prefix='sw-recent-evidence-') as temp:
        result = replay(Path(temp).resolve(), destination, *inputs)
        if destination is not None:
            with destination.open('xb') as file:
                file.write(compact(result) + b'\n')
        print(json.dumps({'state': result['state'], 'observed_cutoffs': result['excluded_observer']['checked_receipt_cutoffs'],
                          'round_trip_checks': result['artificial_round_trip_checks'],
                          'transport_rejection_checks': len(result['transport_rejection_checks']),
                          'formal_scoring_runs': result['formal_scoring_runs']}, sort_keys=True))
