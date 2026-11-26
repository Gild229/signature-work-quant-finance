import argparse
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from inspect import getsource
from math import isfinite
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
OUTPUT = ROOT / 'polymarket_feature_lineage_admission_rehearsal_20261126'
ADAPTER_PATH = HERE / '117_preflight_polymarket_matched_kalman_adapter.py'
LINEAGE_PATH = HERE / '135_register_polymarket_date_access_lineage.py'
ADAPTER = runpy.run_path(str(ADAPTER_PATH))
require, digest, canonical, fingerprint, utc = (ADAPTER[key] for key in
                                                  ('require', 'digest', 'serialized', 'fingerprint', 'time_utc'))
SCOPE = 'artificial_feature_and_calibration_lineage'
FEATURE_NAMES = ['fixture_count', 'fixture_total']


def fixture_transform(rows, ids):
    selected = {item: [] for item in ids}
    for row in rows:
        selected[row['condition_id']].append(row['artificial_value'])
    return [[float(len(selected[item])), float(sum(selected[item]))] for item in ids]


def verified_bytes(raw, expected, purpose):
    data = ADAPTER['verified_object'](raw, expected, purpose)
    require(raw == canonical(data), f'Noncanonical evidence: {purpose}')
    return data


def names(values):
    require(type(values) is list and bool(values) and all(type(value) is str and value for value in values)
            and len(set(values)) == len(values), 'invalid_order_or_membership')
    return values


def admitted_prefix(packet):
    require(packet['scope'] == SCOPE and type(packet['event_group']) is str and packet['event_group'], 'invalid_fixture_packet')
    cutoff = utc(packet['cutoff_utc'])
    ids = names(packet['condition_ids'])
    rows, last, seen = [], None, set()
    for row in packet['observations']:
        received = utc(row['received_at_utc'])
        if received >= cutoff:
            continue
        require(set(row) == {'ordinal', 'condition_id', 'venue_at_utc', 'received_at_utc', 'artificial_value'}
                and type(row['ordinal']) is int and row['ordinal'] > 0 and row['condition_id'] in ids
                and type(row['artificial_value']) in (int, float) and isfinite(row['artificial_value']),
                'invalid_admitted_observation')
        coord = received, row['ordinal']
        require(utc(row['venue_at_utc']) <= received and (last is None or last < coord)
                and row['ordinal'] not in seen, 'invalid_admitted_clock_or_order')
        rows.append(dict(row))
        last = coord
        seen.add(row['ordinal'])
    return {'scope': SCOPE, 'event_group': packet['event_group'], 'cutoff_utc': cutoff.isoformat(),
            'condition_ids': ids, 'observations': rows}


def compute_matrix(packet, prefix_sha256, transform_sha256):
    prefix = admitted_prefix(packet)
    require(fingerprint(prefix) == prefix_sha256, 'admitted_prefix_digest_mismatch')
    source = getsource(fixture_transform).encode()
    require(digest(source) == transform_sha256, 'transform_source_digest_mismatch')
    loaded = {}
    exec(compile(source, str(Path(__file__).resolve()), 'exec'), loaded)
    matrix = loaded['fixture_transform'](prefix['observations'], prefix['condition_ids'])
    return {'scope': SCOPE, 'event_group': prefix['event_group'], 'cutoff_utc': prefix['cutoff_utc'],
            'admitted_prefix_sha256': prefix_sha256, 'transform_sha256': transform_sha256,
            'condition_ids': prefix['condition_ids'], 'feature_names_in_order': FEATURE_NAMES,
            'features': matrix, 'matrix_sha256': fingerprint(matrix)}


def admit_matrix(packet, declared, prefix_sha256, transform_sha256):
    trusted = compute_matrix(packet, prefix_sha256, transform_sha256)
    require(declared == trusted, 'matrix_does_not_match_recomputed_ordered_prefix')
    return trusted


