import argparse
from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
EVIDENCE = Path('evidence/restart_20261009')
ORIGINAL = EVIDENCE / 'polymarket_observed_development_20261126/completion.json'
ORIGINAL_RUN = Path('work/polymarket_observed_development_20261126')
SHARED = EVIDENCE / 'polymarket_shared_benchmark_inputs_20261125'
RUNTIME = EVIDENCE / 'polymarket_smollm3_runtime_preservation_20261126/completion.json'
DEFAULT_REPLAY = PROJECT / 'work/polymarket_original_quant_reproduction_20261126/kalman'
DEFAULT_OUTPUT = PROJECT / EVIDENCE / 'polymarket_isolated_development_pair_rebuild_20261126'
PAIR = '40_pair_polymarket_observed_outputs.py'
HELPERS = ('16_validate_polymarket_pairing.py', '24_prepare_polymarket_v2_evaluation.py',
           '30_prepare_polymarket_agent_contract.py', '34_export_polymarket_benchmark_inputs.py',
           '35_check_polymarket_native_context.py', '37_validate_polymarket_development_arms.py')


def require(holds, reason):
    if not holds:
        raise ValueError(reason)


def digest(raw):
    return sha256(raw).hexdigest()


def read_bound(path, bindings, expected=None):
    raw = path.read_bytes()
    actual = digest(raw)
    require(expected is None or actual == expected, f'Artifact was modified: {path.name}')
    bindings[str(path)] = actual
    return raw


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as target:
        target.write(data)


def build_restriction(root):
    trusted_lib = (Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve())

    def guard(event, arguments):
        if event.startswith(('socket.', 'os.exec', 'ctypes.')) or event in {'subprocess.Popen', 'os.system', 'os.fork'}:
            raise PermissionError(f'Offline reproduction denied operation: {event}')
        if event == 'open' and not isinstance(arguments[0], int):
            path = Path(arguments[0]).resolve()
            writing = arguments[1] is not None and any(flag in arguments[1] for flag in 'wax+')
            if not path.is_relative_to(root) and (writing or not any(path.is_relative_to(base) for base in trusted_lib)):
                raise PermissionError('Offline reproduction denied access outside staged inputs')

    sys.addaudithook(guard)


def rebuild_event(pairer, case_doc, case_bytes, entry, method, agent_event):
    agent, dump, read = (pairer[key] for key in ('agent', 'canonical', 'read'))
    case_fields = {'case_id', 'observations', 'reference_open_seconds_from_cutoff', 'strike_usdt', 'window_start_seconds_from_cutoff'}
    require(set(case_doc) == {'schema', 'observation_columns', 'cases'} and all(set(case) == case_fields for case in case_doc['cases']),
            'Unexpected fields in the historical model-facing packet')
    require(all(len(row) == len(case_doc['observation_columns']) and row[0] < 0
                for case in case_doc['cases'] for row in case['observations']), 'Invalid or post-cutoff archived trade observation')
    cases = pairer['common']['unpack_cases'](case_doc)
    receipt = read(agent_event / 'receipt.json')
    attempt = agent_event / 'attempts/001'
    start = read(attempt / 'started.json')
    raw = (attempt / 'raw_response.json').read_bytes()
    answer = pairer['strict_json'](raw)
    require(receipt['error'] is None and answer['id'] == receipt['server_response_id'] and answer['model'] == agent['MODEL_ALIAS']
            and start['started_at_utc'] == receipt['started_at_utc'] and digest(raw) == receipt['raw_response_sha256'],
            'Raw response or issuance record is inconsistent with its prior event receipt')
    require(read(attempt / 'request.json') == agent['event_request'](case_bytes, cases), 'Stored request is inconsistent with the staged packet')
    values = agent['parse_answer'](answer, receipt['prompt_tokens'], cases)
    rows = []
    for case_id, condition in entry['case_to_condition'].items():
        value = values[case_id]
        rows.append({'event_group': entry['event_group'], 'condition_id': condition, 'decision_time_utc': entry['decision_time_utc'],
                     'input_ledger_id': method['input_ledger_id'], 'arm': 'agent', 'method_id': agent['METHOD_ID'],
                     'method_version': method['method_version'], 'issued_at_utc': receipt['finished_at_utc'],
                     'status': 'abstained' if value is None else 'valid', 'reason_code': 'no_pre_cutoff_fill' if value is None else None,
                     'probability': None if value is None else value / 10000, 'action': None})
    require(Counter(row['status'] for row in rows) == receipt['status_counts'], 'Stored response status counts did not reproduce')
    event = {'event_group': entry['event_group'], 'input_sha256': entry['file_sha256'], 'rows': rows}
    event_bytes = dump(event) + b'\n'
    require(digest(event_bytes) == receipt['event_output_sha256'], 'Rebuilt Agent event bytes differ from the original commitment')
    put(agent_event / 'event_output.json', event_bytes)
    return event


