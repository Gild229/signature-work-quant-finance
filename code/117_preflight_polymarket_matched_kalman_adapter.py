from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import ast
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import numpy as np


HERE = Path(__file__).resolve().parent
PROJECT = Path('/Users/lyc1z/Documents/ChatGPT/SW')
ROOT = PROJECT / 'evidence/restart_20261009'
OUTPUT = ROOT / 'polymarket_nov21_24_matched_kalman_input_preflight_20261126'
SHARED = ROOT / 'polymarket_nov21_24_shared_development_events_20261126'
TRANSPORT = ROOT / 'polymarket_nov21_24_shared_market_transport_20261126'
MODEL_SOURCE = ROOT / 'polymarket_kalman_source_domain_20261125'
REPLAY_SOURCE = ROOT / 'polymarket_matched_kalman_replay_20261125'
OLD_CONTROL = ROOT / 'polymarket_matched_fixed_control_20261126'
KERNEL = PROJECT / 'src/user_kalman_kernel.py'
KERNEL_FUNCTIONS = ('kalman_predict_state', 'stable_matrix_solve', 'kalman_measurement_update')
FIXTURE = 'artificial_no_market_data'
MARKET = 'retained_development_market_data'
DATES = ('2026-11-21', '2026-11-22', '2026-11-23', '2026-11-24')
US_ROSTER = ZoneInfo('America/New_York')


def require(predicate, reason):
    if not predicate:
        raise ValueError(reason)


def digest(body):
    return sha256(body).hexdigest()


def serialized(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(',', ':')).encode()


def fingerprint(value):
    return digest(serialized(value))


def checked(path, expected, bindings):
    body = path.read_bytes()
    require(digest(body) == expected, f'Changed receipt-bound item: {path}')
    bindings[str(path)] = expected
    return body


def receipt(directory, bindings):
    path = directory / 'completion.json'
    body = path.read_bytes()
    bindings[str(path)] = digest(body)
    return json.loads(body)


def bound(directory, name, bindings):
    manifest = receipt(directory, bindings)
    return checked(directory / name, manifest['files_sha256'][name], bindings)


def time_utc(value):
    moment = datetime.fromisoformat(value)
    require(moment.utcoffset() == timedelta(0), 'Expected explicit UTC time')
    return moment.astimezone(UTC)


def assigned(tree):
    return {node.targets[0].id: node.value for node in tree.body if isinstance(node, ast.Assign)
            and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)}


def literal_feature_lists(tree):
    values = assigned(tree)
    feature_sets = values['FEATURE_SET_COLUMNS']
    choices = {ast.literal_eval(key): entry.id for key, entry in zip(feature_sets.keys, feature_sets.values, strict=True)}

    def read_list(name):
        columns = []
        for term in values[name].elts:
            if isinstance(term, ast.Starred):
                expand = term.value
                if isinstance(expand, ast.Name):
                    columns.extend(read_list(expand.id))
                else:
                    require(isinstance(expand, ast.Subscript) and isinstance(expand.slice, ast.Slice),
                            'Unsupported archived feature expansion')
                    limits = [ast.literal_eval(bound) if bound is not None else None
                              for bound in (expand.slice.lower, expand.slice.upper, expand.slice.step)]
                    columns.extend(read_list(expand.value.id)[slice(*limits)])
            else:
                columns.append(ast.literal_eval(term))
        require(len(set(columns)) == len(columns) and all(isinstance(name, str) and name for name in columns),
                'Invalid archived feature order')
        return columns

    return {name: (symbol, read_list(symbol)) for name, symbol in choices.items()}