def admit_calibration(plan_bytes, plan_sha256, evidence_bytes, evidence_sha256, trusted_transform_sha256):
    plan = verified_bytes(plan_bytes, plan_sha256, 'artificial calibration membership approval')
    evidence = verified_bytes(evidence_bytes, evidence_sha256, 'artificial calibration lineage')
    require(plan['scope'] == evidence['scope'] == SCOPE and evidence['plan_sha256'] == plan_sha256
            and plan['transform_sha256'] == evidence['transform_sha256'] == trusted_transform_sha256
            and plan['feature_names_in_order'] == evidence['feature_names_in_order'] == FEATURE_NAMES,
            'lineage_not_bound_to_approved_transform_and_order')
    approved = names(plan['approved_calibration_event_order'])
    excluded = set(names(plan['excluded_evaluation_event_groups']))
    excluded_dependencies = set(names(plan['excluded_evaluation_dependence_groups']))
    rows = evidence['training_units']
    dependencies = names([row['dependence_group'] for row in rows])
    require([row['event_group'] for row in rows] == approved and not set(approved) & excluded
            and not set(dependencies) & excluded_dependencies and dependencies == plan['approved_calibration_dependence_order'],
            'training_membership_or_dependence_not_eligible')
    calibrated, evaluation = map(utc, (evidence['calibration_completed_at_utc'], plan['first_evaluation_cutoff_utc']))
    require(calibrated < evaluation, 'calibration_not_complete_before_evaluation')
    released_groups = []
    for row in rows:
        require(row['study_role'] == 'approved_calibration' and row['eligibility'] is True
                and row['feature_capture_sha256'] == plan['feature_evidence_by_event'][row['event_group']]
                and row['label_receipt_sha256'] == plan['label_evidence_by_event'][row['event_group']],
                'training_unit_not_independently_admitted')
        feature_receipt, event_cutoff, maturity, label_receipt = (utc(row[key]) for key in
            ('last_feature_received_at_utc', 'event_cutoff_utc', 'label_mature_at_utc', 'last_label_received_at_utc'))
        require(feature_receipt < event_cutoff < maturity <= label_receipt < calibrated,
                'training_unit_unavailable_on_admitted_clock')
        released_groups.append(row['event_group'])
    return {'scope': SCOPE, 'plan_sha256': plan_sha256, 'evidence_sha256': evidence_sha256,
            'calibration_completed_at_utc': calibrated.isoformat(), 'admitted_training_groups': released_groups,
            'first_evaluation_cutoff_utc': evaluation.isoformat(), 'calibration_fitted_by_rehearsal': False}


def ts(hour):
    return datetime(2000, 1, 1, hour, tzinfo=UTC).isoformat()


