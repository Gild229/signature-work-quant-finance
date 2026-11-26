import argparse
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
CASH_SOURCE = HERE / '113_rehearse_polymarket_paired_cash_ledger.py'
SUMMARY_SOURCE = HERE / '122_aggregate_polymarket_paired_event_cash.py'
CASH = runpy.run_path(str(CASH_SOURCE))
SUMMARY = runpy.run_path(str(SUMMARY_SOURCE))
ACTION, BOOK, REPLAY, PAYOUT, FEE = (CASH[name] for name in ('ACTION', 'BOOK', 'REPLAY', 'PAYOUT', 'FEE'))
ARMS = CASH['ARMS']
UNIT = CASH['UNIT']
FIXTURE_PROTOCOL = 'artificial_end_to_end_paired_execution_v1'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(body):
    return sha256(body).hexdigest()


def write(path, value):
    path.write_bytes(ACTION['canonical'](value))


def fixture_commitments(parent, event, payer, scenario):
    for arm in ARMS:
        variant = 'wrong_packet' if scenario == 'different_packet' and arm == 'agent' else None
        ACTION['write_fixture'](parent, event, arm, variant)
        folder = parent / event['event_date_et'] / arm
        response_path, readiness_path = folder / 'response.json', folder / 'readiness.json'
        response, readiness = (json.loads(path.read_bytes()) for path in (response_path, readiness_path))
        row = response['condition_actions'][0]
        if arm == payer:
            row.update(status='buy_intent', asset_id=event['conditions'][row['condition_id']][0],
                       requested_shares='1', limit_price='0.45', reason_code=None)
            if scenario == 'unsized_intent':
                row.update(requested_shares=None, limit_price=None)
        else:
            row.update(status='intentional_flat', asset_id=None, requested_shares=None, limit_price=None, reason_code=None)
        write(response_path, response)
        readiness['response_sha256'] = digest(response_path.read_bytes())
        if scenario == 'deadline_tie' and arm == 'agent':
            cutoff = ACTION['exact_time'](event['decision_time_utc'])
            readiness['event_clock']['response_validated_utc'] = (cutoff + timedelta(seconds=3)).isoformat()
        write(readiness_path, readiness)


def fixture_event(day, scenario):
    cutoff = datetime(2000, 1, day, 11, tzinfo=UTC)
    clock = BOOK['Clock'](cutoff, cutoff + timedelta(seconds=2), cutoff + timedelta(seconds=3),
                          cutoff + timedelta(seconds=8), cutoff + timedelta(seconds=10))
    source = CASH['artificial_source'](cutoff, day, (1, 0))
    position = source['position']
    condition = position['condition_id']
    assets = (position['yes_asset_id'], position['no_asset_id'])
    key = f'artificial-event-{day}'
    observed = {condition: assets}
    gate_input = {'event_group': key, 'event_date_et': cutoff.date().isoformat(),
                  'decision_time_utc': cutoff.isoformat(), 'conditions': observed,
                  'packet_sha256': digest(f'artificial packet {key}'.encode()),
                  'transport_sha256': digest(f'artificial transport {key}'.encode())}
    feeds = {}
    for asset in assets:
        stream = REPLAY['Stream']('artificial_source', key, condition, asset)
        captured = cutoff + timedelta(seconds=1)
        initial = REPLAY['Message'](stream, 1, captured, captured, 'snapshot',
                                    REPLAY['fixture_levels'](('bids', '0.39', '2'), ('asks', '0.40', '1')),
                                    digest(f'artificial snapshot {asset}'.encode()))
        arrival = REPLAY['Coverage'](stream, cutoff, clock.arrival, 1, 1, digest(b'artificial feed completeness'),
                                    REPLAY['payload_digest']((initial,)))
        feeds[asset] = stream, (initial,), None if scenario == 'missing_native_book' and asset == assets[1] else arrival
    return gate_input, BOOK['Event'](key, clock, tuple(observed.items()), feeds, {}), source