def kernel_provenance(bindings):
    domain = json.loads(bound(MODEL_SOURCE, 'model_domain.json', bindings))
    notes = json.loads(bound(MODEL_SOURCE, 'adaptation_review_notes.json', bindings))
    source_receipt = receipt(MODEL_SOURCE, bindings)
    replay_receipt = receipt(REPLAY_SOURCE, bindings)
    control_receipt = receipt(OLD_CONTROL, bindings)
    archived_provenance = PROJECT / 'evidence/local_sources.json'
    provenance_raw = archived_provenance.read_bytes()
    bindings[str(archived_provenance)] = digest(provenance_raw)
    provenance = json.loads(provenance_raw)
    original, = [row for row in provenance['sources'] if Path(row['snapshot_path']).name == 'kalman_price_volume_model.py']
    kernel_sha = domain['portable_kernel_sha256']
    require(kernel_sha == provenance['kernel_sha256'] == replay_receipt['numerical_kernel_sha256']
            and original['sha256'] == domain['private_source_sha256']
            and provenance['upstream_git_commit'] == domain['upstream_archive_commit'], 'Conflicting student source provenance')
    original_ast = ast.parse(checked(PROJECT / original['snapshot_path'], original['sha256'], bindings))
    portable_ast = ast.parse(checked(KERNEL, kernel_sha, bindings))

    def kernel_definitions(tree):
        return {node.name: ast.dump(node) for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name in KERNEL_FUNCTIONS}

    definitions = kernel_definitions(portable_ast)
    require(definitions == kernel_definitions(original_ast) and set(definitions) == set(KERNEL_FUNCTIONS)
            and set(definitions) == set(source_receipt['source_functions_ast_equal']), 'Portable numerical functions changed')
    orders = literal_feature_lists(original_ast)
    historic_audit = PROJECT / notes['source_audit']
    historic = historic_audit.read_bytes()
    bindings[str(historic_audit)] = digest(historic)
    history = json.loads(historic)
    require(history['source_sha256'] == original['sha256'] and all(
        history['current_feature_lists'][symbol] == features for symbol, features in orders.values()),
        'Archived feature order disagrees with independent local audit')
    replay_path = Path(replay_receipt['runner'])
    checked(replay_path, replay_receipt['runner_sha256'], bindings)
    old_39 = HERE / '39_run_polymarket_kalman_development.py'
    old_control_path = Path(control_receipt['runner'])
    source_39 = checked(old_39, control_receipt['source_files_sha256'][str(old_39)], bindings)
    checked(old_control_path, control_receipt['runner_sha256'], bindings)
    old_initial = ast.literal_eval(assigned(ast.parse(source_39))['INITIAL_BETA'])
    require(old_initial == control_receipt['fixed_initial_coefficients'], '39 and 54 fixed source vectors differ')
    return runpy.run_path(str(replay_path)), {
        'kernel_sha256': kernel_sha,
        'original_snapshot_sha256': original['sha256'],
        'original_archive_commit': domain['upstream_archive_commit'],
        'ast_equal_numerical_functions': list(KERNEL_FUNCTIONS),
        'source_feature_order_pins': {name: {'source_symbol': symbol, 'count': len(features),
                                             'ordered_columns_sha256': fingerprint(features)}
                                      for name, (symbol, features) in orders.items()},
        'old_39_54': {'case_count': control_receipt['cases'], 'event_groups': control_receipt['event_groups'],
                      'prior_fixed_vector': old_initial,
                      'raw_proxy_feature_order': ['constant', 'event_price_reported_notional_weighted',
                                                  'clipped signed_reported_notional divided by total_reported_notional'],
                      'response': 'next occupied-second observed Yes trade-price proxy',
                      'same_sign_or_estimand_as_current_market_rows_established': False},
    }


@dataclass(frozen=True)
class BoundPacket:
    body: bytes
    scope: str

    @property
    def sha256(self):
        return digest(self.body)

    def read(self):
        return json.loads(self.body)