def artificial_checks():
    def row(ordinal, condition, venue, receipt, value):
        return {'ordinal': ordinal, 'condition_id': condition, 'venue_at_utc': ts(venue),
                'received_at_utc': ts(receipt), 'artificial_value': value}

    packet = {'scope': SCOPE, 'event_group': 'fixture_current', 'cutoff_utc': ts(5),
              'condition_ids': ['B', 'A'], 'observations': [row(1, 'A', 1, 2, 2), row(2, 'B', 2, 3, 7),
                                                          row(3, 'A', 1, 5, 900), row(4, 'B', 5, 6, 800)],
              'evaluator_only': {'A': 'fixture_value_never_forwarded'}}
    prefix_sha = fingerprint(admitted_prefix(packet))
    transform_sha = digest(getsource(fixture_transform).encode())
    computed = compute_matrix(packet, prefix_sha, transform_sha)
    mutant = deepcopy(packet)
    for tail in mutant['observations'][2:]:
        tail['artificial_value'], tail['condition_id'] = 99999, 'unknown_suffix_case'
    mutant['evaluator_only'] = {'A': 'changed', 'B': [1, 2]}
    wrong = [[3.0, 5.0], [1.0, 2.0]]
    reordered = packet | {'observations': list(reversed(packet['observations'][:2])) + packet['observations'][2:]}
    modified = deepcopy(packet)
    modified['observations'][0]['artificial_value'] = 3

    older_packet = packet | {'event_group': 'old-fixture', 'cutoff_utc': ts(3), 'observations': [row(5, 'A', 1, 2, 1)]}
    older_feature_sha = fingerprint(admitted_prefix(older_packet))
    older_label_sha = fingerprint({'scope': SCOPE, 'event_group': 'old-fixture', 'fixture_received_at_utc': ts(6)})
    plan = {'scope': SCOPE, 'transform_sha256': transform_sha, 'feature_names_in_order': FEATURE_NAMES,
            'approved_calibration_event_order': ['old-fixture'], 'approved_calibration_dependence_order': ['old-cluster'],
            'excluded_evaluation_event_groups': ['held-fixture'],
            'excluded_evaluation_dependence_groups': ['held-cluster'], 'first_evaluation_cutoff_utc': ts(10),
            'feature_evidence_by_event': {'old-fixture': older_feature_sha},
            'label_evidence_by_event': {'old-fixture': older_label_sha}}
    unit = {'event_group': 'old-fixture', 'dependence_group': 'old-cluster', 'study_role': 'approved_calibration',
            'eligibility': True, 'feature_capture_sha256': older_feature_sha, 'label_receipt_sha256': older_label_sha,
            'last_feature_received_at_utc': ts(2), 'event_cutoff_utc': ts(3), 'label_mature_at_utc': ts(4),
            'last_label_received_at_utc': ts(6)}

    def calibrate(unit=unit, active_plan=plan, calibrated=ts(8), trusted_evidence_sha=None):
        plan_bytes = canonical(active_plan)
        plan_sha = digest(plan_bytes)
        lineage = canonical({'scope': SCOPE, 'plan_sha256': plan_sha, 'transform_sha256': transform_sha,
                             'feature_names_in_order': FEATURE_NAMES, 'calibration_completed_at_utc': calibrated,
                             'training_units': [unit]})
        return admit_calibration(plan_bytes, plan_sha, lineage, trusted_evidence_sha or digest(lineage), transform_sha)

    def rejects(expected, work):
        try:
            work()
        except ValueError as error:
            require(str(error) == expected, f'Wrong rejection: {error}')
            return True
        raise AssertionError(f'Missing expected rejection: {expected}')

    calibration = calibrate()
    cases = {
        'recomputed_matrix_matches_ordered_hand_calculation': computed['features'] == [[1., 7.], [1., 2.]]
            and admit_matrix(packet, computed, prefix_sha, transform_sha) == computed,
        'at_and_after_cutoff_and_evaluator_mutation_invariant': compute_matrix(mutant, prefix_sha, transform_sha) == computed,
        'rehashing_incorrect_matrix_is_insufficient': rejects('matrix_does_not_match_recomputed_ordered_prefix',
            lambda: admit_matrix(packet, computed | {'features': wrong, 'matrix_sha256': fingerprint(wrong)}, prefix_sha, transform_sha)),
        'swapped_feature_rows_rejected': rejects('matrix_does_not_match_recomputed_ordered_prefix',
            lambda: admit_matrix(packet, computed | {'condition_ids': ['A', 'B']}, prefix_sha, transform_sha)),
        'admitted_order_mutation_rejected': rejects('invalid_admitted_clock_or_order',
            lambda: compute_matrix(reordered, prefix_sha, transform_sha)),
        'admitted_value_mutation_rejected_against_pin': rejects('admitted_prefix_digest_mismatch',
            lambda: compute_matrix(modified, prefix_sha, transform_sha)),
        'wrong_implementation_pin_rejected': rejects('transform_source_digest_mismatch',
            lambda: compute_matrix(packet, prefix_sha, 'b' * 64)),
        'approved_earlier_lineage_admitted': calibration['admitted_training_groups'] == ['old-fixture'],
        'self_rehashed_unapproved_event_rejected': rejects('training_membership_or_dependence_not_eligible',
            lambda: calibrate(unit | {'event_group': 'unapproved'})),
        'heldout_group_and_alias_rejected': rejects('training_membership_or_dependence_not_eligible',
            lambda: calibrate(unit | {'event_group': 'held-fixture'}, plan | {'approved_calibration_event_order': ['held-fixture']}))
            and rejects('training_membership_or_dependence_not_eligible', lambda: calibrate(unit | {'dependence_group': 'held-cluster'})),
        'unknown_eligibility_rejected': rejects('training_unit_not_independently_admitted',
            lambda: calibrate(unit | {'eligibility': None})),
        'self_asserted_session_receipt_rejected': rejects('training_unit_not_independently_admitted',
            lambda: calibrate(unit | {'label_receipt_sha256': 'b' * 64})),
        'feature_received_at_own_cutoff_rejected': rejects('training_unit_unavailable_on_admitted_clock',
            lambda: calibrate(unit | {'last_feature_received_at_utc': ts(3)})),
        'label_receipt_at_calibration_cutoff_rejected': rejects('training_unit_unavailable_on_admitted_clock',
            lambda: calibrate(unit | {'last_label_received_at_utc': ts(8)})),
        'backdated_calibration_rejected': rejects('training_unit_unavailable_on_admitted_clock',
            lambda: calibrate(calibrated=ts(5))),
        'evaluation_time_calibration_rejected': rejects('calibration_not_complete_before_evaluation',
            lambda: calibrate(calibrated=ts(10))),
        'wrong_independent_evidence_pin_rejected': rejects('Independent digest approval required: artificial calibration lineage',
            lambda: calibrate(trusted_evidence_sha='b' * 64)),
    }
    require(all(cases.values()), 'artificial_lineage_checks_failed')
    return {'checks': cases, 'admitted_feature_result': computed, 'admitted_calibration_lineage': calibration}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    require(not args.output.exists(), 'output_already_exists')
    detail = artificial_checks()
    args.output.mkdir()
    report_path = args.output / 'artificial_feature_lineage_checks.json'
    report = canonical(detail) + b'\n'
    report_path.write_bytes(report)
    sources = (Path(__file__), ADAPTER_PATH, LINEAGE_PATH)
    receipt = {'state': 'feature_recomputation_and_calibration_lineage_admission_verified_artificial_only',
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'scope': SCOPE,
               'deterministic_checks_passed': len(detail['checks']), 'checks': list(detail['checks']),
               'synthetic_transform_sha256': detail['admitted_feature_result']['transform_sha256'],
               'source_files_sha256': {str(path): sha256(path.read_bytes()).hexdigest() for path in sources},
               'files_sha256': {report_path.name: digest(report)}, 'financial_features_selected': 0,
               'market_inputs_read': 0, 'market_labels_read': 0, 'models_fit': 0, 'formal_protocol_frozen': False,
               'limits': ['The fixture runs only local pinned synthetic transform code. No approved market transform was run.',
                          'Lineage admission checks shape, external digest bindings and claimed timestamp ordering. It cannot authenticate human approval, actual receipt, source truth or historical holdout eligibility.']}
    (args.output / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(f'{len(detail["checks"])} artificial feature and lineage checks passed. {args.output / "completion.json"}')


if __name__ == '__main__':
    main()
