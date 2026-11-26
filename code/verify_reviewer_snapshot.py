from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import socket
import sys
from zoneinfo import TZPATH


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
EVIDENCE = ROOT / 'evidence/restart_20261009'
TEX = ROOT / 'deliverables/Signature_Work_Overleaf_2026-11-06/tables'
EARLY_TABLE = TEX / 'polymarket_paired_output_counts.tex'
OFFLINE_RECEIPT = 'execution_preparation_offline'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def receipt(name):
    return json.loads((EVIDENCE / f'polymarket_{name}_20261126/completion.json').read_bytes())


def script(name):
    return runpy.run_path(str(HERE / name))


def offline_guard():
    python_roots = tuple(Path(path).resolve() for path in (sys.prefix, sys.base_prefix))
    tz_roots = tuple(Path(path).resolve() for path in TZPATH)
    allowed = (ROOT, *python_roots, *tz_roots)

    def guard(event, args):
        if event.startswith('socket.') and (event != 'socket.__new__' or args[1:] != (socket.AF_UNIX, socket.SOCK_STREAM, 0)):
            raise PermissionError(f'Network operation denied: {event}')
        if event.startswith(('subprocess.', 'os.exec')) or event in {
            'os.system', 'os.fork', 'os.posix_spawn', 'os.mkdir', 'os.rename', 'os.remove', 'os.rmdir',
        }:
            raise PermissionError(f'Process launch or file mutation denied: {event}')
        if event == 'open' and not isinstance(args[0], int):
            path = Path(os.fsdecode(args[0])).resolve()
            flags = args[2]
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                raise PermissionError(f'File write denied: {path}')
            if not any(path.is_relative_to(base) for base in allowed):
                raise PermissionError(f'Read outside the snapshot or Python runtime denied: {path}')

    sys.addaudithook(guard)


def archived_summary():
    verification = receipt(OFFLINE_RECEIPT)
    for prior, pin in verification['source_receipts_sha256'].items():
        parts = Path(prior).parts
        local = ROOT.joinpath(*parts[parts.index('evidence'):])
        require(sha256(local.read_bytes()).hexdigest() == pin, f'Archived receipt hash changed: {local.parent.name}')

    shared = receipt('shared_development_inputs')
    original = receipt('original_quant_reproduction')
    earlier = receipt('development_reproduction')['historical_development_reconstruction']
    execution = receipt('exact_roster_execution_evidence')['coverage_totals']
    scenario = verification['historical_development']
    table = TEX / 'polymarket_development_execution_coverage.tex'
    require(sha256(table.read_bytes()).hexdigest() == scenario['latex_table_sha256'], 'Execution coverage table changed')

    raw = EARLY_TABLE.read_text(encoding='utf-8')
    rows = re.findall(r'^\d{4}-\d{2}-\d{2} & (\d+) & (\d+) & (\d+) \\\\$', raw, re.MULTILINE)
    totals = tuple(sum(int(value) for value in column) for column in zip(*rows))
    require(len(rows) == original['events'] == earlier['event_groups']
            and all(int(total) == int(valid) + int(abstained) for total, valid, abstained in rows),
            'First development groups do not reconcile')
    require(totals == (original['cases'], original['status_counts']['valid'], original['status_counts']['abstained'])
            and sum(totals[1:]) == earlier['paired_rows'], 'Early output counts do not reconcile')
    require((shared['events'], shared['conditions']) == (execution['events'], execution['conditions'])
            == (scenario['events'], scenario['conditions']) and execution['native_tokens'] == 2 * shared['conditions']
            and execution['later_paired_coordinates_reviewed'] == scenario['paired_later_book_times']
            and execution['later_admitted_term_coordinates'] == scenario['paired_later_book_times_with_admissible_terms'],
            'Current shared-input and execution coverage counts differ')
    require(verification['formal_scoring_runs'] == verification['formal_strategy_runs']
            == verification['formal_prospective_trials_started'] == 0, 'The snapshot no longer represents development only')
    return {'early_events': len(rows), 'both_valid_outputs': totals[1], 'early_conditions': totals[0],
            'total_events': shared['events'], 'total_conditions': shared['conditions'],
            'paired_book_times': scenario['paired_later_book_times'],
            'paired_book_times_with_admissible_terms': scenario['paired_later_book_times_with_admissible_terms'],
            'archived_receipt_hashes': len(verification['source_receipts_sha256'])}