def load_market_packets(bindings=None):
    if bindings is None:
        bindings = {}
    shared_receipt = receipt(SHARED, bindings)
    transport_receipt = receipt(TRANSPORT, bindings)
    checked(HERE / '83_index_polymarket_shared_development_events.py', shared_receipt['runner_sha256'], bindings)
    checked(HERE / '85_prepare_polymarket_four_event_market_transport.py', transport_receipt['runner_sha256'], bindings)
    adapter = HERE / '82_export_polymarket_shared_market_transport.py'
    checked(adapter, transport_receipt['dependency_sha256'][str(adapter)], bindings)
    transport_adapter = runpy.run_path(str(adapter))
    events = json.loads(bound(SHARED, 'event_index.json', bindings))['events']
    conditions = json.loads(bound(SHARED, 'condition_coverage.json', bindings))
    transports = json.loads(bound(TRANSPORT, 'transport_and_capacity_by_event.json', bindings))
    require(shared_receipt['development_only'] is True and not shared_receipt['outcome_fields_read']
            and not shared_receipt['formal_evaluation_selected'] and not transport_receipt['formal_test_selected']
            and not transport_receipt['settlement_outcomes_read'], 'Incompatible 83/85 development scope')
    require(tuple(row['event_date_et'] for row in events) == tuple(row['event_date_et'] for row in transports) == DATES,
            'Exact development event order changed')
    collected, results = [], []
    seen_tokens, seen_conditions = set(), set()
    for event, transport in zip(events, transports, strict=True):
        day = event['event_date_et']
        packet_path, transport_path = (Path(value) for value in (event['packet_path'], transport['transport_path']))
        packet = BoundPacket(checked(packet_path, event['packet_sha256'], bindings), MARKET)
        market = packet.read()
        encoded = json.loads(checked(transport_path, transport['transport_sha256'], bindings))
        require(transport_receipt['input_files_sha256'][str(packet_path)] == packet.sha256 == transport['source_packet_sha256']
                and (transport_receipt['files_sha256'].get(transport_path.name)
                     or transport_receipt['input_files_sha256'].get(str(transport_path))) == transport['transport_sha256'],
                'Exact transport or input not bound to receipt')
        expected = {row['condition_id']: row for row in conditions if row['event_date_et'] == day}
        roster = {row['condition_id']: row for row in market['conditions']}
        require(event['precutoff_status'] == 'complete_projection'
                and market['event_date_et'] == encoded['event_date_et'] == day
                and market['event_group'] == encoded['event_group'] == event['event_group']
                and market['decision_time_utc'] == encoded['cutoff_exclusive_utc'] == event['decision_time_utc']
                and market['start_inclusive_utc'] == encoded['window_start_utc'] == event['start_inclusive_utc']
                and len(market['conditions']) == len(roster) == len(expected) == len(encoded['conditions']) == 11
                and market['conditions'] == encoded['conditions'] and set(roster) == set(expected), 'Event or roster mismatch')
        for condition, row in roster.items():
            tokens = {row['yes_asset_id'], row['no_asset_id']}
            require(condition not in seen_conditions and len(tokens) == 2 and not tokens & seen_tokens
                    and all(expected[condition][field] == row[field] for field in ('strike_usdt', 'yes_asset_id', 'no_asset_id')),
                    'Condition/token identity was not retained')
            seen_conditions.add(condition)
            seen_tokens.update(tokens)
        cutoff, start = map(time_utc, (market['decision_time_utc'], market['start_inclusive_utc']))
        require(cutoff.astimezone(US_ROSTER).isoformat() == day + 'T06:00:00-05:00' and cutoff - start == timedelta(hours=6),
                'Wrong development information window')
        rows = market['observations']
        reduced = [tuple(row[key] for key in transport_adapter['SOURCE_FIELDS']) for row in rows]
        require(list(transport_adapter['market_rows'](encoded)) == reduced
                and len(rows) == event['observed_trade_rows'] == transport['trade_observations'], 'Ordered raw-trade roundtrip mismatch')
        archive_ids = set()
        last_received = start
        for row in rows:
            condition = roster[row['condition_id']]
            venue, received = map(time_utc, (row['venue_at_utc'], row['received_at_utc']))
            key = tuple(row[item] for item in ('hour_utc', 'archive_file', 'manifest_generation', 'row_ordinal'))
            require(key not in archive_ids and row['token_side'] in {'yes', 'no'}
                    and condition[f"{row['token_side']}_asset_id"] == row['asset_id']
                    and condition['strike_usdt'] == row['strike_usdt'] and start <= venue <= received < cutoff
                    and received >= last_received and received - venue == timedelta(milliseconds=row['recv_lag_ms'])
                    and received.strftime('%Y-%m-%dT%H') == row['hour_utc'], 'Archived row clocks or lineage changed')
            archive_ids.add(key)
            last_received = received
        collected.append(packet)
        results.append({'event_date_et': day, 'event_group': event['event_group'], 'cutoff_exclusive_utc': cutoff.isoformat(),
                        'start_inclusive_utc': start.isoformat(), 'condition_ids_in_source_order': list(roster),
                        'transport_observations_matched': len(rows), 'raw_archive_records_preserved': len(archive_ids),
                        'packet_path': str(packet_path), 'packet_sha256': packet.sha256,
                        'transport_path': str(transport_path), 'transport_sha256': transport['transport_sha256']})
    require(sum(row['raw_archive_records_preserved'] for row in results) == transport_receipt['observations_roundtrip_verified']
            and len(seen_conditions) == shared_receipt['conditions'], 'Roundtrip coverage summary mismatch')
    return collected, results


def verified_object(raw, expected_sha256, purpose):
    require(isinstance(raw, bytes) and expected_sha256 is not None and digest(raw) == expected_sha256,
            f'Independent digest approval required: {purpose}')
    body = json.loads(raw)
    require(isinstance(body, dict), f'Expected approval or evidence object: {purpose}')
    return body


