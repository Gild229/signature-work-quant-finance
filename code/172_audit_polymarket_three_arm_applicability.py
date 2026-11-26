import argparse
from collections import Counter
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW')
EVIDENCE = ROOT / 'evidence/restart_20261009'
OUTPUT = EVIDENCE / 'polymarket_three_arm_applicability_20261126'
WORK = 'work/polymarket_observed_development_20261126/'
PINS = {
    'observed': ('polymarket_observed_development_20261126', '645035d911e6995fb96c0c68a91c5d3c78f0b7073dcc8d578c38cdff5a1febff'),
    'fixed': ('polymarket_matched_fixed_control_20261126', 'cc3ebc2f709b3fb90cd4bae069fcb58c2136ae7e7eb72444d4cd32c55386a241'),
    'early': ('polymarket_shared_benchmark_inputs_20261125', '9c40b5834fca23cecfb6744a3d3af2b74e75e6bde0494deba565f8bc55c1f41a'),
    'later': ('polymarket_nov21_24_shared_development_events_20261126', 'e372f7469afc9815a6cf284c2999a026107c07c99ce16e1cc3f6b0661eb1126d'),
    'commitment': ('polymarket_nov21_24_method_action_commitment_gate_20261126', '3a2c8d2c8accb44eb94382c498cf40bfd6ae6e8a53154c3da9336ff774c1a403'),
    'adapter': ('polymarket_nov21_24_matched_kalman_input_preflight_20261126', '34639df134b94ec79060f24e64209192f498c06b895f9d6c5f67115b80d21526')
}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'Duplicate JSON key')
        result[key] = value
    return result


def index(rows, fields):
    result = {}
    for ordinal, row in enumerate(rows):
        key = tuple(row[field] for field in fields)
        require(key not in result, 'Duplicate identity: ' + str(key))
        result[key] = (ordinal, row)
    return result


def same_keys(actual, expected, name):
    require(set(actual) == set(expected), 'Incomplete or additional identities in ' + name)


def utc(value):
    parsed = datetime.fromisoformat(value)
    require(parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0, 'Timestamp must be explicit UTC')
    return parsed


class Sources:
    def __init__(self):
        self.hashes = {}

    def read(self, path, expected, parse=True):
        raw = path.read_bytes()
        actual = digest(raw)
        require(actual == expected, 'Pinned source changed: ' + str(path))
        self.hashes[str(path)] = actual
        return json.loads(raw, object_pairs_hook=unique) if parse else None

    def leaf(self, receipt_name, receipt, filename):
        path = ROOT / filename if filename.startswith(('work/', 'evidence/')) else EVIDENCE / PINS[receipt_name][0] / filename
        return path, self.read(path, receipt['files_sha256'][filename])