def check_kalman():
    test = script('29_check_matched_kalman_replay.py')
    kernel = ROOT / 'src/user_kalman_kernel.py'
    require(sha256(kernel.read_bytes()).hexdigest() == test['PINNED_KERNEL_SHA256'], 'Kalman kernel changed')
    fixture = test['Fixture'](test['load_runner'](), kernel)
    names = ('check_scalar', 'check_no_label_delay_and_tie', 'check_complete_group_and_row_alignment',
             'check_supplied_release_order', 'check_copy_and_transaction', 'check_source_and_calibration_rejections',
             'check_numerical_failure_rollback')
    for name in names:
        test[name](fixture)
    return len(names)


def check_reply_codec():
    api = script('186_check_polymarket_indexed_action_api.py')
    event, samples = api['fixture']()
    decode = api['FORMAT']['decode_indexed']
    for sample in samples.values():
        actions = decode(api['compact'](sample), event.roster)
        require([row['condition_id'] for row in actions] == [slot.condition_id for slot in event.roster],
                'Decoded actions do not follow the fixture roster')
    malformed = {'a': samples['all_buys']['a'][:-1]}
    try:
        decode(api['compact'](malformed), event.roster)
    except ValueError:
        return len(samples) + 1
    raise ValueError('The decoder accepted an incomplete roster')


def check_execution_fixtures():
    capture = script('194_rehearse_polymarket_recording_through_exit.py')
    life_checks, files = capture['derive']()
    saved = receipt('recording_through_exit')
    require(life_checks == saved['checks']
            and {name: sha256(body).hexdigest() for name, body in files.items()} == saved['files_sha256'],
            'Synthetic lifecycle artifacts changed')

    depth = script('198_check_polymarket_priority_depth_freshness.py')['fixture_checks']()
    require(depth == receipt('priority_depth_freshness')['fixture_checks'], 'Synthetic depth results changed')

    cash = script('199_rehearse_polymarket_age_guarded_cash.py')
    cash_checks, accounts = cash['fixtures']()
    saved = receipt('age_guarded_cash')
    require(cash_checks == saved['checks']
            and sha256(cash['encode'](accounts)).hexdigest() == saved['files_sha256']['artificial_age_guarded_accounts.json'],
            'Synthetic cash accounts changed')

    exit_model = script('181_rehearse_polymarket_timed_liquidation.py')
    examples = exit_model['fixtures']()
    saved = receipt('timed_liquidation_rehearsal')
    require(len(examples['checks']) == saved['artificial_checks']
            and sha256(exit_model['encode'](examples)).hexdigest() == saved['files_sha256']['artificial_liquidation_examples.json'],
            'Synthetic liquidation accounts changed')
    return {'lifecycle': len(life_checks), 'price_priority': len(depth), 'cash_and_inventory': len(cash_checks),
            'liquidation': len(examples['checks'])}


def main():
    sys.dont_write_bytecode = True
    offline_guard()
    summary = archived_summary()
    fixtures = check_execution_fixtures()
    fixtures['fixed_and_online_kalman'] = check_kalman()
    fixtures['agent_reply_codec'] = check_reply_codec()
    print(json.dumps({'archived_summary': summary, 'synthetic_fixture_checks': fixtures,
                      'formal_strategy_runs': 0, 'new_model_calls': 0, 'network_requests': 0}, sort_keys=True))


if __name__ == '__main__':
    main()
