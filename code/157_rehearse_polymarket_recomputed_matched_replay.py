import argparse
from copy import deepcopy
from datetime import UTC, datetime
from inspect import getsource
from math import isclose
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
OUTPUT = ROOT / 'polymarket_recomputed_matched_replay_rehearsal_20261126'
FEATURE_PATH = HERE / '153_rehearse_polymarket_feature_lineage.py'
ADAPTER_PATH = HERE / '117_preflight_polymarket_matched_kalman_adapter.py'
REPLAY_PATH = HERE / '28_replay_matched_kalman.py'
KERNEL_SHA256 = '0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf'
FEATURE = runpy.run_path(str(FEATURE_PATH))
MATCHED = FEATURE['ADAPTER']
REPLAY = runpy.run_path(str(REPLAY_PATH))
require, canonical, digest, fingerprint, utc, ts = (FEATURE[key] for key in
                                                      ('require', 'canonical', 'digest', 'fingerprint', 'utc', 'ts'))
FIXTURE_SCOPE = MATCHED['FIXTURE']
LINEAGE_SCOPE = FEATURE['SCOPE']
FEATURE_NAMES = FEATURE['FEATURE_NAMES']
ARTIFACTS = {'adapter_spec', 'calibration', 'calibration_plan', 'calibration_lineage', 'release_schedule', 'transform'}


def run_matched(manifest_bytes, manifest_sha, artifacts, packets, release_files):
    manifest = FEATURE['verified_bytes'](manifest_bytes, manifest_sha, 'artificial replay artifact bundle')
    require(manifest == {'scope': FIXTURE_SCOPE, 'artifact_sha256': {name: digest(raw) for name, raw in artifacts.items()}}
            and artifacts.keys() == ARTIFACTS, 'replay_artifact_manifest_mismatch')
    pinned = manifest['artifact_sha256']

    def artifact(name):
        return FEATURE['verified_bytes'](artifacts[name], pinned[name], name)

    spec, calibration = artifact('adapter_spec'), artifact('calibration')
    plan, schedule = artifact('calibration_plan'), artifact('release_schedule')
    require(spec['scope'] == schedule['scope'] == FIXTURE_SCOPE and spec['transform_sha256'] == pinned['transform']
            and spec['calibration_sha256'] == pinned['calibration'] == plan['supplied_calibration_sha256'],
            'calibration_or_transform_not_bound_to_replay')
    lineage = FEATURE['admit_calibration'](artifacts['calibration_plan'], pinned['calibration_plan'],
                                            artifacts['calibration_lineage'], pinned['calibration_lineage'],
                                            pinned['transform'])
    require(calibration['calibrated_before_utc'] == lineage['calibration_completed_at_utc']
            and schedule['decisions'][0]['cutoff_utc'] == lineage['first_evaluation_cutoff_utc'],
            'admitted_calibration_clock_or_schedule_mismatch')
    groups = FEATURE['names']([row['event_group'] for row in schedule['decisions']])
    require(packets.keys() == set(groups) and not set(groups) & set(lineage['admitted_training_groups']),
            'unexpected_fixture_roster_or_calibration_reuse')
    schedule_refs = [entry for decision in schedule['decisions'] for entry in decision['releases_in_order']]
    release_groups = {item['source_event_group'] for item in schedule_refs}
    expected_files = {item['evidence_sha256'] for item in schedule_refs}
    require(len(schedule_refs) == len(expected_files) == len(release_groups) and release_files.keys() == expected_files,
            'missing_undeclared_or_reused_release_reference')

    engine = MATCHED['ReviewedMatchedPair'](REPLAY, KERNEL_SHA256, approved_spec_bytes=artifacts['adapter_spec'],
                                            approved_spec_sha256=pinned['adapter_spec'], transform_source_bytes=artifacts['transform'],
                                            calibration_bytes=artifacts['calibration'])
    decisions = []
    for entry in schedule['decisions']:
        group, cutoff = entry['event_group'], entry['cutoff_utc']
        recomputed = FEATURE['compute_matrix'](packets[group], entry['ordered_admitted_prefix_sha256'], pinned['transform'])
        require((recomputed['event_group'], recomputed['cutoff_utc'], recomputed['condition_ids'])
                == (group, cutoff, entry['condition_ids']), 'recomputed_features_do_not_match_event_roster_or_cutoff')
        bound_body = {'event_group': group, 'decision_time_utc': cutoff, 'ordered_admitted_prefix_sha256': recomputed['admitted_prefix_sha256'],
                      'conditions': [{'condition_id': item} for item in recomputed['condition_ids']]}
        bound = MATCHED['BoundPacket'](canonical(bound_body), FIXTURE_SCOPE)
        design = {**recomputed, 'decision_cutoff_utc': cutoff, 'input_packet_sha256': bound.sha256,
                  'student_spec_sha256': pinned['adapter_spec'], 'estimand_id': spec['estimand_id'],
                  'dependence_group': entry['dependence_group'], 'outcome_not_before_utc': entry['outcome_not_before_utc']}
        releases = []
        for item in entry['releases_in_order']:
            release_sha = item['evidence_sha256']
            raw = release_files[release_sha]
            evidence = FEATURE['verified_bytes'](raw, release_sha, 'scheduled release')
            require(evidence['event_group'] == item['source_event_group'], 'release_group_not_bound_to_schedule')
            releases.append((raw, release_sha))
        result = engine.issue(bound, design, releases)
        require([row['event_group'] for row in result['updates']] == [row['source_event_group'] for row in entry['releases_in_order']]
                and result['matched_arm_feature_matrix_sha256'] == recomputed['matrix_sha256'],
                'paired_runner_did_not_use_exact_features_or_release_order')
        decisions.append({'ordered_admitted_prefix_sha256': recomputed['admitted_prefix_sha256'],
                          'features_for_both_arms': recomputed['features'], 'input_packet_sha256': bound.sha256,
                          'scheduled_release_order': entry['releases_in_order'], **result})
    return {'scope': FIXTURE_SCOPE, 'artifact_manifest_sha256': manifest_sha, 'artifact_sha256': pinned,
            'calibration_lineage_admission': lineage, 'decisions': decisions}