def audit():
    sources = Sources()
    receipts = {name: sources.read(EVIDENCE / folder / 'completion.json', sha) for name, (folder, sha) in PINS.items()}
    agent_path, agent = sources.leaf('observed', receipts['observed'], WORK + 'agent/arm_bundle.json')
    online_path, online = sources.leaf('observed', receipts['observed'], WORK + 'kalman/arm_bundle.json')
    agent_method_path, agent_method = sources.leaf('observed', receipts['observed'], WORK + 'agent/method_receipt.json')
    online_method_path, online_method = sources.leaf('observed', receipts['observed'], WORK + 'kalman/method_receipt.json')
    manifest_path, manifest = sources.leaf('early', receipts['early'], 'local_pairing_manifest.json')
    fixed_path, fixed = sources.leaf('fixed', receipts['fixed'], 'matched_fixed_control_rows.json')
    later_path, later = sources.leaf('later', receipts['later'], 'event_index.json')
    coverage_path, coverage = sources.leaf('later', receipts['later'], 'condition_coverage.json')
    commitment_path, commitments = sources.leaf('commitment', receipts['commitment'], 'paired_commitment_status_by_event.json')
    ledger = manifest['input_ledger_id']
    require(all(item['input_ledger_id'] == ledger for item in (agent, online, agent_method, online_method,
            receipts['observed'], receipts['fixed'])), 'Early source ledger identities differ')
    require(online_method['binance_addon_read'] is False, 'Original model input has changed')
    require(receipts['adapter']['observed_market_forecasts'] == receipts['adapter']['observed_market_feature_tensors_built'] == 0,
            'Later matched-method scope now includes actual outputs')
    require(receipts['commitment']['models_run'] == receipts['commitment']['paired_condition_intents'] == 0,
            'Later method commitment status changed')
    ae, oe = index(agent['events'], ('event_group',)), index(online['events'], ('event_group',))
    me = index(manifest['events'], ('event_group',))
    same_keys(ae, me, 'agent events')
    same_keys(oe, me, 'online events')
    fixed_index = index(fixed, ('event_group', 'condition_id', 'historical_input_cutoff_utc'))
    used_fixed = set()
    rows = []
    for event_key, (_, event) in me.items():
        ai, a = ae[event_key]
        oi, o = oe[event_key]
        packet = EVIDENCE / PINS['early'][0] / 'inputs' / event['file']
        sources.read(packet, event['file_sha256'], parse=False)
        require(a['input_sha256'] == o['input_sha256'] == event['file_sha256'], 'Method event packet mismatch')
        ar, ore = index(a['rows'], ('condition_id',)), index(o['rows'], ('condition_id',))
        expected = {(value,) for value in event['case_to_condition'].values()}
        same_keys(ar, expected, 'agent conditions')
        same_keys(ore, expected, 'online conditions')
        require(len(expected) == event['cases'], 'Manifest duplicates condition identity')
        for case, condition in event['case_to_condition'].items():
            ari, av = ar[(condition,)]
            ori, ov = ore[(condition,)]
            key = (event['event_group'], condition, event['decision_time_utc'])
            require(key in fixed_index, 'Missing fixed-control condition')
            fi, fv = fixed_index[key]
            used_fixed.add(key)
            require(fv['case_id'] == case and fv['input_packet_sha256'] == event['file_sha256'], 'Fixed packet or case mismatch')
            require(fv['event_date_et'] == event['event_date_et'], 'Fixed event date mismatch')
            arms = {}
            for role, value, path, pointer, method in (
                    ('agent', av, agent_path, f'/events/{ai}/rows/{ari}', agent_method),
                    ('online', ov, online_path, f'/events/{oi}/rows/{ori}', online_method)):
                require(value['event_group'] == event['event_group'] and value['decision_time_utc'] == event['decision_time_utc']
                        and value['input_ledger_id'] == ledger, 'Condition output identity mismatch')
                require(value['method_id'] == method['method_id'] and value['method_version'] == method['method_version'],
                        'Method identity differs from its receipt')
                require(value['status'] in {'valid', 'abstained'} and value['action'] is None, 'Unexpected action or output state')
                require(utc(value['issued_at_utc']) > utc(event['decision_time_utc']), 'Offline issuance chronology changed')
                arms[role] = {'status': value['status'], 'reason_code': value['reason_code'],
                              'method_id': value['method_id'], 'method_version': value['method_version'],
                              'offline_time_utc': value['issued_at_utc'], 'time_role': 'recorded_offline_output_issuance',
                              'action_status': 'absent_null_field', 'source_path': str(path), 'source_pointer': pointer}
            require(fv['original_online_issued_at_utc'] == ov['issued_at_utc'], 'Fixed linkage to online issuance differs')
            require(fv['status'] == ov['status'] and fv['reason_code'] == ov['reason_code'], 'Fixed abstention lineage differs')
            require(utc(fv['fixed_control_derived_at_utc']) > utc(ov['issued_at_utc']), 'Fixed control was not a later derivation')
            arms['fixed'] = {'status': fv['status'], 'reason_code': fv['reason_code'], 'method_id': None, 'method_version': None,
                             'definition_receipt': str(EVIDENCE / PINS['fixed'][0] / 'completion.json'),
                             'offline_time_utc': fv['fixed_control_derived_at_utc'], 'time_role': 'retrospective_algebraic_derivation',
                             'action_status': 'not_defined_by_derivation', 'source_path': str(fixed_path), 'source_pointer': f'/{fi}'}
            rows.append({'event_group': event['event_group'], 'condition_id': condition, 'case_id': case,
                         'historical_input_cutoff_utc': event['decision_time_utc'], 'common_packet_path': str(packet),
                         'common_packet_sha256': event['file_sha256'], 'input_ledger_id': ledger,
                         'input_applicability': 'same_original_price_flow_packet_for_all_three', 'arms': arms,
                         'common_action_contract_established': False, 'linked_actual_execution_ledger': None,
                         'historical_method_readiness_authenticated': False})
    same_keys(used_fixed, fixed_index, 'fixed control rows')
    ce = index(commitments, ('event_group',))
    le = index(later['events'], ('event_group',))
    same_keys(ce, le, 'later commitment events')
    require(not (set(le) & set(me)), 'Early outputs overlap later events unexpectedly')
    coverage_index = index(coverage, ('event_date_et', 'condition_id'))
    used_coverage = set()
    for event_key, (ei, event) in le.items():
        ci, commit = ce[event_key]
        packet = Path(event['packet_path'])
        sources.read(packet, event['packet_sha256'], parse=False)
        require(commit['packet_sha256'] == event['packet_sha256'] and commit['decision_time_utc'] == event['decision_time_utc'],
                'Later input packet or cutoff mismatch')
        require(commit['historical_readiness_authenticated'] is False and commit['executable_orders'] == 0,
                'Later execution state changed')
        roster = index(commit['event_roster'], ('condition_id',))
        require(len(roster) == event['condition_count'], 'Later roster count mismatch')
        action_indices = {role: index(commit['arms'][label]['actions'], ('condition_id',))
                          for role, label in [('agent', 'agent'), ('online', 'kalman')]}
        for role, actions in action_indices.items():
            same_keys(actions, roster, role + ' later not-run roster')
        for (condition,), (_, identity) in roster.items():
            coverage_key = (event['event_date_et'], condition)
            require(coverage_key in coverage_index, 'Later condition absent from independent coverage roster')
            used_coverage.add(coverage_key)
            _, cov = coverage_index[coverage_key]
            require(all(cov[key] == identity[key] for key in ('yes_asset_id', 'no_asset_id')), 'Later token identity mismatch')
            arms = {}
            for role, label in [('agent', 'agent'), ('online', 'kalman')]:
                action_i, value = action_indices[role][(condition,)]
                require(value['status'] == 'not_run' and value['eligible_action_intent'] is False
                        and value['asset_id'] is None and value['requested_shares'] is None and value['limit_price'] is None,
                        'Later row is no longer an absent submission')
                arms[role] = {'status': 'not_run', 'reason_code': value['reason_code'], 'method_id': None, 'method_version': None,
                              'offline_time_utc': None, 'time_role': 'no_recorded_output', 'action_status': 'no_submission',
                              'source_path': str(commitment_path), 'source_pointer': f'/{ci}/arms/{label}/actions/{action_i}'}
            arms['fixed'] = {'status': 'not_run', 'reason_code': 'no_bound_fixed_output_in_reviewed_sources',
                             'method_id': None, 'method_version': None, 'offline_time_utc': None,
                             'time_role': 'no_recorded_output', 'action_status': 'no_submission',
                             'source_path': str(EVIDENCE / PINS['adapter'][0] / 'completion.json'),
                             'source_pointer': '/observed_market_forecasts'}
            rows.append({'event_group': event['event_group'], 'condition_id': condition, 'case_id': None,
                         'historical_input_cutoff_utc': event['decision_time_utc'], 'common_packet_path': str(packet),
                         'common_packet_sha256': event['packet_sha256'], 'input_ledger_id': None,
                         'input_applicability': 'later_packet_available_but_no_bound_three_arm_outputs', 'arms': arms,
                         'common_action_contract_established': False, 'linked_actual_execution_ledger': None,
                         'historical_method_readiness_authenticated': False})
    same_keys(used_coverage, coverage_index, 'later full coverage roster')
    require(len(rows) == 198 and len(fixed) == 154 and len(used_coverage) == 44, 'Unexpected reviewed condition scope')
    rows.sort(key=lambda x: (x['historical_input_cutoff_utc'], x['event_group'], x['condition_id']))
    roles = {'agent': {'meaning': 'Candidate settlement-Yes probability; no strategy decision',
                        'method_receipt': str(agent_method_path)},
             'online': {'meaning': 'Untuned next occupied-second Yes trade-price proxy using original coefficient-state kernel',
                         'method_receipt': str(online_method_path)},
             'fixed': {'meaning': 'Later algebraic fixed [0,1,0] control on the original online final design; not fitted static regression',
                        'definition_receipt': str(EVIDENCE / PINS['fixed'][0] / 'completion.json')}}
    summary = {'condition_rows': len(rows), 'arm_slots': 3 * len(rows),
               'status_by_arm': {arm: dict(Counter(row['arms'][arm]['status'] for row in rows)) for arm in roles},
               'same_original_packet_conditions': len(fixed), 'later_full_roster_not_run_conditions': len(used_coverage),
               'actual_action_rows': 0, 'linked_actual_execution_ledgers': 0,
               'common_economic_target_established': False, 'numeric_forecast_values_exported': 0,
               'comparison_applicability': 'Input and status lineage only. The three outputs have no common strategy action contract.',
               'limits': ['Same raw packet does not make different output targets equivalent.',
                          'Recorded offline issue and derivation times are not historical arrival times.',
                          'Later not_run means no output in the exact bound source receipts; it is not an abstention or zero-return row.',
                          'Original runs omit later spot add-ons and reversible-capacity packages.',
                          'Existing execution ledgers are artificial rehearsals; this export creates no method-to-execution link.']}
    return {'schema': 'polymarket_three_arm_applicability_v1', 'roles': roles, 'rows': rows}, summary, sources.hashes