class ReviewedMatchedPair:
    def __init__(self, replay, kernel_sha256, *, approved_spec_bytes, approved_spec_sha256, transform_source_bytes,
                 calibration_bytes):
        spec = verified_object(approved_spec_bytes, approved_spec_sha256, 'student specification')
        name_fields = ('student_revision_ref', 'estimand_id', 'estimand_definition', 'response_unit',
                       'label_availability_rule', 'transform_version', 'delay_and_update_policy')
        require(spec['scope'] in (FIXTURE, MARKET) and all(isinstance(spec.get(key), str) and spec[key].strip()
                                                        for key in name_fields), 'Explicit student model choices required')
        required_authorization = 'student_explicitly_reviewed' if spec['scope'] == MARKET else 'artificial_fixture_only'
        require(spec.get('authorization_purpose') == required_authorization, 'Wrong student approval scope')
        require(spec['kernel_sha256'] == kernel_sha256 and isinstance(transform_source_bytes, bytes)
                and len(transform_source_bytes) > 0 and digest(transform_source_bytes) == spec['transform_sha256'],
                'Wrong kernel or unbound market-to-feature code')
        calibration = verified_object(calibration_bytes, spec['calibration_sha256'], 'paired calibration')
        order = replay['names'](spec['feature_names_in_order'], 'student feature order')
        require(tuple(calibration['feature_names']) == order and calibration['estimand_id'] == spec['estimand_id'],
                'Calibration does not match the declared feature order and estimand')
        columns = ('initial_beta', 'initial_covariance', 'observation_variance', 'robust_update',
                   'robust_z_threshold', 'min_robust_weight', 'calibrated_before_utc')
        settings = replay['Settings'](feature_names=order, **{key: calibration[key] for key in columns})
        self.replay, self.feature_order, self.spec, self.spec_sha = replay, order, spec, approved_spec_sha256
        self.transforms_by_event = {}
        self.engine = replay['Replay'](settings, KERNEL, kernel_sha256)

    def decision(self, packet, design):
        require(isinstance(packet, BoundPacket) and packet.scope == self.spec['scope'], 'Artifact from different approval scope')
        observed = packet.read()
        group, cutoff = observed['event_group'], observed['decision_time_utc']
        condition_ids = tuple(row['condition_id'] for row in observed['conditions'])
        order = self.feature_order
        bindings = {'event_group': group, 'decision_cutoff_utc': cutoff, 'input_packet_sha256': packet.sha256,
                    'student_spec_sha256': self.spec_sha, 'transform_sha256': self.spec['transform_sha256'],
                    'estimand_id': self.spec['estimand_id'], 'condition_ids': list(condition_ids), 'feature_names_in_order': list(order)}
        require(all(design.get(key) == value for key, value in bindings.items()), 'Feature artifact does not bind to exact ordered input and estimand')
        features = self.replay['numeric_array'](design['features'], (len(condition_ids), len(order)), 'source feature tensor')
        require(design['matrix_sha256'] == fingerprint(features.tolist()), 'Feature tensor digest changed')
        item = self.replay['Decision'](group, design['dependence_group'], cutoff, design['outcome_not_before_utc'],
                                       condition_ids, features, order)
        return item, design['matrix_sha256']

    def verified_release(self, raw, independently_verified_sha256, cutoff):
        evidence = verified_object(raw, independently_verified_sha256, 'label availability')
        independent = 'independent_label_receipt_verified' if self.spec['scope'] == MARKET else 'artificial_label_receipt_verified'
        require(evidence.get('verification_basis') == independent and evidence.get('scope') == self.spec['scope']
                and evidence.get('estimand_id') == self.spec['estimand_id']
                and evidence.get('student_spec_sha256') == self.spec_sha, 'Unknown label verification scope or estimand')
        group = evidence['event_group']
        require(group in self.transforms_by_event and evidence['source_feature_matrix_sha256'] == self.transforms_by_event[group],
                'Label release did not bind to a previously issued feature tensor')
        require(time_utc(evidence['available_at_utc']) < time_utc(cutoff), 'Label not strictly available before consumer cutoff')
        return self.replay['Release'](group, evidence['available_at_utc'], evidence['verification_basis'], independently_verified_sha256,
                                      evidence['condition_ids'], evidence['observations'], evidence['sample_weights'], evidence['process_variance'])

    def issue(self, packet, design, label_evidence_artifacts):
        decision, matrix_sha = self.decision(packet, design)
        releases = [self.verified_release(raw, sha, decision.cutoff_utc) for raw, sha in label_evidence_artifacts]
        result = self.engine.forecast(decision, releases)
        self.transforms_by_event[decision.event_group] = matrix_sha
        return {**result, 'matched_arm_feature_matrix_sha256': matrix_sha, 'student_spec_sha256': self.spec_sha,
                'score_unit': self.spec['response_unit'], 'evidence_truth_authenticated_by_adapter': False}