def cold_rebuild(directory):
    root = directory.resolve()
    build_restriction(root)
    pairer = runpy.run_path(str(root / 'code' / PAIR))
    read, dump = pairer['read'], pairer['canonical']
    shared, bridge, run = (root / name for name in ('shared', 'prediction_bridge', 'run'))
    method = read(run / 'agent/method_receipt.json')
    manifest = read(shared / 'local_pairing_manifest.json')
    expected_digest = read(root / 'expected_hashes.json')
    results = []
    for entry in manifest['events']:
        data = (shared / 'inputs' / entry['file']).read_bytes()
        event_path = run / 'agent/events' / Path(entry['file']).stem
        results.append(rebuild_event(pairer, pairer['strict_json'](data), data, entry, method, event_path))
    bundle = {'schema': 'polymarket_offline_development_arm_v1', 'input_ledger_id': method['input_ledger_id'],
              'arm': 'agent', 'evidence_class': 'declared_development_output', 'events': results}
    agent = dump(bundle) + b'\n'
    require(digest(agent) == expected_digest['agent_arm_bundle_sha256'], 'Cold Agent bundle differs from the archived hash')
    put(run / 'agent/arm_bundle.json', agent)
    pairer['export_output'](shared, bridge, run, root / 'rebuilt', len(results))
    require(digest((root / 'rebuilt/paired_outputs.csv').read_bytes()) == expected_digest['original_paired_csv_sha256'],
            'Cold paired CSV differs from the archived hash')


