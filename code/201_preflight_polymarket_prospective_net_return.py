import argparse
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy


HERE = Path(__file__).resolve().parent
CONFIG = 'polymarket_prospective_net_return_candidate_v0_5.json'
ARMS = ('agent', 'kalman_online', 'kalman_fixed')
DIGEST = re.compile(r'[a-f0-9]{64}')
NANOSECONDS = 10**9


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()


def utc(text):
    stamp = datetime.fromisoformat(text)
    require(stamp.utcoffset() == timedelta(0), 'Require an explicit UTC clock')
    return stamp.astimezone(UTC)


def clocks(draft, operational_close):
    plan = draft['candidate_clock_seconds']
    keys = ('decision_before_authenticated_operational_close', 'response_after_decision',
            'arrival_after_response_deadline', 'exit_after_arrival', 'max_required_level_age')
    before, response, delay, holding, age = (plan[key] for key in keys)
    require(all(type(value) is int and value > 0 for value in (before, response, delay, holding, age))
            and response + delay + holding < before, 'All phases must be ordered before market close')
    end = utc(operational_close)
    decision = end - timedelta(seconds=before)
    deadline = decision + timedelta(seconds=response)
    arrival = deadline + timedelta(seconds=delay)
    exit_at = arrival + timedelta(seconds=holding)
    return {'decision': decision, 'response_deadline': deadline, 'entry': arrival, 'exit': exit_at, 'close': end}


def validate_commitments(packet_sha, input_cutoff, latest_predictor_received, statuses, approved_methods, phases):
    require(isinstance(packet_sha, str) and DIGEST.fullmatch(packet_sha), 'Require a sealed common input')
    require(input_cutoff == phases['decision'] and latest_predictor_received < input_cutoff,
            'Predictor input is unavailable at the strict decision cutoff')
    require(set(approved_methods) == set(statuses) == set(ARMS), 'Require all three prespecified methods')
    issues = {}
    for arm in ARMS:
        row = statuses[arm]
        require(DIGEST.fullmatch(approved_methods[arm]) and row['method_sha256'] == approved_methods[arm],
                f'Method artifact differs for {arm}')
        require(row['input_sha256'] == packet_sha, f'Common input differs for {arm}')
        received = utc(row['received_at_utc'])
        if not input_cutoff <= received < phases['response_deadline']:
            issues[arm] = 'outside_common_response_window'
        elif row['status'] != 'validated_commitment':
            issues[arm] = row['status']
    return issues


def read_pinned_evidence(project, draft):
    evidence = {}
    base = project / 'evidence/restart_20261009'
    for key, (path, pin) in draft['evidence_pins'].items():
        raw = (base / path / 'completion.json').read_bytes()
        require(digest(raw) == pin, f'Archived source differs: {path}')
        evidence[key] = json.loads(raw)
    return evidence


def route_readiness(draft, evidence):
    require(draft['formal_data_route'] is None and draft['formal_protocol_frozen'] is False,
            'This preflight only accepts the unadopted protocol candidate')
    historical = evidence['historical']['coverage_totals']
    capture = evidence['public_transport']
    terms = evidence['current_terms']
    require(capture['sample_excluded_from_eval'] and capture['research_contracts_subscribed'] == 0,
            'Excluded capture is outside its recorded evidence scope')
    require(terms['subsequent_requests_to_denied_endpoint'] == 0
            and all(not item['retries_permitted_by_provider'] for item in terms['rest_endpoint_denials'].values()),
            'Archived access restrictions differ')
    return {
        'recommended_data_route': draft['recommended_data_route'],
        'historical_paired_book_times': historical['later_paired_coordinates_reviewed'],
        'historical_admitted_term_times': historical['later_admitted_term_coordinates'],
        'excluded_transport_checkpoints': len(capture['observations']['diagnostic_checkpoints']),
        'excluded_latest_touch_age_ns': evidence['level_ages']['coverage']['latest_marker_youngest_touch_level_ns'],
        'complete_observed_current_execution_parameter_sets': terms['complete_observed_current_execution_parameter_sets'],
        'recorded_rest_status': terms['status'],
        'excluded_artificial_request_round_trip_ns': evidence['operational_latency']['transport']['measured_round_trip_ns'],
        'pending_review_fields': [name for name, answer in draft['pending_review'].items() if answer is None],
        'formal_launch_ready': False,
    }


