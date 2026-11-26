import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
BRIDGE_PATH = HERE / '151_rehearse_polymarket_observer_commitment_bridge.py'
TERM_PATH = HERE / '166_gate_polymarket_execution_term_evidence.py'
BRIDGE = runpy.run_path(str(BRIDGE_PATH))
TERM = runpy.run_path(str(TERM_PATH))
ACTION, OBSERVER, ARMS = (BRIDGE[key] for key in ('ACTION', 'OBSERVER', 'ARMS'))
ROOT = BRIDGE['ROOT']
OUTPUT = ROOT / 'polymarket_paired_execution_handoff_20261126'
DIGEST, ENCODE = BRIDGE['digest'], ACTION['canonical']
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def committed_actions(bridge, submissions, conditions, approved_method_hashes):
    require(bridge['paired_display_admitted'], 'unavailable_paired_actions_or_arrival_display')
    require(set(approved_method_hashes) == set(submissions) == set(ARMS), 'incomplete_method_or_submission_scope')
    results = {}
    for arm, (request_raw, response_raw) in submissions.items():
        arm_record = bridge['arms'][arm]
        require(DIGEST(request_raw) == arm_record['request_sha256'] and DIGEST(response_raw) == arm_record['response_sha256'],
                'request_or_response_changed_after_commitment_validation')
        require(arm_record['method_manifest_sha256'] == approved_method_hashes[arm], 'method_version_differs_from_reviewed_binding')
        response = json.loads(response_raw, object_pairs_hook=ACTION['unique_dict'])
        actions = [ACTION['verify_action'](row, conditions) for row in response['condition_actions']]
        by_condition = ACTION['unique_index'](actions, 'condition_id')
        require(by_condition.keys() == conditions.keys(), 'action_roster_incomplete')
        require(all(row['eligible_action_intent'] for row in actions), 'missing_or_unavailable_method_action')
        require(all(row['status'] != 'buy_intent' or row['explicit_size_and_limit_present'] for row in actions),
                'buy_quantity_or_limit_missing')
        results[arm] = [{key: row[key] for key in ACTION['ACTION']} for row in actions]
    return results


def check_ladder_and_size(action, book, parameters):
    tick = Fraction(parameters['price_tick']['amount'])
    minimum, lot = (Fraction(parameters[name]['amount']) for name in ('minimum_order', 'share_lot'))
    size, limit = (Fraction(action[k]) for k in ('requested_shares', 'limit_price'))
    require(size >= minimum and size % lot == 0, 'requested_shares_violate_minimum_or_share_lot')
    require(limit % tick == 0, 'limit_price_off_admitted_tick')
    require(book['condition_id'] == action['condition_id'] and book['status'] == 'qualified_displayed_observation',
            'order_book_not_for_the_bound_condition_or_arrival')
    for side in ('bids', 'asks'):
        require(book[side] and all(0 < Fraction(price) < 1 and Fraction(price) % tick == 0 and Fraction(quantity) > 0
                                   for price, quantity in book[side]), 'displayed_price_or_size_violates_admitted_grid')