def stage_inputs(project, root, bindings):
    receipt = json.loads(read_bound(project / ORIGINAL, bindings))
    expected = receipt['files_sha256']
    require(receipt['event_groups'] == 14 and receipt['contracts'] == 154 and not receipt['scoring_performed']
            and not receipt['settlement_label_files_accessed'] and not receipt['formal_protocol_frozen'], 'Wrong historical experiment scope')
    for name in (*HELPERS, *[Path(name).name for name in receipt['runners_sha256']]):
        path = HERE / name
        put(root / 'code' / path.name, read_bound(path, bindings, receipt['runners_sha256'].get(str(path))))
    capacity = json.loads(read_bound(project / RUNTIME, bindings))
    preserved = capacity['prompt_reconstruction']
    prompts = json.loads(read_bound(Path(preserved['path']), bindings, preserved['sha256']))['rows']
    preserved_events = {row['event']: row for row in prompts}
    method_path = ORIGINAL_RUN / 'agent/method_receipt.json'
    agent_result_path = ORIGINAL_RUN / 'agent/completion.json'
    historical_method = read_bound(project / method_path, bindings, expected[str(method_path)])
    put(root / 'run/agent/method_receipt.json', historical_method)
    original_agent = json.loads(read_bound(project / agent_result_path, bindings, expected[str(agent_result_path)]))
    shared_source = SHARED / 'completion.json'
    shared_raw = read_bound(project / shared_source, bindings, expected[str(shared_source)])
    put(root / 'shared/completion.json', shared_raw)
    shared = json.loads(shared_raw)
    manifest = read_bound(project / SHARED / 'local_pairing_manifest.json', bindings, shared['files_sha256']['local_pairing_manifest.json'])
    put(root / 'shared/local_pairing_manifest.json', manifest)
    entries = json.loads(manifest)['events']
    require(len(original_agent['event_receipts']) == len(preserved_events) == len(entries) == 14, 'Missing saved Agent requests')
    for entry, event_receipt in zip(entries, original_agent['event_receipts'], strict=True):
        stem = Path(entry['file']).stem
        name = 'inputs/' + entry['file']
        require(entry['file'] == stem + '.json' and stem.startswith('event_') and stem[6:].isdigit()
                and event_receipt['event'] == entry['file'] and event_receipt['attempt'] == f'events/{stem}/attempts/001',
                'Unexpected archived event path')
        doc = read_bound(project / SHARED / name, bindings, shared['files_sha256'][name])
        require(digest(doc) == entry['file_sha256'], 'Shared packet hash differs from roster')
        put(root / 'shared' / name, doc)
        place = root / 'run/agent/events' / stem
        original_path = project / ORIGINAL_RUN / 'agent/events' / stem
        raw_receipt = read_bound(original_path / 'receipt.json', bindings)
        require(json.loads(raw_receipt) == event_receipt, 'Agent event receipt differs from the top-level run commitment')
        put(place / 'receipt.json', raw_receipt)
        reply = read_bound(original_path / 'attempts/001/raw_response.json', bindings, event_receipt['raw_response_sha256'])
        put(place / 'attempts/001/raw_response.json', reply)
        for key in ('request', 'started'):
            member = preserved_events[stem][key]['preserved']
            put(place / 'attempts/001' / f'{key}.json', read_bound(Path(member['path']), bindings, member['sha256']))

    source_bridge = project / shared['source_bridge']
    prediction_files = json.loads(read_bound(source_bridge, bindings))['files_sha256']
    required = ('prediction/decision_roster.jsonl', 'prediction/prediction_input_binding.json')
    put(root / 'prediction_bridge/completion.json', json.dumps({'files_sha256': {name: prediction_files[name] for name in required}}).encode())
    for name in required:
        put(root / 'prediction_bridge' / name, read_bound(source_bridge.parent / name, bindings, prediction_files[name]))
    put(root / 'expected_hashes.json', json.dumps({'agent_arm_bundle_sha256': original_agent['bundle_sha256'],
        'original_paired_csv_sha256': expected[str(ORIGINAL_RUN / 'paired/paired_outputs.csv')]}).encode())
    return receipt


def stage_replayed_kalman(project, root, replay, original_receipt, bindings):
    expected = original_receipt['files_sha256']
    old_dir = ORIGINAL_RUN / 'kalman'
    old_method_name = old_dir / 'method_receipt.json'
    old_bundle_name = old_dir / 'arm_bundle.json'
    old_method = json.loads(read_bound(project / old_method_name, bindings, expected[str(old_method_name)]))
    old = json.loads(read_bound(project / old_bundle_name, bindings, expected[str(old_bundle_name)]))
    method = json.loads(read_bound(replay / 'method_receipt.json', bindings))
    require(all(method[key] == old_method[key] for key in ('code_sha256', 'archived_kernel_sha256', 'input_ledger_id', 'numpy_version', 'counts'))
            and not method['settlement_labels_read'] and not method['outcome_releases_read'] and not method['performance_scores_computed'],
            'Re-executed Kalman method does not describe the original development run')
    new = json.loads(read_bound(replay / 'arm_bundle.json', bindings, method['files_sha256']['arm_bundle.json']))
    staged = deepcopy(new)
    for old_event, rebuilt_event in zip(old['events'], staged['events'], strict=True):
        require(old_event['event_group'] == rebuilt_event['event_group'] and old_event['input_sha256'] == rebuilt_event['input_sha256'],
                'Replayed Kalman event differs from original input identity')
        for previous, rebuilt in zip(old_event['rows'], rebuilt_event['rows'], strict=True):
            require(previous['condition_id'] == rebuilt['condition_id'], 'Replayed Kalman case order cannot be bound')
            rebuilt['issued_at_utc'] = previous['issued_at_utc']
    pairer = runpy.run_path(str(HERE / PAIR))
    dump = pairer['canonical']
    quant = dump(staged) + b'\n'
    require(digest(quant) == expected[str(old_bundle_name)], 'Kalman replay differs even after copying original metadata timestamps for CSV byte parity')
    kernel = read_bound(Path(old_method['archived_kernel_path']), bindings, old_method['archived_kernel_sha256'])
    local_kernel = root / 'code/user_kalman_kernel.py'
    put(local_kernel, kernel)
    checks = read_bound(replay / 'case_diagnostics.jsonl', bindings, method['files_sha256']['case_diagnostics.jsonl'])
    put(root / 'run/kalman/arm_bundle.json', quant)
    put(root / 'run/kalman/case_diagnostics.jsonl', checks)
    stage_method = {**method, 'archived_kernel_path': str(local_kernel), 'files_sha256': {
        'arm_bundle.json': digest(quant), 'case_diagnostics.jsonl': digest(checks)}}
    put(root / 'run/kalman/method_receipt.json', dump(stage_method) + b'\n')