def term_rules(terms, cash, at, side, tif, entries, trusted_seals):
    request, body = entries
    query = request | {'order_side': side, 'arrival_at_utc': at.isoformat(), 'time_in_force': tif}
    admission = terms['preflight_execution_terms'](query, body, trusted_admissions=trusted_seals)
    if not admission['arithmetic_terms_eligible'] or not terms['check_arithmetic'](admission['terms']):
        return None
    values = admission['terms']
    descriptor, arithmetic = (values[name] for name in ('taker_fee_descriptor', 'taker_fee_arithmetic'))
    fee = cash['FEE']['FeeConvention'](rate=Decimal(descriptor['rate']), exponent=descriptor['exponent'], **arithmetic)
    amount = cash['CASH']['quantity_atoms']
    minimum, lot = (amount(values[name]['amount']) for name in ('minimum_order', 'share_lot'))
    return cash['EXIT']['ExitRules'](minimum, lot, Fraction(values['price_tick']['amount']), tif == 'FAK', fee)


def as_cash_row(group, protocol, account, capital):
    final = account['fully_liquidated_return'] is not None
    entry = (account['entry'] or {}).get('fill')
    sale = (account['exit'] or {}).get('fill')
    status = 'unavailable'
    if final:
        status = 'traded' if entry and entry['filled_atoms'] else (
            'intentional_flat' if account['status'] == 'intentional_flat' else 'valid_zero_fill')
    return {'event_group': group, 'execution_protocol_id': protocol, 'status': status, 'initial_pusd_atoms': capital,
            'ending_pusd_atoms': account['cash_atoms_at_last_modeled_step'] if final else None,
            'principal_pusd_atoms': entry['pUSD_principal_atoms'] if entry else 0,
            'fee_pusd_atoms': entry['pUSD_fee_atoms'] if entry else 0,
            'conversion_credit_pusd_atoms': sale['net_proceeds_atoms'] if sale else 0}


