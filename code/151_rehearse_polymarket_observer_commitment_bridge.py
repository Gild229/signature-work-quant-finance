import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
DEFAULT_OUTPUT = ROOT / 'polymarket_observer_commitment_bridge_rehearsal_20261126'
BOOK_PATH = HERE / '130_build_polymarket_shared_observed_book_asof.py'
ACTION_PATH = HERE / '99_gate_polymarket_method_action_commitments.py'
BOOK = runpy.run_path(str(BOOK_PATH))
ACTION = runpy.run_path(str(ACTION_PATH))
OBSERVER = BOOK['OBSERVER']
ARMS = ACTION['ARMS']
SCOPE = 'artificial_single_recorder_no_market_data'
SESSION = 'synthetic_recorder_session'
EVENT = 'synthetic_observer_bridge_event'
CONDITION = '0x' + '1' * 64
CONDITIONS = {CONDITION: ['1001', '1002']}
TIMES = {'cutoff': 50, 'deadline': 96, 'arrival': 100}
MARKERS = {'predictor_cutoff', 'method_request', 'method_finalized', 'modeled_arrival'}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(body):
    return sha256(body).hexdigest()


def canonical(value):
    return OBSERVER['canonical'](value).encode()


def asset_roster(conditions):
    roster = {asset: condition for condition, assets in conditions.items() for asset in assets}
    OBSERVER['validate_roster'](roster)
    require(all(len(assets) == len(set(assets)) == 2 for assets in conditions.values())
            and len(roster) == 2 * len(conditions), 'invalid_native_token_roster')
    return roster


def book_view(journal, session, assets, clock, side_age, silence):
    return BOOK['build_context'](journal, session_id=session, assets=sorted(assets), cutoff_monotonic_ns=clock,
                                 max_side_age_ns=side_age, max_inbound_silence_ns=silence)


def prediction_input(packet_bytes, view, session, event, conditions, cutoff):
    packet = json.loads(packet_bytes, object_pairs_hook=ACTION['unique_dict'])
    require(packet == {'schema': 'artificial_shared_market_packet_v1', 'scope': SCOPE, 'session_id': session,
                       'event_group': event, 'exclusive_cutoff_monotonic_ns': cutoff, 'conditions': conditions},
            'packet_does_not_match_bound_scope_or_roster')
    context = view['context']
    payload = {'market_packet': packet, 'book_context': context}
    return {'predictor_sha256': digest(canonical(payload)), 'market_packet_sha256': digest(packet_bytes),
            'book_context_sha256': view['context_sha256'], 'book_prefix_sha256': context['last_record_before_cutoff']['sha256'],
            'condition_roster_sha256': digest(canonical(conditions))}


def read_commitments(records, identity):
    limits, arms = {}, {arm: {} for arm in ARMS}
    for record in records:
        kind, data = record['kind'], record['payload']
        if kind not in MARKERS:
            continue
        require(isinstance(data, dict) and all(data.get(key) == value for key, value in identity.items()),
                'marker_session_or_event_mismatch')
        if kind in ('predictor_cutoff', 'modeled_arrival'):
            require(data == identity and kind not in limits, 'duplicate_or_expanded_boundary_marker')
            limits[kind] = record
        else:
            arm = data.get('arm')
            hashes = {'request_sha256'} if kind == 'method_request' else {'request_sha256', 'response_sha256'}
            require(arm in arms and kind not in arms[arm] and data.keys() == identity.keys() | {'arm'} | hashes
                    and all(ACTION['valid_hash'](data[key]) for key in hashes), 'invalid_or_duplicate_arm_marker')
            arms[arm][kind] = record
    require(set(limits) == {'predictor_cutoff', 'modeled_arrival'}
            and all(set(markers) == {'method_request', 'method_finalized'} for markers in arms.values()),
            'incomplete_single_recorder_commitment')
    return limits, arms


