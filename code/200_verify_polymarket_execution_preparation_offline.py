import argparse
from datetime import UTC, datetime
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import runpy
import socket
import sys
from zoneinfo import TZPATH


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
EVIDENCE = PROJECT / 'evidence/restart_20261009'
STEPS = {
    'common_horizon_coverage': ('190_audit_polymarket_common_horizon_coverage.py',
                                '1706f9c2a4490e4e259c346befb3da673e8585f78bd3be0e8e849c39780c9000'),
    'asof_mark_reuse': ('191_audit_polymarket_asof_mark_reuse.py',
                        '72a9ee9f077fd666c8b42f4f453cb1f6d498d1f07ad66e450caf2a5f852a882e'),
    'exact_roster_execution_evidence': ('192_join_polymarket_development_execution_evidence.py',
                                        'ff49cb9f6c6eb31723a3a71834d09b943b08f72b958a05ab26534c7a15363e6f'),
    'development_execution_coverage_table': ('193_export_polymarket_development_coverage_table.py',
                                             '0d5176f53a0da6432841627e1f613026ea586c8bc3f0b1e403892034bc1ea376'),
    'recording_through_exit': ('194_rehearse_polymarket_recording_through_exit.py',
                               '5561204b501add2616fa477c62f39bf68d42cfbecc762a470880ef5302613a61'),
    'loopback_capture': ('195_rehearse_polymarket_loopback_capture.py',
                         '09279b6637682fd3de7bd5f866f63dd1c3a642c9c3f66c31f9ef2449bb49f6ca'),
    'excluded_public_capture_continuation': ('196_check_excluded_public_capture_continuation.py',
                                             '83237cb1df2a141bf4ab9378f22cd9c101a10dd7474c2876e7ae4a7124756a9c'),
    'excluded_quote_level_ages': ('197_replay_polymarket_excluded_quote_level_ages.py',
                                  'd77dbc0b46bd7fdb88f55af51e449d859209dc0cbda66cd09bf8094fb6ad4628'),
    'priority_depth_freshness': ('198_check_polymarket_priority_depth_freshness.py',
                                 '0f4ac84ea9339220254d660d77ac688de1fa44b821eb9873c91e692a77c8307b'),
    'age_guarded_cash': ('199_rehearse_polymarket_age_guarded_cash.py',
                         'd72729067c3f2a0ae3f49e7240e2bdcec6e65f29bbb0ee0d5789c826e908056e'),
}
FOUNDATIONS = {
    'shared_development_inputs': 'a40d971a122e126b583e82eea9641ec8e429f636d6af553678bc898025af7363',
    'development_reproduction': '8d95deb4f311010df54c60f4612635319ceb62ba79d92e081c64131631be1dc2',
    'timed_liquidation_rehearsal': 'e9f35f93df0348c3b3e593f84c6a4f7e6d138de97d03d58c0c021dacacf90076',
}
SUPPORT_CODE = {
    '162_rehearse_polymarket_common_spot_availability.py': 'f9fdf18e1239731ac6aa887c29401e47177de5fca39449210c03bd5cb38aad6a',
    '163_observe_binance_closed_spot_minute.py': 'c4e086c5e1a45acfa9cadaffe6d76eee2d219ea156e13a4d935b25ce82ca49ae',
    '164_check_polymarket_binance_shared_observer.py': '5b2799e2b221d7ce159a05fb7750273005722f2fe088c0914fdd555abfa2c7d5',
}
EARLIER_CODE = {
    '16', '18', '36', '45', '47', '48', '50', '52', '84', '91', '93', '94', '97', '99', '101',
    '102', '104', '113', '121', '130', '151', '155', '156', '158', '168', '169', '177', '181',
}
TABLE = 'development_execution_coverage_table'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def folder(name):
    return EVIDENCE / f'polymarket_{name}_20261126'


def add_pin(files, path, expected):
    path = path.resolve()
    require(files.setdefault(path, expected) == expected, f'Conflicting digests for {path}')
    require(path.suffix not in {'.gguf', '.pt', '.onnx', '.safetensors'} and not path.name.endswith('.tar.gz'),
            f'Model files cannot enter offline verification: {path}')
    return path