def synthetic_packet(group, cutoff, value=0):
    return {'scope': LINEAGE_SCOPE, 'event_group': group, 'cutoff_utc': ts(cutoff), 'condition_ids': [group + '-one'],
            'observations': [{'ordinal': 1, 'condition_id': group + '-one', 'venue_at_utc': ts(cutoff - 2),
                              'received_at_utc': ts(cutoff - 1), 'artificial_value': value},
                             {'ordinal': 2, 'condition_id': group + '-one', 'venue_at_utc': ts(cutoff - 1),
                              'received_at_utc': ts(cutoff), 'artificial_value': 10000}],
            'evaluator_only': {'fixture_sentinel': 20000}}


def fixture():
    transform = getsource(FEATURE['fixture_transform']).encode()
    transform_sha = digest(transform)
    calibration = canonical({'feature_names': FEATURE_NAMES, 'estimand_id': 'synthetic_linear', 'initial_beta': [0.25, 0.0],
                             'initial_covariance': [[4.0, 0.0], [0.0, 4.0]], 'observation_variance': 4.0,
                             'robust_update': False, 'robust_z_threshold': 2.75, 'min_robust_weight': 0.2,
                             'calibrated_before_utc': ts(5)})
    spec = canonical({'scope': FIXTURE_SCOPE, 'authorization_purpose': 'artificial_fixture_only',
                      'student_revision_ref': 'synthetic_only_v1', 'estimand_id': 'synthetic_linear',
                      'estimand_definition': 'linear artificial response', 'response_unit': 'synthetic_units',
                      'label_availability_rule': 'independently pinned synthetic evidence',
                      'transform_version': 'actual_fixture_function_from_153', 'delay_and_update_policy': 'supplied schedule order',
                      'kernel_sha256': KERNEL_SHA256, 'transform_sha256': transform_sha,
                      'calibration_sha256': digest(calibration), 'feature_names_in_order': FEATURE_NAMES})
    training = synthetic_packet('TRAIN', 2)
    earlier_prefix_sha = fingerprint(FEATURE['admitted_prefix'](training))
    artificial_receipt_sha = fingerprint({'scope': LINEAGE_SCOPE, 'event_group': 'TRAIN', 'released_at_utc': ts(4)})
    calibration_plan = canonical({'scope': LINEAGE_SCOPE, 'transform_sha256': transform_sha,
                                  'feature_names_in_order': FEATURE_NAMES, 'approved_calibration_event_order': ['TRAIN'],
                                  'approved_calibration_dependence_order': ['training-cluster'],
                                  'excluded_evaluation_event_groups': ['A', 'B', 'C', 'D'],
                                  'excluded_evaluation_dependence_groups': ['cluster-' + group for group in 'ABCD'],
                                  'first_evaluation_cutoff_utc': ts(6), 'supplied_calibration_sha256': digest(calibration),
                                  'feature_evidence_by_event': {'TRAIN': earlier_prefix_sha},
                                  'label_evidence_by_event': {'TRAIN': artificial_receipt_sha}})
    lineage = canonical({'scope': LINEAGE_SCOPE, 'plan_sha256': digest(calibration_plan), 'transform_sha256': transform_sha,
                         'feature_names_in_order': FEATURE_NAMES, 'calibration_completed_at_utc': ts(5),
                         'training_units': [{'event_group': 'TRAIN', 'dependence_group': 'training-cluster',
                                             'study_role': 'approved_calibration', 'eligibility': True,
                                             'event_cutoff_utc': ts(2), 'last_feature_received_at_utc': ts(1),
                                             'label_mature_at_utc': ts(3), 'last_label_received_at_utc': ts(4),
                                             'feature_capture_sha256': earlier_prefix_sha,
                                             'label_receipt_sha256': artificial_receipt_sha}]})
    packets = {group: synthetic_packet(group, time, 2 if group == 'D' else 0)
               for group, time in zip('ABCD', (6, 7, 10, 11), strict=True)}
    releases, refs = {}, []
    for group, obs, variance in (('A', 0.0, 1.0), ('B', 1.0, 3.0)):
        evidence = canonical({'scope': FIXTURE_SCOPE, 'verification_basis': 'artificial_label_receipt_verified',
                              'event_group': group, 'estimand_id': 'synthetic_linear', 'student_spec_sha256': digest(spec),
                              'source_feature_matrix_sha256': fingerprint([[1.0, 0.0]]), 'available_at_utc': ts(9),
                              'condition_ids': packets[group]['condition_ids'], 'observations': [obs],
                              'sample_weights': None, 'process_variance': variance})
        releases[digest(evidence)] = evidence
        refs.append({'source_event_group': group, 'evidence_sha256': digest(evidence)})
    schedule = {'scope': FIXTURE_SCOPE, 'decisions': [
        {'event_group': group, 'cutoff_utc': packet['cutoff_utc'], 'dependence_group': 'cluster-' + group,
         'outcome_not_before_utc': ts(8 if group in 'AB' else 12), 'condition_ids': packet['condition_ids'],
         'ordered_admitted_prefix_sha256': fingerprint(FEATURE['admitted_prefix'](packet)),
         'releases_in_order': refs if group == 'C' else []} for group, packet in packets.items()
    ]}
    artifacts = {'adapter_spec': spec, 'calibration': calibration, 'calibration_plan': calibration_plan,
                 'calibration_lineage': lineage, 'release_schedule': canonical(schedule), 'transform': transform}
    return artifacts, schedule, packets, releases


