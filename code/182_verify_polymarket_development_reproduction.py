import argparse
from contextlib import redirect_stdout
from datetime import UTC, datetime
from hashlib import file_digest, sha256
from io import StringIO
import json
import os
from pathlib import Path
import platform
import runpy
import sys
from tempfile import TemporaryDirectory
from zoneinfo import TZPATH


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
EVIDENCE = PROJECT / 'evidence/restart_20261009'
PINS = {
    'quant': ('polymarket_original_quant_reproduction_20261126', 'c30979a91613b46fffe021125c09276c628e69674a6569d906da97b8ac7ad8c0'),
    'pairs': ('polymarket_isolated_development_pair_rebuild_20261126', '9362311b4c1f4c47435262b823d186b9c4c7a4edc9733651f50b76f6b8338072'),
    'daily_bars': ('btc_daily_november_development_history_20261126', '29f52b470854b89a0666cd274e3267f7326b7104b27588a8cc203c0a382c4bed'),
    'daily_features': ('btc_daily_source_factor_components_november_complete_20261126', 'a119d0949ba3fa1217c2000e1859d4622c888265a81112b4f9e36c38a214dd9b'),
    'inputs': ('polymarket_shared_development_inputs_20261126', 'a40d971a122e126b583e82eea9641ec8e429f636d6af553678bc898025af7363'),
    'api_fixture': ('polymarket_local_api_action_handoff_20261126', '743d34a72efd969f8a397892650b1a21f2677fc88a9fc51ca4b53ea209624abd'),
    'tokens': ('polymarket_development_token_crosswalk_20261126', '6bad39a7d6e913f9e4eade7c39278181008b4f1c0962bdd5d637007ba7b832ef'),
    'pair_status': ('polymarket_bound_development_pair_requests_20261126', 'b48c3e9cece52c8e206fcf105ed9c5afa33bdb7b8806a8f09b45843e4d954db8'),
    'exit_fixture': ('polymarket_timed_liquidation_rehearsal_20261126', 'e9f35f93df0348c3b3e593f84c6a4f7e6d138de97d03d58c0c021dacacf90076'),
    'book_observer': ('polymarket_binance_complete_observer_20261126', '84da32c362a0c99620351d391a4f595015286cd8b6591429cc5b3488b65677be'),
}
SOURCE_MAPS = ('files_sha256', 'source_files_sha256', 'input_files_sha256', 'source_code_sha256', 'source_paths_sha256',
               'artifact_sha256')
NATIVE_MODEL_EXTENSIONS = {'.gguf', '.safetensors', '.onnx', '.pt'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def raw_digest(raw):
    return sha256(raw).hexdigest()


def digest(path):
    with path.open('rb') as handle:
        return file_digest(handle, 'sha256').hexdigest()


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def strip_fields(value, names):
    return {key: value[key] for key in value.keys() - set(names)}


def directory(key):
    return EVIDENCE / PINS[key][0]


def receipt_and_paths():
    receipts, allowed = {}, {}
    for key, (_, pin) in PINS.items():
        folder = directory(key)
        path = folder / 'completion.json'
        raw = path.read_bytes()
        require(raw_digest(raw) == pin, f'Stored completion has changed: {key}')
        document = json.loads(raw)
        receipts[key] = document
        allowed[path.resolve()] = pin
        for field in SOURCE_MAPS:
            for name, expected in document.get(field, {}).items():
                candidate = Path(name)
                require(field == 'files_sha256' or candidate.is_absolute(), f'Unresolved source path: {name}')
                candidate = (folder / candidate).resolve()
                require(candidate not in allowed or allowed[candidate] == expected, f'Conflicting source seals: {name}')
                allowed[candidate] = expected
    return receipts, allowed


def restrict(scratch, output, allowed, cold_worker_hash):
    runtime_roots = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}
    timezone_roots = {Path(entry).resolve() for entry in TZPATH}
    python = Path(sys.executable).resolve()
    seen = set()

    def guard(event, arguments):
        if event.startswith(('socket.', 'os.exec')) or event in {'os.system', 'os.fork', 'os.posix_spawn'}:
            raise PermissionError(f'Offline audit denied {event}')
        if event == 'subprocess.Popen':
            executable, args, cwd, _ = arguments
            worker = Path(cwd) / 'code' / '161_rebuild_polymarket_development_pairs_offline.py' if cwd else None
            valid = (worker is not None and worker.resolve().is_relative_to(scratch)
                     and Path(executable).resolve() == python and len(args) == 6
                     and list(map(os.fsdecode, args[1:])) == ['-I', '-B', str(worker), '--cold-worker', str(cwd)]
                     and digest(worker) == cold_worker_hash)
            if not valid:
                raise PermissionError('Only the pinned cold reconstruction worker can start')
        if event != 'open' or isinstance(arguments[0], int):
            return
        name, _, flags = arguments
        path = Path(os.fsdecode(name)).resolve()
        writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
        if path.is_relative_to(scratch) or path == output:
            return
        if writing:
            raise PermissionError(f'Offline audit denied write to {path}')
        if path.suffix in NATIVE_MODEL_EXTENSIONS:
            raise PermissionError(f'Offline audit denied model weights at {path}')
        if path in allowed or path.parent == HERE and path.suffix == '.py' or any(
                path.is_relative_to(root) for root in timezone_roots):
            seen.add(path)
            return
        if path in {Path('/dev/null'), Path('/dev/urandom')} or any(path.is_relative_to(root) for root in runtime_roots):
            return
        raise PermissionError(f'Offline audit denied unlisted input {path}')

    sys.addaudithook(guard)
    return seen