def fixture_cash_credit(source, event, asset, arm, scenario):
    entitlement = CASH['entitlement_at'](source, {asset: UNIT}, event.clock.arrival, event.clock.account_as_of)
    delay = timedelta(seconds=11 if scenario == 'late_cash_credit' else 9)
    return {'event_group': event.key, 'arm': arm, 'condition_id': entitlement['condition_id'],
            'entitlement_projection_sha256': PAYOUT['json_sha'](entitlement),
            'credit_evidence_sha256': digest(f'artificial credit {event.key} {arm}'.encode()),
            'debited_underlying_address': entitlement['entitlement_collateral_address'],
            'credited_cash_address': CASH['PUSD'], 'converted_underlying_atoms': UNIT,
            'conversion_ratio': [1, 1], 'conversion_fee_pUSD_atoms': 5000, 'credited_pUSD_atoms': 995000,
            'redeemed_at_utc': event.clock.redeemable, 'available_at_utc': event.clock.cutoff + delay}


def run_fixture(parent, day, payer, scenario):
    gate_input, event, source = fixture_event(day, scenario)
    fixture_commitments(parent, gate_input, payer, scenario)
    deadline = event.clock.arrival
    hashes = {}
    gated = ACTION['paired_rows'](gate_input, parent, {'deadline_exclusive_utc': deadline.isoformat()}, hashes)
    common_ready = gated['common_counterfactual_ready_utc']
    if common_ready is not None:
        ready = ACTION['exact_time'](common_ready)
        require(event.clock.cutoff <= ready < event.clock.arrival, 'Method readiness must precede common arrival')
        event = replace(event, clock=replace(event.clock, output_ready=ready))
    else:
        require(not gated['all_conditions_have_paired_intent'], 'Missing paired clock cannot support a committed order')

    condition, (yes, _) = event.roster[0]
    rules = BOOK['PAPER']['Rules'](Decimal('0.01'), Decimal('1'), Decimal('1'), Decimal('0'), timedelta(seconds=3))
    books, book_proof = BOOK['common_books'](event, rules)
    commitment_fields = ACTION['ACTION']
    methods = {arm: [{key: row[key] for key in commitment_fields} for row in gated['arms'][arm]['actions']]
               for arm in ARMS}
    has_books = set(books) == {asset for _, assets in event.roster for asset in assets}
    convention = FEE['FeeConvention'](rate=Decimal('0.01'), exponent=1, rounding='floor', rounding_decimal_places=5,
                                       aggregation='aggregate_vwap', share_decimals=6, collateral_decimals=6)
    terms = {'capital': 2 * UNIT, 'cap': 2 * UNIT, 'lot': UNIT, 'min_shares': UNIT, 'tick': Fraction('0.01'),
             'allow_partial': True, 'fee': convention}
    credits = {arm: {} for arm in ARMS}
    complete_orders = gated['all_conditions_have_paired_intent'] and all(
        row['status'] != 'buy_intent' or row['explicit_size_and_limit_present']
        for outcome in gated['arms'].values() for row in outcome['actions']
    )
    admitted = complete_orders and has_books
    if admitted:
        credits[payer][condition] = fixture_cash_credit(source, event, yes, payer, scenario)
    if not complete_orders:
        for arm in ARMS:
            methods[arm] = [{**row, 'status': 'error', 'asset_id': None, 'requested_shares': None,
                             'limit_price': None, 'reason_code': 'paired_commitment_incomplete'} for row in methods[arm]]
    result = CASH['paired'](event, methods, books, terms, {condition: source} if admitted else {}, credits)
    arms = {arm: SUMMARY['adapt_113_account'](event.key, arm, account, FIXTURE_PROTOCOL)
            for arm, account in result['accounts'].items()}
    return {'scenario': scenario, 'event_group': event.key, 'common_input_sha256': gate_input['packet_sha256'],
            'common_transport_sha256': gate_input['transport_sha256'], 'common_ready_utc': common_ready,
            'arrival_utc': event.clock.arrival.isoformat(), 'action_admission': gated['arms'],
            'book_evidence': book_proof, 'cash_ledger': result, 'event_accounts': arms,
            'fixture_commitment_sha256': {str(Path(path).relative_to(parent.resolve())): value for path, value in hashes.items()}}