def verify_arm(arm, submission, records, identity, bindings, conditions, times):
    request_bytes, response_bytes = submission
    asked, finalized = (records[key] for key in ('method_request', 'method_finalized'))
    require(times['cutoff'] < asked['monotonic_ns'] < finalized['monotonic_ns']
            < min(times['deadline'], times['arrival']), 'request_or_finalization_outside_shared_clock')
    request_sha, response_sha = map(digest, (request_bytes, response_bytes))
    require(asked['payload']['request_sha256'] == finalized['payload']['request_sha256'] == request_sha
            and finalized['payload']['response_sha256'] == response_sha, 'committed_artifact_digest_mismatch')
    request, response = (json.loads(raw, object_pairs_hook=ACTION['unique_dict']) for raw in submission)
    method_hash = request.get('method_manifest_sha256')
    expected_request = {'schema': 'artificial_monotonic_action_request_v1', **identity, 'arm': arm, **bindings,
                        'method_manifest_sha256': method_hash, 'outside_context_enabled': False}
    require(request == expected_request and ACTION['valid_hash'](method_hash), 'request_not_bound_to_recomputed_predictor')
    expected_response = {'schema': 'artificial_monotonic_action_response_v1', **identity, 'arm': arm,
                         'request_sha256': request_sha, 'method_manifest_sha256': method_hash}
    require(response.keys() == expected_response.keys() | {'condition_actions'}
            and all(response[key] == value for key, value in expected_response.items())
            and isinstance(response['condition_actions'], list), 'response_not_bound_to_request_or_method')
    actions = ACTION['unique_index']([ACTION['verify_action'](row, conditions) for row in response['condition_actions']],
                                     'condition_id')
    require(actions.keys() == conditions.keys(), 'response_did_not_preserve_full_roster')
    return {'request_sha256': request_sha, 'response_sha256': response_sha, 'method_manifest_sha256': method_hash,
            'requested_monotonic_ns': asked['monotonic_ns'], 'finalized_monotonic_ns': finalized['monotonic_ns'],
            'all_response_rows_are_commitments': all(row['eligible_action_intent'] for row in actions.values())}


def bridge(journal, expected_journal_sha256, packet_bytes, submissions, *, session, event, conditions, times,
           side_age, silence):
    require(digest(journal.read_bytes()) == expected_journal_sha256, 'journal_digest_mismatch')
    require(set(submissions) == set(ARMS) and times['cutoff'] < min(times['deadline'], times['arrival']),
            'invalid_paired_submission_or_schedule')
    roster = asset_roster(conditions)
    records = list(OBSERVER['load_capture'](journal))
    require(records[0]['payload']['session_id'] == session and records[0]['payload']['roster'] == roster,
            'journal_session_or_native_token_roster_mismatch')
    identity = {'session_id': session, 'event_group': event}
    limits, arm_records = read_commitments(records, identity)
    require(limits['predictor_cutoff']['monotonic_ns'] == times['cutoff']
            and limits['modeled_arrival']['monotonic_ns'] == times['arrival'], 'boundary_marker_does_not_match_schedule')
    predictor = book_view(journal, session, roster, times['cutoff'], side_age, silence)
    require(predictor['context']['all_required_native_tokens_have_qualified_local_display'], 'predictor_view_unavailable')
    bindings = prediction_input(packet_bytes, predictor, session, event, conditions, times['cutoff'])
    arms = {arm: verify_arm(arm, submissions[arm], arm_records[arm], identity, bindings, conditions, times) for arm in ARMS}
    require(len({row['method_manifest_sha256'] for row in arms.values()}) == len(ARMS), 'paired_methods_are_identical')
    execution = book_view(journal, session, roster, times['arrival'], side_age, silence)
    qualified = execution['context']['all_required_native_tokens_have_qualified_local_display']
    return {'bindings': bindings, 'arms': arms, 'prediction_view': predictor['context'], 'modeled_arrival_view': execution['context'],
            'modeled_arrival_context_sha256': execution['context_sha256'], 'modeled_arrival_monotonic_ns': times['arrival'],
            'both_finalized_monotonic_ns': max(row['finalized_monotonic_ns'] for row in arms.values()),
            'status': 'paired_commitments_and_modeled_display' if qualified else 'modeled_execution_view_unavailable',
            'paired_display_admitted': qualified and all(row['all_response_rows_are_commitments'] for row in arms.values()),
            'venue_order_arrival_authenticated': False, 'exchange_feed_complete': False, 'orders_executed': 0}


def snapshot(ms, price):
    return OBSERVER['canonical']([{'event_type': 'book', 'asset_id': asset, 'market': CONDITION, 'timestamp': str(ms),
                                  'bids': [{'price': '0.2', 'size': '4'}], 'asks': [{'price': price, 'size': '5'}]}
                                 for asset in CONDITIONS[CONDITION]])