def observer_handoff(journal, journal_hash, packet, submissions, *, scope, approved_method_hashes,
                      exchange_route, time_in_force, terms_receipt=None, trusted_admissions=None):
    bridge = BRIDGE['bridge'](journal, journal_hash, packet, submissions, **scope)
    actions = committed_actions(bridge, submissions, scope['conditions'], approved_method_hashes)
    records = list(OBSERVER['load_capture'](journal))
    require(DIGEST(journal.read_bytes()) == journal_hash, 'journal_changed_after_commitment_validation')
    markers, _ = BRIDGE['read_commitments'](records, {'session_id': scope['session'], 'event_group': scope['event']})
    arrival_ns = markers['modeled_arrival']['utc_epoch_ns']
    require(arrival_ns % 1000 == 0, 'modeled_arrival_not_exact_at_supported_utc_precision')
    arrival = (EPOCH + timedelta(microseconds=arrival_ns // 1000)).isoformat()
    checked = {}
    for arm, rows in actions.items():
        checked[arm] = []
        for row in rows:
            trace = {'condition_id': row['condition_id'], 'intent': row['status'], 'asset_id': row['asset_id']}
            if row['status'] == 'buy_intent':
                request = {key: row[key] for key in ('condition_id', 'asset_id')} | {
                    'exchange_route': exchange_route, 'time_in_force': time_in_force, 'arrival_at_utc': arrival,
                    'order_side': 'buy', 'purpose': 'artificial_fixture'}
                terms = TERM['preflight_execution_terms'](request, terms_receipt, trusted_admissions=trusted_admissions)
                require(terms['arithmetic_terms_eligible'] and terms['current_shares_ledger_compatible'],
                        'unavailable_or_incompatible_execution_terms')
                book = bridge['modeled_arrival_view']['token_views'][row['asset_id']]
                check_ladder_and_size(row, book, terms['terms'])
                trace |= {'execution_terms_sha256': terms['receipt_sha256'], 'order_size_and_limit_bound': True,
                          'modeled_arrival_context_sha256': bridge['modeled_arrival_context_sha256']}
            checked[arm].append(trace)
    return {'scope': 'artificial_fixture', 'state': 'paired_actions_and_arrival_inputs_checked', 'actions': checked,
            'input_sha256': bridge['bindings']['predictor_sha256'], 'method_manifest_sha256_by_arm': approved_method_hashes,
            'modeled_arrival_at_fixture_utc': arrival, 'formal_execution_authorized': False, 'orders_simulated': 0,
            'strategy_returns': None}


def check_fixtures(journal):
    session, event, conditions, clock = (BRIDGE[key] for key in ('SESSION', 'EVENT', 'CONDITIONS', 'TIMES'))
    identity = {'session_id': session, 'event_group': event}
    base = [(40, 'received_text', BRIDGE['snapshot'](200, '0.4')), (50, 'predictor_cutoff', identity),
            (85, 'received_text', BRIDGE['snapshot'](201, '0.6')), (100, 'modeled_arrival', identity)]
    scope = {'session': session, 'event': event, 'conditions': conditions, 'times': clock, 'side_age': 59, 'silence': 60}
    packet = BRIDGE['canonical']({'schema': 'artificial_shared_market_packet_v1', 'scope': BRIDGE['SCOPE'], **identity,
                                  'exclusive_cutoff_monotonic_ns': clock['cutoff'], 'conditions': conditions})
    condition, = conditions
    asset, _ = conditions[condition]

    def write_records(entries):
        BRIDGE['fixture_journal'](journal, entries)
        records = list(OBSERVER['load_capture'](journal))
        revised = []
        previous = OBSERVER['HASH_ZERO']
        for source in records:
            row = {key: value for key, value in source.items() if key != 'sha256'}
            row['utc_epoch_ns'] = 946684800_000_000_000 + row['monotonic_ns'] * 1000
            row['previous_sha256'] = previous
            previous = DIGEST(BRIDGE['canonical'](row))
            revised.append(BRIDGE['canonical'](row | {'sha256': previous}) + b'\n')
        journal.write_bytes(b''.join(revised))
        return DIGEST(journal.read_bytes())

    def setup(quantity='2', limit='0.75'):
        write_records(base)
        view = BRIDGE['book_view'](journal, session, BRIDGE['asset_roster'](conditions), clock['cutoff'], 59, 60)
        bindings = BRIDGE['prediction_input'](packet, view, session, event, conditions, clock['cutoff'])
        submitted = BRIDGE['fixture_submissions'](identity, bindings)
        response = json.loads(submitted['agent'][1])
        response['condition_actions'][0].update(status='buy_intent', asset_id=asset, requested_shares=quantity, limit_price=limit)
        submitted['agent'] = (submitted['agent'][0], ENCODE(response))
        pinned = {arm: json.loads(raw[0])['method_manifest_sha256'] for arm, raw in submitted.items()}
        extra = []
        for arm, start, end in (('agent', 60, 75), ('kalman', 61, 90)):
            request, reply = (DIGEST(raw) for raw in submitted[arm])
            metadata = identity | {'arm': arm, 'request_sha256': request}
            extra.extend(((start, 'method_request', metadata), (end, 'method_finalized', metadata | {'response_sha256': reply})))
        return write_records(base + extra), submitted, pinned

    def term_bytes(tick):
        _, receipt = TERM['fixture']()
        record, = receipt['records']
        record |= {'condition_id': condition, 'asset_id': asset}
        record['terms']['price_tick']['value']['amount'] = tick
        for term in record['terms'].values():
            term['source'] |= {'available_at_utc': '1999-12-31T23:59:59+00:00',
                               'effective_from_utc': '1999-12-31T23:59:59+00:00',
                               'effective_until_utc': '2000-01-01T00:01:00+00:00'}
        body = ENCODE(receipt)
        return body, {DIGEST(body): {key: receipt[key] for key in ('issuer', 'purpose')}}

    def run(test_inputs, terms, pins=None):
        anchor, submitted, trusted = test_inputs
        body, seals = terms
        return observer_handoff(journal, anchor, packet, submitted, scope=scope, approved_method_hashes=pins or trusted,
                                exchange_route='artificial.route', time_in_force='FAK', terms_receipt=body, trusted_admissions=seals)

    def rejects(reason, test_inputs, terms, pins=None):
        try:
            run(test_inputs, terms, pins)
        except ValueError as error:
            require(str(error) == reason, f'Unexpected rejection: {error}')
            return True
        raise AssertionError(f'Missing preflight rejection: {reason}')

    inputs = setup()
    positive = run(inputs, term_bytes('0.01'))
    altered_pins = inputs[2] | {'agent': 'f' * 64}
    negative_checks = {
        'explicit_intent_remains_distinct_from_intentional_flat': positive['actions']['agent'][0]['intent'] == 'buy_intent'
            and positive['actions']['kalman'][0]['intent'] == 'intentional_flat',
        'off_grid_ladder_rejected_even_with_on_grid_limit': rejects('displayed_price_or_size_violates_admitted_grid', inputs, term_bytes('0.25')),
        'absent_terms_rejected': rejects('unavailable_or_incompatible_execution_terms', inputs, (None, {})),
        'unapproved_method_rejected': rejects('method_version_differs_from_reviewed_binding', inputs, term_bytes('0.01'), altered_pins),
        'off_grid_limit_rejected': rejects('limit_price_off_admitted_tick', setup(limit='0.751'), term_bytes('0.01')),
        'subminimum_share_order_rejected': rejects('requested_shares_violate_minimum_or_share_lot', setup(quantity='1'), term_bytes('0.01')),
        'unsized_intent_rejected_after_observer_commitment': rejects('buy_quantity_or_limit_missing', setup(None, None), term_bytes('0.01')),
    }
    require(all(negative_checks.values()) and positive['strategy_returns'] is None, 'Artificial handoff audit failed')
    return {'scope': 'artificial_fixture', 'checks': negative_checks, 'example': positive}


def verify_observed():
    folder = ROOT / 'polymarket_three_arm_applicability_20261126'
    receipt_raw = (folder / 'completion.json').read_bytes()
    receipt = json.loads(receipt_raw)
    filename = 'condition_arm_applicability.json'
    body = (folder / filename).read_bytes()
    require(DIGEST(body) == receipt['files_sha256'][filename], 'Three-arm applicability file changed')
    rows = json.loads(body)['rows']
    counts = Counter()
    absent_action_states = {'absent_null_field', 'not_defined_by_derivation', 'no_submission'}
    for row in rows:
        require(not row['common_action_contract_established'] and not row['historical_method_readiness_authenticated']
                and not row['linked_actual_execution_ledger']
                and all(arm['action_status'] in absent_action_states for arm in row['arms'].values()),
                'A recorded research action now needs a separate review')
        statuses = {arm['status'] for arm in row['arms'].values()}
        require(len(statuses) == 1, 'Historical arms disagree on missing-input status')
        counts[statuses.pop()] += 1
    return {'scope': 'previously inspected real development evidence', 'conditions': len(rows), 'by_upstream_status': dict(counts),
            'eligible_paired_action_rows': 0, 'linked_execution_ledgers': 0, 'strategy_returns': None,
            'applicability_receipt_sha256': DIGEST(receipt_raw), 'applicability_file_sha256': DIGEST(body)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    output = parser.parse_args().output
    with TemporaryDirectory() as scratch:
        tests = check_fixtures(Path(scratch) / 'fixture.jsonl')
    observed = verify_observed()
    report = {'state': 'paired_action_and_execution_input_handoff_checked', 'recorded_at_utc': datetime.now(UTC).isoformat(),
              'artificial_checks': tests, 'observed_input_admission': observed, 'formal_protocol_frozen': False,
              'models_run': 0, 'orders_simulated': 0, 'returns_calculated': 0, 'network_requests': 0,
              'source_code_sha256': {str(path): DIGEST(path.read_bytes()) for path in (Path(__file__), BRIDGE_PATH, TERM_PATH)}}
    output.mkdir(exist_ok=False)
    (output / 'completion.json').write_bytes(ENCODE(report))
    print(json.dumps({'artificial_checks': len(tests['checks']), 'observed_conditions': observed['conditions'],
                      'observed_action_rows_admitted': observed['eligible_paired_action_rows']}))


if __name__ == '__main__':
    main()