def load_receipts():
    receipts = {}
    files = {}
    pins = FOUNDATIONS | {name: pin for name, (_, pin) in STEPS.items()}
    for name, pin in pins.items():
        completion = add_pin(files, folder(name) / 'completion.json', pin)
        raw = completion.read_bytes()
        require(sha256(raw).hexdigest() == pin, f'Archived receipt changed: {name}')
        receipt = json.loads(raw)
        receipts[name] = receipt
        for field in ('files_sha256', 'source_code_sha256', 'source_receipts_sha256'):
            for relative, expected in receipt.get(field, {}).items():
                base = folder(name) if field == 'files_sha256' else PROJECT
                add_pin(files, base / relative, expected)
        if name in STEPS:
            for source, expected in receipt.get('source_files_sha256', {}).items():
                add_pin(files, Path(source), expected)
            runner = HERE / STEPS[name][0]
            expected = receipt.get('runner_sha256') or receipt.get('generator_sha256')
            if expected is None:
                expected = receipt['source_code_sha256'][str(runner)]
            add_pin(files, runner, expected)

    for source, expected in receipts['development_reproduction']['rechecked_project_files_sha256'].items():
        path = Path(source)
        if path.parent == HERE and path.suffix == '.py' and path.name.split('_', 1)[0] in EARLIER_CODE:
            add_pin(files, path, expected)
    for source, expected in SUPPORT_CODE.items():
        add_pin(files, HERE / source, expected)
    capture = receipts['excluded_public_capture_continuation']
    add_pin(files, folder('excluded_public_capture_continuation') / 'frames.jsonl', capture['journal_sha256'])
    table = receipts[TABLE]
    add_pin(files, PROJECT / table['tex_table'], table['tex_sha256'])
    for path, expected in files.items():
        require(digest(path) == expected, f'Pinned file changed: {path}')
    return receipts, files


def restrict(files, destination):
    runtime = Path(sys.base_prefix).resolve()
    tz_files = {(Path(root) / zone).resolve() for root in TZPATH for zone in ('America/New_York', 'Asia/Shanghai')}
    seen = set()

    def guard(event, arguments):
        if event == 'socket.__new__' and arguments[1:] == (socket.AF_UNIX, socket.SOCK_STREAM, 0):
            return
        if event.startswith(('socket.', 'subprocess.', 'os.exec')) or event in {
            'os.system', 'os.fork', 'os.posix_spawn', 'os.rename', 'os.remove', 'os.rmdir',
            'os.mkdir', 'os.link', 'os.symlink', 'os.truncate', 'os.chmod', 'os.chown',
        }:
            raise PermissionError(f'Offline verification denied {event}')
        if event != 'open' or isinstance(arguments[0], int):
            return
        path = Path(os.fsdecode(arguments[0])).resolve()
        flags = arguments[2]
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            if path == destination and flags & os.O_EXCL:
                return
            raise PermissionError(f'Offline verification denied a write to {path}')
        if path in files:
            seen.add(path)
        elif path not in tz_files and not path.is_relative_to(runtime):
            raise PermissionError(f'Offline verification denied an unlisted file: {path}')

    sys.addaudithook(guard)
    return seen


def check_restrictions():
    denied = {
        'internet_socket': ('socket.__new__', (None, socket.AF_INET, socket.SOCK_STREAM, 0)),
        'socket_connection': ('socket.connect', (None, ('127.0.0.1', 1))),
        'process': ('subprocess.Popen', ('unused', [], None, None)),
        'unlisted_read': ('open', (str(EVIDENCE / 'unlisted-read'), 'r', os.O_RDONLY)),
        'archive_write': ('open', (str(folder('recording_through_exit') / 'completion.json'), 'w', os.O_WRONLY)),
    }
    for name, (event, arguments) in denied.items():
        try:
            sys.audit(event, *arguments)
        except PermissionError:
            continue
        raise AssertionError(f'Expected audit event to be denied: {name}')
    return list(denied)