def fixture_journal(path, rows, session=SESSION):
    previous = OBSERVER['HASH_ZERO']
    start = {'schema': OBSERVER['SCHEMA'], 'session_id': session, 'roster': asset_roster(CONDITIONS), 'heartbeat_seconds': 1}
    full = [(10, 'started', start), (20, 'connected', None), (30, 'subscribed', '{}'), *rows,
            (120, 'terminated', {'reason': 'artificial_fixture_complete'})]
    with path.open('wb') as output:
        for index, (ns, kind, payload) in enumerate(sorted(full, key=lambda row: row[0])):
            record = {'local_sequence': index, 'utc_epoch_ns': 10_000 + index, 'monotonic_ns': ns, 'kind': kind,
                      'payload': payload, 'previous_sha256': previous}
            previous = digest(canonical(record))
            output.write(canonical(record | {'sha256': previous}) + b'\n')
    return digest(path.read_bytes())


def fixture_submissions(ident, bindings):
    submissions = {}
    for arm in ARMS:
        method = digest(canonical({'artificial_method': arm}))
        request = canonical({'schema': 'artificial_monotonic_action_request_v1', **ident, 'arm': arm, **bindings,
                             'method_manifest_sha256': method, 'outside_context_enabled': False})
        action = {'condition_id': CONDITION, 'status': 'intentional_flat', 'asset_id': None,
                  'requested_shares': None, 'limit_price': None, 'reason_code': None}
        response = canonical({'schema': 'artificial_monotonic_action_response_v1', **ident, 'arm': arm,
                              'request_sha256': digest(request), 'method_manifest_sha256': method,
                              'condition_actions': [action]})
        submissions[arm] = (request, response)
    return submissions