def run(project, replay, output):
    require(not output.exists(), 'Choose a new reproducibility evidence directory')
    bindings = {}
    with TemporaryDirectory(prefix='sw-offline-parent-', dir=output.parent) as scratch:
        parent = Path(scratch).resolve()
        stage = parent / 'cold'
        stage.mkdir()
        original = stage_inputs(project, stage, bindings)
        stage_replayed_kalman(project, stage, replay, original, bindings)
        worker = stage / 'code' / Path(__file__).name
        put(worker, Path(__file__).read_bytes())
        command = [sys.executable, '-I', '-B', worker, '--cold-worker', stage]
        finished = subprocess.run(command, cwd=stage, capture_output=True, timeout=90)
        require(finished.returncode == 0, f'Cold reconstruction failed: {finished.stderr.decode(errors="replace")}')
        summary = json.loads((stage / 'rebuilt/completion.json').read_bytes())
        require(summary['event_groups_exported'] == 14 and summary['cases_exported'] == 154, 'Original roster was not fully rebuilt')
        first_raw = stage / 'run/agent/events/event_001/attempts/001/raw_response.json'
        original_raw = first_raw.read_bytes()
        first_raw.write_bytes(original_raw + b' ')
        bad = subprocess.run(command, cwd=stage, capture_output=True, timeout=90)
        require(bad.returncode != 0 and b'Raw response or issuance record is inconsistent' in bad.stderr,
                'A changed raw response did not fail the isolated rebuild')
        receipt = {'state': 'historical_development_pairs_rebuilt_from_isolated_inputs', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'events_reparsed_from_existing_model_replies': 14, 'paired_rows_reproduced': 154,
                   'agent_case_status_counts': summary['agent_status_counts'], 'kalman_case_status_counts': summary['kalman_status_counts'],
                   'original_paired_csv_sha256': original['files_sha256'][str(ORIGINAL_RUN / 'paired/paired_outputs.csv')],
                   'reproduced_pair_csv_sha256': summary['output_sha256'], 'paired_csv_byte_identical': True,
                   'agent_per_event_outputs_and_arm_bundle_byte_identical': True, 'kalman_bundle_byte_identical_with_original_issuance_metadata': True,
                   'changed_raw_response_rejected': True, 'cold_worker_file_boundary': 'Allowed staged directories and installed Python runtime; denied opens elsewhere',
                   'cold_worker_network_and_process_spawn_allowed': False, 'original_pair_csv_or_saved_agent_forecasts_read': False,
                   'heldout_or_settlement_label_rows_read': False, 'inference_calls': 0, 'formal_performance_scores': 0,
                   'runner_sha256': digest(Path(__file__).read_bytes()), 'source_files_sha256': bindings,
                   'limits': 'The historical CSV reconstruction uses original issuance metadata and separately replayed Kalman values. It reparses actual stored model replies without testing a new inference or an economic endpoint.'}
        destination = parent / output.name
        destination.mkdir()
        put(destination / 'completion.json', (json.dumps(receipt, indent=2, sort_keys=True) + '\n').encode())
        require(not output.exists(), 'Output appeared before verification completed')
        destination.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--kalman-replay', type=Path, default=DEFAULT_REPLAY)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--cold-worker', type=Path)
    args = parser.parse_args()
    if args.cold_worker is not None:
        cold_rebuild(args.cold_worker)
    else:
        receipt = run(args.project.resolve(), args.kalman_replay.resolve(), args.output)
        print(receipt['state'], receipt['paired_rows_reproduced'], receipt['reproduced_pair_csv_sha256'])


if __name__ == '__main__':
    main()