def artificial_checks():
    artifacts, schedule, packets, releases = fixture()

    def seal(files):
        manifest = canonical({'scope': FIXTURE_SCOPE, 'artifact_sha256': {key: digest(raw) for key, raw in files.items()}})
        return manifest, digest(manifest)

    manifest, pin = seal(artifacts)

    def run(files=artifacts, data=packets, evidence=releases, approved=(manifest, pin)):
        return run_matched(*approved, files, data, evidence)

    def rejects(expected, execute):
        try:
            execute()
        except ValueError as error:
            require(str(error) == expected, f'Wrong rejection: {error}')
            return True
        raise AssertionError(f'Invalid fixture passed: {expected}')

    normal = run()
    changed = deepcopy(packets)
    changed['C']['observations'][-1]['artificial_value'] = 99999
    changed['C']['evaluator_only'] = {'mutated': 'ignored'}
    wrong_prefix = deepcopy(packets)
    wrong_prefix['C']['observations'][0]['artificial_value'] = 25
    reverse_schedule = deepcopy(schedule)
    reverse_schedule['decisions'][2]['releases_in_order'].reverse()
    alternate = artifacts | {'release_schedule': canonical(reverse_schedule)}
    alternate_result = run(files=alternate, approved=seal(alternate))
    duplicated = deepcopy(schedule)
    repeated = duplicated['decisions'][2]['releases_in_order'][0]
    duplicated['decisions'][3]['releases_in_order'] = [repeated]
    duplicate_files = artifacts | {'release_schedule': canonical(duplicated)}
    swapped = deepcopy(schedule)
    swapped['decisions'][2]['releases_in_order'][0]['source_event_group'] = 'D'
    swapped_files = artifacts | {'release_schedule': canonical(swapped)}
    substituted = releases | {next(iter(releases)): b'{}'}
    unbound = releases | {'a' * 64: b'{}'}
    first, second, updated, later = normal['decisions']
    reversed_updated = alternate_result['decisions'][2]
    checks = {
        'verified_training_membership_reaches_actual_adapter': normal['calibration_lineage_admission']['admitted_training_groups'] == ['TRAIN'],
        'one_recomputed_matrix_reaches_both_arms': later['features_for_both_arms'] == [[1.0, 2.0]]
            and later['matched_arm_feature_matrix_sha256'] == fingerprint([[1.0, 2.0]]),
        'both_arms_share_same_initial_state_until_release': all(row['fixed_scores'] == row['online_scores'] == [0.25]
                                                                for row in (first, second)),
        'ordered_release_analytic_online_change_only': updated['fixed_scores'] == later['fixed_scores'] == [0.25]
            and isclose(updated['online_scores'][0], 51 / 83, abs_tol=1e-8)
            and updated['online_scores'] == later['online_scores'],
        'distinct_pinned_order_produces_distinct_analytic_state': isclose(reversed_updated['online_scores'][0], 32 / 83, abs_tol=1e-8),
        'storage_order_does_not_change_replay': run(data=dict(reversed(tuple(packets.items()))),
                                                   evidence=dict(reversed(tuple(releases.items())))) == normal,
        'suffix_and_evaluator_mutation_do_not_change_scores_or_receipts': run(data=changed) == normal,
        'admitted_prefix_mutation_cannot_change_one_arm': rejects('admitted_prefix_digest_mismatch', lambda: run(data=wrong_prefix)),
        'reordering_release_under_original_pin_rejected': rejects('replay_artifact_manifest_mismatch', lambda: run(files=alternate)),
        'rehashed_manifest_with_original_external_pin_rejected': rejects('Independent digest approval required: artificial replay artifact bundle',
            lambda: run(files=alternate, approved=(seal(alternate)[0], pin))),
        'repeated_or_extra_release_rejected': rejects('missing_undeclared_or_reused_release_reference',
            lambda: run(files=duplicate_files, approved=seal(duplicate_files)))
            and rejects('missing_undeclared_or_reused_release_reference', lambda: run(evidence=unbound)),
        'release_digest_cannot_be_labeled_as_another_event': rejects('release_group_not_bound_to_schedule',
            lambda: run(files=swapped_files, approved=seal(swapped_files))),
        'release_byte_substitution_rejected': rejects('Independent digest approval required: scheduled release',
            lambda: run(evidence=substituted)),
    }
    require(all(checks.values()), 'artificial_integration_check_failed')
    return {'checks': checks, 'exact_order_replay': normal, 'separately_pinned_reverse_order_replay': alternate_result}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    require(not args.output.exists(), 'output_already_exists')
    detail = artificial_checks()
    args.output.mkdir()
    leaf = 'artificial_recomputed_matched_replay.json'
    report = canonical(detail) + b'\n'
    (args.output / leaf).write_bytes(report)
    sources = (Path(__file__), FEATURE_PATH, ADAPTER_PATH, REPLAY_PATH, MATCHED['KERNEL'])
    receipt = {'state': 'recomputed_feature_lineage_to_matched_replay_verified_artificial_only',
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'scope': FIXTURE_SCOPE,
               'deterministic_check_groups_passed': len(detail['checks']), 'checks': list(detail['checks']),
               'artificial_decisions_per_replay': len(detail['exact_order_replay']['decisions']),
               'source_files_sha256': {str(path): digest(path.read_bytes()) for path in sources},
               'files_sha256': {leaf: digest(report)}, 'market_inputs_read': 0, 'market_labels_read': 0,
               'model_fits': 0, 'market_forecasts': 0, 'inference_api_calls': 0, 'formal_protocol_frozen': False,
               'limits': ['Pinned synthetic code, externally supplied artificial calibration and scheduled fixtures only.',
                          'Lineage admission checks claims against nominated evidence. It does not establish authentic historical receipt or choose an event, feature, calibration or release policy.']}
    (args.output / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(f'{len(detail["checks"])} artificial check groups passed. {args.output / "completion.json"}')


if __name__ == '__main__':
    main()