def fixture_checks(path):
    ident = {'session_id': SESSION, 'event_group': EVENT}
    market = [(40, 'received_text', snapshot(200, '0.6')), (50, 'predictor_cutoff', ident),
              (50, 'received_text', snapshot(201, '0.62')), (85, 'received_text', snapshot(202, '0.64')),
              (100, 'modeled_arrival', ident), (100, 'received_text', snapshot(203, '0.66'))]
    fixture_journal(path, market)
    packet = canonical({'schema': 'artificial_shared_market_packet_v1', 'scope': SCOPE, **ident,
                        'exclusive_cutoff_monotonic_ns': TIMES['cutoff'], 'conditions': CONDITIONS})
    initial = book_view(path, SESSION, asset_roster(CONDITIONS), TIMES['cutoff'], 59, 60)
    bindings = prediction_input(packet, initial, SESSION, EVENT, CONDITIONS, TIMES['cutoff'])
    submissions = fixture_submissions(ident, bindings)

    def commitments(values):
        rows = []
        for arm, start, end in (('agent', 60, 75), ('kalman', 61, 90)):
            request, response = map(digest, values[arm])
            base = {**ident, 'arm': arm, 'request_sha256': request}
            rows.extend(((start, 'method_request', base), (end, 'method_finalized', base | {'response_sha256': response})))
        return rows

    markers = commitments(submissions)

    def run(quotes=market, commits=markers, submitted=submissions, session=SESSION, anchor=None):
        journal_sha = fixture_journal(path, quotes + commits, session)
        return bridge(path, journal_sha if anchor is None else anchor, packet, submitted, session=SESSION,
                      event=EVENT, conditions=CONDITIONS, times=TIMES, side_age=59, silence=60)

    def price(result, key):
        return result[key]['token_views']['1001']['asks'][0][0]

    def move(items, old, new):
        return [(new if ns == old else ns, kind, payload) for ns, kind, payload in items]

    def rejects(expected, work):
        try:
            work()
        except ValueError as error:
            require(str(error) == expected, f'Wrong rejection: {error}')
        else:
            raise AssertionError(f'Missing expected rejection: {expected}')
        return True

    baseline = run()
    changed = run(quotes=[(ns, kind, snapshot(202, '0.68') if ns == 85 else value) for ns, kind, value in market])
    connection_ended = run(quotes=market + [(92, 'peer_closed', None)])
    stale = run(quotes=[row for row in market if not (row[0] in (50, 85) and row[1] == 'received_text')])
    substitution = submissions.copy()
    replacement = json.loads(submissions['agent'][1])
    replacement['condition_actions'][0].update(status='abstained', reason_code='different_output')
    substitution['agent'] = (submissions['agent'][0], canonical(replacement))
    wrong_input = dict(bindings, book_prefix_sha256='f' * 64)
    expanded = fixture_submissions(ident, wrong_input)
    other_session = [(ns, kind, dict(value, session_id='other_session') if ns == 90 else value)
                     for ns, kind, value in markers]
    wall_only = [(ns, kind, dict(value, asserted_wall_utc='2026-11-25T00:00:00Z') if ns == 90 else value)
                 for ns, kind, value in markers]
    checks = {
        'qualified_common_cutoff_and_arrival': baseline['paired_display_admitted'],
        'cutoff_equal_quote_excluded': price(baseline, 'prediction_view') == '0.6',
        'arrival_equal_quote_excluded': price(baseline, 'modeled_arrival_view') == '0.64',
        'slower_arm_controls_joint_ready_coordinate': baseline['both_finalized_monotonic_ns'] == 90,
        'suffix_changes_exposure_view_without_changing_prediction': changed['bindings'] == baseline['bindings']
            and price(changed, 'modeled_arrival_view') == '0.68'
            and changed['modeled_arrival_context_sha256'] != baseline['modeled_arrival_context_sha256'],
        'stale_arrival_is_unavailable': stale['status'] == 'modeled_execution_view_unavailable'
            and not stale['paired_display_admitted'],
        'disconnected_arrival_is_unavailable': connection_ended['status'] == 'modeled_execution_view_unavailable'
            and not connection_ended['paired_display_admitted'],
        'request_at_cutoff_rejected': rejects('request_or_finalization_outside_shared_clock',
                                               lambda: run(commits=move(markers, 60, 50))),
        'response_at_exclusive_deadline_rejected': rejects('request_or_finalization_outside_shared_clock',
                                                           lambda: run(commits=move(markers, 90, 96))),
        'response_at_arrival_rejected': rejects('request_or_finalization_outside_shared_clock',
                                               lambda: run(commits=move(markers, 90, 100))),
        'substituted_response_rejected': rejects('committed_artifact_digest_mismatch', lambda: run(submitted=substitution)),
        'rehash_wrong_prefix_still_rejected': rejects('request_not_bound_to_recomputed_predictor',
                                                     lambda: run(commits=commitments(expanded), submitted=expanded)),
        'second_session_journal_rejected': rejects('journal_session_or_native_token_roster_mismatch',
                                                  lambda: run(session='different_recorder')),
        'cross_session_response_rejected': rejects('marker_session_or_event_mismatch', lambda: run(commits=other_session)),
        'wall_time_marker_not_accepted': rejects('invalid_or_duplicate_arm_marker', lambda: run(commits=wall_only)),
        'unbound_journal_rejected': rejects('journal_digest_mismatch', lambda: run(anchor='0' * 64)),
        'missing_response_marker_rejected': rejects('incomplete_single_recorder_commitment',
                                                     lambda: run(commits=[row for row in markers if row[0] != 90])),
    }
    require(all(checks.values()), 'artificial_bridge_check_failed')
    return checks, baseline, changed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    require(not args.output.exists(), 'output_already_exists')
    with TemporaryDirectory(prefix='sw-monotonic-observer-') as temp:
        checks, baseline, changed = fixture_checks(Path(temp) / 'synthetic.jsonl')
    args.output.mkdir()
    result = canonical({'checks': checks, 'baseline': baseline, 'mutated_suffix': changed}) + b'\n'
    (args.output / 'artificial_observer_commitment_checks.json').write_bytes(result)
    paths = (Path(__file__), BOOK_PATH, ACTION_PATH, BOOK['OBSERVER_SOURCE'], OBSERVER['BOOK_REPLAY'])
    receipt = {'state': 'single_recorder_observer_commitment_bridge_verified_artificial_only',
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'checks_passed': len(checks), 'check_names': list(checks),
               'scope': SCOPE, 'source_files_sha256': {str(path): digest(path.read_bytes()) for path in paths},
               'files_sha256': {'artificial_observer_commitment_checks.json': digest(result)},
               'limits': ['One locally anchored recorder only. The journal binds staged artificial artifacts; local hashes alone are not external timestamps or proof of an honest recorder.',
                          'The second view reflects the latest qualifying collector observations before a modeled arrival. It cannot authenticate venue arrival, continuous feed, queue state, or fills.'],
               'network_calls': 0, 'market_inputs_read': 0, 'model_calls': 0, 'returns_calculated': 0,
               'orders_sent': 0, 'protocol_frozen': False}
    (args.output / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(f'{len(checks)} artificial checks passed. {args.output / "completion.json"}')


if __name__ == '__main__':
    main()