def rehearse(draft, phases):
    term = runpy.run_path(str(HERE / '166_gate_polymarket_execution_term_evidence.py'))
    cash = runpy.run_path(str(HERE / '199_rehearse_polymarket_age_guarded_cash.py'))
    aggregate = runpy.run_path(str(HERE / '122_aggregate_polymarket_paired_event_cash.py'))
    request, receipt = term['fixture']()
    epoch = datetime(1970, 1, 1, tzinfo=UTC)

    def nanos(instant):
        delta = instant - epoch
        return (delta.days * 86400 + delta.seconds) * NANOSECONDS + delta.microseconds * 1000

    def terms_at(at, side, rate, *, expired=False):
        record = deepcopy(receipt)
        row = record['records'][0]
        row['order_side'] = side
        row['terms']['taker_fee_descriptor']['value']['rate'] = rate
        for field in row['terms'].values():
            field['source'].update(available_at_utc=(at - timedelta(seconds=2)).isoformat(),
                                   effective_from_utc=(at - timedelta(seconds=1)).isoformat(),
                                   effective_until_utc=(at + timedelta(seconds=0 if expired else 10)).isoformat())
        raw = encode(record)
        return raw, {digest(raw): {'issuer': record['issuer'], 'purpose': record['purpose']}}

    def make_leg(at, side, price, lag, quantity='3'):
        before = at - timedelta(seconds=lag)
        level = (Decimal(price), Decimal(quantity))
        book = cash['BOOK']['PAPER']['Book'](request['asset_id'], before, before, (level,) if side == 'bids' else (),
                                             (level,) if side == 'asks' else (), digest(encode([side, price, lag, quantity])))
        return cash['ObservedLeg'](book, {level[0]: nanos(before)}, nanos(at),
                                    draft['candidate_clock_seconds']['max_required_level_age'] * NANOSECONDS)

    portfolio = draft['portfolio']
    capital = portfolio['capital_pusd_atoms_per_event_per_arm']
    cap = portfolio['max_debit_pusd_atoms_per_condition']
    entry, exit_at = phases['entry'], phases['exit']
    buy_raw, buy_seals = terms_at(entry, 'buy', '0.01')
    sell_raw, sell_seals = terms_at(exit_at, 'sell', '0.02')
    expired_raw, expired_seals = terms_at(exit_at, 'sell', '0.02', expired=True)
    buy = term_rules(term, cash, entry, 'buy', portfolio['entry_tif'], (request, buy_raw), buy_seals)
    sell = term_rules(term, cash, exit_at, 'sell', portfolio['exit_tif'], (request, sell_raw), sell_seals)
    require(buy is not None and sell is not None, 'Artificial terms did not admit')

    def run_account(exit_leg, quantity=2_000_000, *, entry_leg=None):
        return cash['account'](entry_leg if entry_leg is not None else make_leg(entry, 'asks', '0.40', 1),
                               exit_leg, quantity, Decimal('0.52'), Decimal(sell.tick.numerator) / sell.tick.denominator,
                               capital, cap, buy, sell)

    good_sale = make_leg(exit_at, 'bids', '0.55', 1)
    valid = run_account(good_sale)
    flat = run_account(good_sale, None)
    stale_entry = run_account(good_sale, entry_leg=make_leg(entry, 'asks', '0.40', 31))
    stale_sale = run_account(make_leg(exit_at, 'bids', '0.55', 31))
    tied_sale = run_account(make_leg(exit_at, 'bids', '0.55', 0))
    residual = run_account(make_leg(exit_at, 'bids', '0.55', 1, '1'))
    group = 'artificial_event'
    protocol = draft['protocol_id']

    def score(left, right):
        rows = {arm: [as_cash_row(group, protocol, account, capital)]
                for arm, account in (('agent', left), ('kalman', right))}
        return aggregate['summarize_cash']([group], rows, execution_protocol_id=protocol,
                                           estimand=draft['evaluation']['primary_candidate'])

    paired = score(valid, flat)
    control = score(flat, flat)
    missing = score(residual, flat)
    packet = digest(b'artificial common packet')
    methods = {arm: digest(arm.encode()) for arm in ARMS}
    commits = {arm: {'input_sha256': packet, 'method_sha256': pin, 'status': 'validated_commitment',
                     'received_at_utc': (phases['decision'] + timedelta(seconds=1)).isoformat()}
               for arm, pin in methods.items()}
    late = deepcopy(commits)
    late['agent']['received_at_utc'] = phases['response_deadline'].isoformat()

    def verify_commits(rows=commits, predictor_at=None):
        received = predictor_at or phases['decision'] - timedelta(seconds=1)
        return validate_commitments(packet, phases['decision'], received, rows, methods, phases)

    wrong_packet = deepcopy(commits)
    wrong_packet['kalman_online']['input_sha256'] = digest(b'different')
    checks = {
        'common_sealed_packet_and_methods': verify_commits() == {},
        'deadline_tie_is_late': verify_commits(late) == {'agent': 'outside_common_response_window'},
        'buy_terms_do_not_apply_to_sell': term_rules(term, cash, exit_at, 'sell', portfolio['exit_tif'],
                                                    (request, buy_raw), buy_seals) is None,
        'exit_requires_in_force_terms': term_rules(term, cash, exit_at, 'sell', portfolio['exit_tif'],
                                                  (request, expired_raw), expired_seals) is None,
        'entry_staleness_withholds_return': stale_entry['fully_liquidated_return'] is None,
        'exit_staleness_withholds_return': stale_sale['fully_liquidated_return'] is None,
        'phase_tie_excludes_exit_level': tied_sale['fully_liquidated_return'] is None,
        'separate_entry_and_exit_fees': valid['entry']['fill']['pUSD_fee_atoms'] != valid['exit']['fill']['fee_atoms']
            and min(valid['entry']['fill']['pUSD_fee_atoms'], valid['exit']['fill']['fee_atoms']) > 0,
        'full_exit_reconciles_exact_event_return': paired['aggregate']['event_equal_mean_agent_minus_kalman']
            == valid['fully_liquidated_return'],
        'intentional_flat_is_zero': control['aggregate']['event_equal_mean_agent_minus_kalman']
            == {'numerator': '0', 'denominator': '1'},
        'unresolved_inventory_remains_unavailable': residual['residual_share_atoms'] > 0
            and missing['aggregate'] is None and missing['unavailable_paired_events'] == 1,
    }
    for name, rows, predictor_at in (('different_packet_rejected', wrong_packet, None),
                                      ('predictor_tied_to_cutoff_rejected', commits, phases['decision'])):
        try:
            verify_commits(rows, predictor_at)
        except ValueError:
            checks[name] = True
    require(len(checks) == 13 and all(checks.values()), f'Artificial candidate preflight failed: {checks}')
    return checks


def main():
    parser = argparse.ArgumentParser(description='Offline preflight for an unadopted prospective paper protocol.')
    parser.add_argument('--project', type=Path, default=HERE.parent)
    parser.add_argument('--example-close', default='2000-01-01T16:00:00Z')
    parser.add_argument('--rehearse', action='store_true')
    args = parser.parse_args()
    raw = (args.project / 'configs' / CONFIG).read_bytes()
    draft = json.loads(raw)
    phases = clocks(draft, args.example_close)
    result = route_readiness(draft, read_pinned_evidence(args.project, draft))
    result.update(protocol_id=draft['protocol_id'], protocol_sha256=digest(raw),
                  illustrative_clock={key: at.isoformat() for key, at in phases.items()},
                  synthetic_checks=rehearse(draft, phases) if args.rehearse else {},
                  market_requests=0, model_calls=0, formal_scores=0, orders_sent=0)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