def summarize(rows):
    return SUMMARY['summarize_cash']([row['event_group'] for row in rows],
        {arm: [row['event_accounts'][arm] for row in rows] for arm in ARMS},
        execution_protocol_id=FIXTURE_PROTOCOL, estimand=SUMMARY['EVENT_EQUAL'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    scenarios = [('agent', 'agent_only_fills'), ('kalman', 'kalman_only_fills'),
                 ('agent', 'late_cash_credit'), ('agent', 'missing_native_book'),
                 ('agent', 'different_packet'), ('agent', 'deadline_tie'), ('agent', 'unsized_intent')]
    with TemporaryDirectory() as temporary:
        rows = [run_fixture(Path(temporary), day, payer, scenario)
                for day, (payer, scenario) in enumerate(scenarios, start=1)]
    completed, all_events = summarize(rows[:2]), summarize(rows)
    first, second = completed['retained_events']
    pairs = [row['paired_net_return_difference'] for row in completed['retained_events']]
    detail_tests = {
        'agent_winner_and_kalman_winner_have_opposite_signs': pairs ==
        [{'numerator': '2963', 'denominator': '10000'}, {'numerator': '-2963', 'denominator': '10000'}],
        'exact_cash_includes_trade_and_conversion_costs': first['arms']['agent']['fee_pusd_atoms'] == 2400
        and second['arms']['kalman']['conversion_credit_pusd_atoms'] == 995000,
        'two_completed_events_have_zero_event_equal_difference': completed['aggregate'] ==
        {'event_equal_mean_agent_minus_kalman': {'numerator': '0', 'denominator': '1'}},
        'missing_book_does_not_become_zero_cash': rows[3]['event_accounts']['agent']['status'] == 'unavailable_common_book',
        'packet_mismatch_rejected_before_cash': rows[4]['action_admission']['agent']['reason_code'] == 'wrong_or_expanded_predictor_input'
        and rows[4]['event_accounts']['agent']['ending_pusd_atoms'] is None,
        'output_at_exclusive_deadline_rejected': rows[5]['action_admission']['agent']['status'] == 'counterfactual_output_late',
        'unsized_action_stays_out_of_cash_ledger': rows[6]['event_accounts']['agent']['status'] == 'incomplete_action'
        and not rows[6]['action_admission']['agent']['actions'][0]['explicit_size_and_limit_present'],
        'late_cash_horizon_suppresses_event_score': rows[2]['event_accounts']['agent']['status'] == 'awaiting_settlement_or_cash_credit',
        'failed_pairs_retained_and_full_cohort_aggregate_unavailable': all_events['aggregate'] is None
        and all_events['reconciled_paired_events'] == 2 and all_events['unavailable_paired_events'] == 5,
    }
    require(all(detail_tests.values()), f'Integrated fixture failed: {detail_tests}')
    args.output.mkdir(parents=True, exist_ok=True)
    detail = args.output / 'artificial_net_return_end_to_end.json'
    write(detail, {'artificial_only': True, 'checks': detail_tests, 'events': rows,
                   'complete_two_event_control': completed, 'all_declared_events': all_events})
    paths = {Path(__file__).resolve(), CASH_SOURCE, SUMMARY_SOURCE, *CASH['SOURCES'].values(), *BOOK['LIBRARIES'].values()}
    receipt = {'state': 'artificial_end_to_end_benchmark_verified', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'fixture_events': len(rows), 'integration_checks_passed': len(detail_tests),
               'independently_reconciled_fixture_pairs': completed['reconciled_paired_events'],
               'held_out_market_inputs_read': 0, 'actual_market_results': 0, 'orders_sent': 0,
               'formal_protocol_frozen': False, 'formal_primary_estimand_selected': False,
               'source_files_sha256': {str(path): digest(path.read_bytes()) for path in sorted(paths)},
               'files_sha256': {detail.name: digest(detail.read_bytes())}}
    write(args.output / 'completion.json', receipt)
    print(f"{len(rows)} artificial events and {len(detail_tests)} integration checks")


if __name__ == '__main__':
    main()