def artificial_replay(replay, kernel_sha):
    fixture_code = b'Artificial fixture matrix only, no financial feature'
    order = ['artificial_constant', 'artificial_coordinate']
    calibration = serialized({'feature_names': order, 'estimand_id': 'artificial_response',
                              'initial_beta': [0.25, 0.0], 'initial_covariance': [[4.0, 0.0], [0.0, 4.0]],
                              'observation_variance': 4.0, 'robust_update': False, 'robust_z_threshold': 1.0,
                              'min_robust_weight': 0.5, 'calibrated_before_utc': '2000-01-01T00:00:00+00:00'})
    spec = serialized({'scope': FIXTURE, 'authorization_purpose': 'artificial_fixture_only', 'student_revision_ref': 'fictional fixture',
                       'estimand_id': 'artificial_response', 'estimand_definition': 'test scalar fixture',
                       'response_unit': 'artificial units', 'label_availability_rule': 'fixture observation clock',
                       'transform_version': 'fixture-v1', 'delay_and_update_policy': 'fixture uses supplied order and a strict cutoff',
                       'kernel_sha256': kernel_sha, 'transform_sha256': digest(fixture_code),
                       'calibration_sha256': digest(calibration), 'feature_names_in_order': order})
    spec_sha = digest(spec)

    def instance(**override):
        arguments = {'approved_spec_bytes': spec, 'approved_spec_sha256': spec_sha,
                     'transform_source_bytes': fixture_code, 'calibration_bytes': calibration, **override}
        return ReviewedMatchedPair(replay, kernel_sha, **arguments)

    def event(group, hour, feature_rows):
        cutoff = datetime(2000, 1, 1, hour, tzinfo=UTC)
        ids = [group + '-one', group + '-two']
        packet = BoundPacket(serialized({'event_group': group, 'decision_time_utc': cutoff.isoformat(),
                                        'conditions': [{'condition_id': identifier} for identifier in ids]}), FIXTURE)
        return packet, {'event_group': group, 'decision_cutoff_utc': cutoff.isoformat(), 'input_packet_sha256': packet.sha256,
                        'student_spec_sha256': spec_sha, 'transform_sha256': digest(fixture_code), 'estimand_id': 'artificial_response',
                        'condition_ids': ids, 'feature_names_in_order': order, 'features': feature_rows,
                        'matrix_sha256': fingerprint(feature_rows), 'dependence_group': 'cluster-' + group,
                        'outcome_not_before_utc': (cutoff + timedelta(minutes=30)).isoformat()}

    first, second, third, fourth = (event(group, hour, [[1.0, 0.0], [1.0, 1.0]])
                                    for group, hour in zip('ABCD', (1, 2, 3, 4), strict=True))
    pair = instance()
    initial = pair.issue(*first, [])
    require(initial['online_scores'] == initial['fixed_scores'], 'Artificial arms differ before any update')
    raw_label = serialized({'scope': FIXTURE, 'verification_basis': 'artificial_label_receipt_verified', 'event_group': 'A',
                            'estimand_id': 'artificial_response', 'student_spec_sha256': spec_sha,
                            'source_feature_matrix_sha256': first[1]['matrix_sha256'],
                            'available_at_utc': '2000-01-01T02:00:00+00:00', 'condition_ids': list(reversed(first[1]['condition_ids'])),
                            'observations': [2.0, 1.0], 'sample_weights': None, 'process_variance': 0.0})
    exact = raw_label, digest(raw_label)
    changed_order = {**second[1], 'feature_names_in_order': list(reversed(order))}
    changed_values = {**second[1], 'features': [[10.0, 0.0], [1.0, 1.0]]}
    rejections = []

    def rejects(name, work):
        try:
            work()
        except ValueError:
            rejections.append(name)
        else:
            raise ValueError(f'Artificial guard failed: {name}')

    rejects('missing_student_approval_digest', lambda: instance(approved_spec_sha256=None))
    rejects('wrong_transform_source_bytes', lambda: instance(transform_source_bytes=b'other'))
    rejects('market_packet_under_artificial_approval', lambda: pair.issue(BoundPacket(second[0].body, MARKET), second[1], []))
    rejects('feature_order_change', lambda: pair.issue(second[0], changed_order, []))
    rejects('unbound_feature_tensor', lambda: pair.issue(second[0], changed_values, []))
    rejects('missing_independent_label_evidence_digest', lambda: pair.issue(*second, [(raw_label, None)]))
    rejects('label_exactly_at_consumer_cutoff', lambda: pair.issue(*second, [exact]))
    waiting = pair.issue(*second, [])
    admitted = pair.issue(*third, [exact])
    require(waiting['fixed_scores'] == waiting['online_scores'] and len(admitted['updates']) == 1
            and admitted['fixed_scores'] == initial['fixed_scores'] and admitted['online_scores'] != admitted['fixed_scores']
            and admitted['matched_arm_feature_matrix_sha256'] == third[1]['matrix_sha256'], 'Incorrect fixed/online paired result')
    rejects('same_label_group_cannot_update_twice', lambda: pair.issue(*fourth, [exact]))
    return {'scope': FIXTURE, 'artificial_rejections': rejections,
            'artificial_validation': ['shared_design_and_same_initial_state', 'equal_cutoff_release_rejected_then_admitted_later',
                                      'fixed_scores_invariant_under_an_online_update', 'once_only_source_group_admission'],
            'first_online_update_artificial': admitted['updates'][0], 'original_market_packet_used_for_replay': False}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    bindings = {}
    replay, provenance = kernel_provenance(bindings)
    _, per_event = load_market_packets(bindings)
    tests = artificial_replay(replay, provenance['kernel_sha256'])
    with TemporaryDirectory(dir=ROOT) as stage:
        path = Path(stage) / OUTPUT.name
        path.mkdir()
        artifacts = {'kernel_and_feature_order_pins.json': provenance, 'event_market_compatibility.json': per_event,
                     'artificial_matched_pair_checks.json': tests,
                     'student_decision_status.json': dict.fromkeys(('market_to_feature_transform', 'model_estimand_and_response',
                                                                 'feature_order_for_polymarket', 'calibration_and_weights',
                                                                 'outcome_maturity_and_actual_label_availability', 'action_mapping'))}
        hashes = {}
        for name, body in artifacts.items():
            data = (json.dumps(body, indent=2, sort_keys=True) + '\n').encode()
            (path / name).write_bytes(data)
            hashes[name] = digest(data)
        result = {'status': 'market_ledger_preflight_completed_matched_replay_artificial_only',
                  'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                  'runner_sha256': digest(Path(__file__).read_bytes()), 'files_sha256': hashes, 'input_files_sha256': bindings,
                  'events': len(per_event), 'conditions': sum(len(row['condition_ids_in_source_order']) for row in per_event),
                  'raw_archive_observations_preserved': sum(row['raw_archive_records_preserved'] for row in per_event),
                  'value_and_order_matched_compact_observations': sum(row['transport_observations_matched'] for row in per_event),
                  'artificial_checks': len(tests['artificial_rejections']) + len(tests['artificial_validation']),
                  'observed_market_feature_tensors_built': 0, 'observed_market_model_fits': 0, 'observed_market_forecasts': 0,
                  'actual_labels_read': 0, 'network_calls': 0, 'orders_placed': 0, 'market_returns_computed': False,
                  'limits': ['The numerical kernel is authenticated to its private snapshot and source order pins. This does not identify a supervised market adaptation or certify the original entire trading system.',
                             'The same raw packets are retained with reversible compact market values. Archive receive time and reported side are source fields; research-consumer time and authentic trade-side semantics are not assumed.',
                             'A future paired run accepts an explicitly student-approved hash-bound specification, separate calibration and exact ordered transform output. Independent authentication of approval, transform causality and label availability must be supplied outside the adapter. No model decision was selected here.',
                             'Replay 28 produces unbounded raw scores from shared tensors. Historical 39/54 next-observed-price proxies are separately scoped and do not define the new transform, settling labels, trading positions or costs.']}
        (path / 'completion.json').write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
        path.rename(OUTPUT)
    print(f"{len(per_event)} events, {result['conditions']} conditions, {result['raw_archive_observations_preserved']} original rows, "
          f"{result['artificial_checks']} artificial checks; actual model runs=0")


if __name__ == '__main__':
    main()