def artificial_checks():
    passed = []
    for name, operation in [
            ('duplicate_condition_rejected', lambda: index([{'condition_id': 'x'}, {'condition_id': 'x'}], ('condition_id',))),
            ('missing_condition_rejected', lambda: same_keys({'x'}, {'x', 'y'}, 'fixture')),
            ('additional_condition_rejected', lambda: same_keys({'x', 'y'}, {'x'}, 'fixture')),
            ('naive_time_rejected', lambda: utc('2026-11-25T16:00:00')),
            ('nonutc_time_rejected', lambda: utc('2026-11-26T00:00:00+08:00')),
            ('duplicate_json_keys_rejected', lambda: json.loads('{"x":1,"x":2}', object_pairs_hook=unique))]:
        try:
            operation()
        except ValueError:
            passed.append(name)
        else:
            raise AssertionError(name)
    return {'evidence_type': 'artificial_identity_checks_only', 'passed': len(passed), 'cases': passed}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    ledger, summary, source_hashes = audit()
    artifacts = {'condition_arm_applicability.json': ledger, 'applicability_summary.json': summary,
                 'artificial_checks.json': artificial_checks()}
    artifact_bytes = {name: encoded(value) for name, value in artifacts.items()}
    runner_hash = digest(Path(__file__).read_bytes())
    if args.verify:
        receipt = json.loads((args.output / 'completion.json').read_bytes(), object_pairs_hook=unique)
        require(receipt['runner_sha256'] == runner_hash and receipt['input_files_sha256'] == source_hashes,
                'Verification source or runner differs')
        for name, raw in artifact_bytes.items():
            require((args.output / name).read_bytes() == raw and receipt['files_sha256'][name] == digest(raw),
                    'Recomputed metadata ledger differs: ' + name)
        print(json.dumps({'state': 'exact_offline_rerun_verified', 'conditions': len(ledger['rows']),
                          'source_files_verified': len(source_hashes), 'completion_sha256': digest((args.output / 'completion.json').read_bytes())}))
        return
    args.output.mkdir(exist_ok=False)
    for name, raw in artifact_bytes.items():
        (args.output / name).write_bytes(raw)
    receipt = {'state': 'metadata_only_three_arm_applicability_verified', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()), 'runner_sha256': runner_hash, 'input_files_sha256': source_hashes,
               'files_sha256': {name: digest(raw) for name, raw in artifact_bytes.items()},
               'conditions': len(ledger['rows']), 'arm_slots': summary['arm_slots'], 'status_by_arm': summary['status_by_arm'],
               'numeric_forecast_values_exported': 0, 'numerical_forecast_comparisons': 0, 'outcomes_read': 0,
               'model_calls': 0, 'network_requests': 0, 'strategy_scores_computed': 0, 'formal_protocol_selected': False}
    (args.output / 'completion.json').write_bytes(encoded(receipt))
    print(json.dumps({'state': receipt['state'], 'output': str(args.output), 'conditions': receipt['conditions'],
                      'completion_sha256': digest((args.output / 'completion.json').read_bytes())}))


if __name__ == '__main__':
    main()