def replay(receipts):
    states = {}
    for name, (runner, _) in STEPS.items():
        code = runpy.run_path(str(HERE / runner))
        expected = receipts[name]
        if name == TABLE:
            table = PROJECT / expected['tex_table']
            require(code['table_bytes']() == table.read_bytes(), 'The saved LaTeX table did not reproduce')
        else:
            actual = code['run'](folder(name), True)
            require(actual == expected, f'Offline verification did not reproduce the receipt: {name}')
        states[name] = expected['state']
    return states


def summarize(receipts, states, files, seen, restrictions):
    history = receipts['exact_roster_execution_evidence']['coverage_totals']
    fixture = receipts['recording_through_exit']
    loopback = receipts['loopback_capture']
    capture = receipts['excluded_public_capture_continuation']
    ages = receipts['excluded_quote_level_ages']
    freshness = receipts['priority_depth_freshness']
    cash = receipts['age_guarded_cash']
    require(capture['sample_excluded_from_eval'] and ages['sample_excluded_from_evaluation']
            and capture['research_contracts_subscribed'] == 0 and not fixture['formal_protocol_selected']
            and not freshness['formal_age_bound_adopted'] and not cash['formal_age_policy_adopted']
            and history['later_admitted_term_coordinates'] == 0,
            'One or more inputs no longer match the development-only scope')
    return {
        'state': 'execution_preparation_reproduced_offline',
        'recorded_at_utc': datetime.now(UTC).isoformat(),
        'runner_sha256': files[Path(__file__).resolve()],
        'reproduced_checks': states,
        'checked_file_count': len(files) - 1,
        'pinned_files_read_during_replay': len(seen),
        'source_receipts_sha256': {
            str(folder(name) / 'completion.json'): files[(folder(name) / 'completion.json').resolve()]
            for name in receipts
        },
        'historical_development': {
            'events': history['events'], 'conditions': history['conditions'],
            'paired_later_book_times': history['later_paired_coordinates_reviewed'],
            'paired_later_book_times_with_admissible_terms': history['later_admitted_term_coordinates'],
            'latex_table_sha256': receipts[TABLE]['tex_sha256'],
        },
        'saved_excluded_public_transport': {
            'observations_after_readiness': capture['observations']['observations_after_first_ready'],
            'level_age_checkpoints': ages['coverage']['markers'],
            'price_priority_depth_diagnostics': freshness['latest_excluded_sample_checkpoint'],
        },
        'saved_local_transport': {'cases': sorted(loopback['cases']), 'prior_connections': loopback['loopback_connections']},
        'artificial_checks': {
            'capture_lifecycle': len(fixture['checks']), 'price_priority': len(freshness['fixture_checks']),
            'cash_and_inventory': len(cash['checks']),
        },
        'denied_test_audit_events': restrictions,
        'new_network_connections': 0, 'new_inference_calls': 0, 'orders_sent': 0,
        'formal_scoring_runs': 0, 'formal_strategy_runs': 0, 'formal_prospective_trials_started': 0,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--receipt', type=Path)
    args = parser.parse_args()
    destination = args.receipt.resolve() if args.receipt else None
    if destination is not None:
        require(destination.parent.is_dir() and not destination.exists(), 'Provide a new receipt path in an existing folder')
    receipts, files = load_receipts()
    runner = Path(__file__).resolve()
    files[runner] = digest(runner)
    seen = restrict(files, destination)
    restrictions = check_restrictions()
    states = replay(receipts)
    for path in seen.copy():
        require(digest(path) == files[path], f'Pinned file changed during replay: {path}')
    result = summarize(receipts, states, files, seen, restrictions)
    if destination is not None:
        with destination.open('xb') as stream:
            stream.write((json.dumps(result, sort_keys=True, allow_nan=False, indent=2) + '\n').encode())
    print(json.dumps({
        'state': result['state'], 'reproduced_checks': len(states),
        'historical_development': result['historical_development'],
        'saved_local_transport_cases': len(result['saved_local_transport']['cases']),
        'saved_excluded_public_transport_checkpoints': result['saved_excluded_public_transport']['level_age_checkpoints'],
        'artificial_checks': result['artificial_checks'],
        'new_network_connections': result['new_network_connections'], 'new_inference_calls': result['new_inference_calls'],
        'formal_strategy_runs': result['formal_strategy_runs'],
    }, sort_keys=True))


if __name__ == '__main__':
    main()