def script(name, expected=None):
    path = HERE / name
    require(expected is None or digest(path) == expected, f'Script version differs: {name}')
    return runpy.run_path(str(path))


def invoke(module, script_name, *args):
    old = sys.argv
    try:
        sys.argv = [str(HERE / script_name), *(str(arg) for arg in args)]
        with redirect_stdout(StringIO()):
            module['main']()
    finally:
        sys.argv = old


def historical_pairs(scratch, pinned):
    replay = scratch / 'kalman'
    prior = pinned['quant']
    kalman_name = '39_run_polymarket_kalman_development.py'
    kernel = script(kalman_name, prior['artifact_sha256'][str(HERE / kalman_name)])
    invoke(kernel, kalman_name, '--output', replay)
    fresh = {}
    method = json.loads((replay / 'method_receipt.json').read_bytes())
    for leaf, expected in method['files_sha256'].items():
        require(digest(replay / leaf) == expected, f'Fresh quantitative output hash differs: {leaf}')
    bundle = json.loads((replay / 'arm_bundle.json').read_bytes())
    bundle_normalized = {**bundle, 'events': [
        {**event, 'rows': [strip_fields(row, ('issued_at_utc',)) for row in event['rows']]} for event in bundle['events']]}
    fresh['arm_bundle'] = raw_digest(compact(bundle_normalized))
    diagnostics = [json.loads(line) for line in (replay / 'case_diagnostics.jsonl').read_bytes().splitlines()]
    fresh['case_diagnostics'] = raw_digest(compact([strip_fields(row, ('issue_utc',)) for row in diagnostics]))
    excluded = prior['excluded_fields_from_equality_checks']
    fresh['method_receipt'] = raw_digest(compact(strip_fields(method, excluded['method_receipt'])))
    fixed_name = '54_check_polymarket_matched_fixed_control.py'
    fixed = script(fixed_name, prior['artifact_sha256'][str(HERE / fixed_name)])
    shared = kernel['DEFAULT_SHARED']
    manifest = json.loads((shared / 'local_pairing_manifest.json').read_bytes())
    indexed = {(row['event_group'], row['case_id']): row for row in diagnostics}
    require(len(indexed) == len(diagnostics) == 154, 'Fresh quantitative replay did not retain every condition')
    result = []
    for entry, event in zip(manifest['events'], bundle['events'], strict=True):
        packet = (shared / 'inputs' / entry['file']).read_bytes()
        require(raw_digest(packet) == entry['file_sha256'] == event['input_sha256'], 'Wrong packet for fixed control')
        for case, arm_row in zip(json.loads(packet)['cases'], event['rows'], strict=True):
            diagnostic = indexed[event['event_group'], case['case_id']]
            value = fixed['check_case'](case, diagnostic, arm_row, entry, method['completed_at_utc'])
            result.append(strip_fields(value, excluded['fixed_derived_from_new_run']))
    fresh['new_run_fixed_algebra'] = raw_digest(compact(result))
    require(fresh == prior['normalized_exact_sha256'], 'Original quantitative values or fixed control did not reproduce exactly')
    pairer = script('161_rebuild_polymarket_development_pairs_offline.py', pinned['pairs']['runner_sha256'])
    pair = pairer['run'](PROJECT, replay, scratch / 'legacy_pairs')
    require(pair['reproduced_pair_csv_sha256'] == pinned['pairs']['original_paired_csv_sha256']
            and pair['events_reparsed_from_existing_model_replies'] == 14 and pair['inference_calls'] == 0
            and pair['paired_rows_reproduced'] == 154 and pair['formal_performance_scores'] == 0
            and pair['changed_raw_response_rejected'], 'Original archived comparison did not reproduce')
    return {'event_groups': 14, 'paired_rows': pair['paired_rows_reproduced'],
            'paired_csv_sha256': pair['reproduced_pair_csv_sha256'], 'forecast_replies_reparsed': 14,
            'quantitative_updates_reexecuted': method['counts']['within_packet_measurement_updates'],
            'fixed_control_rows_recomputed': len(result), 'exact_quantitative_sha256': fresh,
            'evidence': 'Reparsed actual older development replies and reexecuted matched numerical operations. Unscored.'}


def api_fixture(scratch, receipt):
    name = '178_check_polymarket_local_api_action_handoff.py'
    module = script(name, receipt['source_code_sha256'][str(HERE / name)])
    path = directory('api_fixture')
    for leaf, pin in receipt['files_sha256'].items():
        require(digest(path / leaf) == pin, f'Archived local API file differs: {leaf}')
    values = {}
    for role in ('transcriber', 'reviewer'):
        request, response, check = ((path / f'{role}_api_{suffix}.json').read_bytes()
                                    for suffix in ('request', 'response', 'receipt'))
        record = json.loads(check)
        body = json.loads(response)
        selected, = body['choices']
        require(raw_digest(request) == record['request_sha256'] and raw_digest(response) == record['raw_response_sha256']
                and body['id'] == record['response_id'] and selected['finish_reason'] == 'stop',
                'Saved local API lineage differs')
        values[role] = json.loads(selected['message']['content']), record
    action, provenance = values['transcriber']
    runtime = receipt['runtime']
    target = scratch / 'api_fixture'
    target.mkdir()
    outputs = module['replay_fixture'](target, action, (provenance['request_sha256'], provenance['raw_response_sha256']), runtime)
    require(values['reviewer'][0] == {'equal': True}
            and all(raw == (path / name).read_bytes() for name, raw in outputs.items())
            and (target / 'fixture_journal.jsonl').read_bytes() == (path / 'fixture_journal.jsonl').read_bytes(),
            'Artificial local API action handoff did not replay exactly')
    return {'saved_local_replies': len(values), 'fixture_handoff_leaves_reproduced': len(outputs) + 1,
            'evidence': 'Actual saved local responses on fictional input. No new model call or market action.'}


def current_inputs(pinned):
    bars = script('175_collect_btc_daily_november_development_history.py', pinned['daily_bars']['runner_sha256'])['verify']()
    daily = script('176_complete_btc_daily_source_factor_components.py', pinned['daily_features']['runner_sha256'])
    report, rows = daily['run']()
    serialized = ''.join(json.dumps(row, sort_keys=True, allow_nan=False) + '\n' for row in rows).encode()
    daily_path = directory('daily_features') / daily['BASE_LEAF']
    require(serialized == daily_path.read_bytes() and raw_digest(serialized) == pinned['daily_features']['files_sha256'][daily_path.name]
            and report['point_in_time_historical_receipt_verified'] == 0, 'Daily feature rows did not reproduce')
    shared = script('177_prepare_polymarket_shared_development_inputs.py', pinned['inputs']['runner_sha256'])
    events = shared['verify'](PROJECT, directory('inputs'), PINS['inputs'][1])
    tokens = script('179_build_polymarket_development_token_crosswalk.py', pinned['tokens']['runner_sha256'])
    crosswalk = tokens['offline_verify'](directory('tokens'), tokens['load_sources']())
    pair = '180_bind_polymarket_development_pair_requests.py'
    status = script(pair, pinned['pair_status']['source_code_sha256'][str(HERE / pair)])
    verified = [row for event in status['load_events'](PROJECT, PINS['tokens'][1]) for row in status['status_rows'](event)]
    body = status['compact'](verified)
    name = 'paired_development_status.json'
    require(body == (directory('pair_status') / name).read_bytes()
            and raw_digest(body) == pinned['pair_status']['files_sha256'][name]
            and status['fixture_checks']() == pinned['pair_status']['artificial_rejections_verified']
            and all(row['status'] == 'not_run' and row['action'] is None for row in verified),
            'Current development status changed or was not reproduced')
    return {'verified_daily_bars': bars['rows'], 'recomputed_ordered_daily_vectors': len(rows),
            'verified_development_packets': events, 'verified_token_pairs': crosswalk['verified_conditions'],
            'not_run_method_condition_rows': len(verified), 'neutral_tokenizer_rerun': False,
            'evidence': 'Later shared inputs and static identity are reproducible. No new forecasts or strategies.'}


def run(scratch, output, pinned, allowed):
    seen = restrict(scratch, output, allowed, pinned['pairs']['runner_sha256'])
    earlier = historical_pairs(scratch, pinned)
    current = current_inputs(pinned)
    local = api_fixture(scratch, pinned['api_fixture'])
    sale = '181_rehearse_polymarket_timed_liquidation.py'
    exit_tests = script(sale, pinned['exit_fixture']['source_code_sha256'][str(HERE / sale)])['run'](directory('exit_fixture'), True)
    observed = script('169_verify_polymarket_binance_complete_observer.py')['run'](directory('book_observer'))
    require(observed['reconstruction_claimed'] and observed['network_requests_sent'] == 0 and exit_tests['market_strategy_results'] == 0,
            'Excluded observed sample or artificial exit check did not reproduce')
    checked = {str(path): digest(path) for path in sorted(seen)}
    require(all(path not in allowed or allowed[path] == checked[str(path)] for path in seen), 'A pinned input changed')
    return {'state': 'development_evidence_reconstructed_offline', 'recorded_at_utc': datetime.now(UTC).isoformat(),
            'historical_development_reconstruction': earlier, 'current_input_verification': current,
            'local_api_fixture_replay': local, 'artificial_liquidation_checks': exit_tests['artificial_checks'],
            'excluded_public_observer_reconstruction': {'reconstructed': True, 'input': str(directory('book_observer'))},
            'receipt_sha256': {str(directory(key) / 'completion.json'): pin for key, (_, pin) in PINS.items()},
            'rechecked_project_files_sha256': checked, 'python': platform.python_version(),
            'numpy': pinned['quant']['runtime']['numpy'], 'runner_sha256': digest(Path(__file__)),
            'market_data_downloads': 0, 'new_llm_inference_calls': 0, 'formal_scoring_runs': 0,
            'strategy_net_return_results': 0, 'brokerage_orders': 0,
            'limits': ['Uses the existing local source and archive paths and the pinned numerical environment.',
                       'Saved responses are parsed without rerunning inference; timestamps remain historical metadata.',
                       'Status rows, fictional accounting, and excluded observer traffic do not establish market performance.']}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--receipt', type=Path)
    args = parser.parse_args()
    destination = args.receipt.resolve() if args.receipt else None
    if destination is not None:
        require(destination.parent.is_dir() and not destination.exists(), 'Provide a new receipt path in an existing folder')
    pinned, allowed = receipt_and_paths()
    with TemporaryDirectory(prefix='sw-reproduce-development-') as temp:
        receipt = run(Path(temp).resolve(), destination, pinned, allowed)
        if destination is not None:
            with destination.open('xb') as file:
                file.write(compact(receipt) + b'\n')
        print(json.dumps({'state': receipt['state'], 'historical_pairs': receipt['historical_development_reconstruction']['paired_rows'],
                          'current_inputs': receipt['current_input_verification']['verified_development_packets'],
                          'formal_scoring_runs': receipt['formal_scoring_runs']}, sort_keys=True))


if __name__ == '__main__':
    main()
