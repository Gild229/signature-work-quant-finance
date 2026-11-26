import argparse
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
CASH_SOURCE = HERE / '113_rehearse_polymarket_paired_cash_ledger.py'
BENCHMARK_SOURCE = HERE / '124_rehearse_polymarket_benchmark_end_to_end.py'
CASH = runpy.run_path(str(CASH_SOURCE))
ARMS = CASH['ARMS']
PAYOUT = CASH['PAYOUT']
COLLATERAL = PAYOUT['POSITION']['COLLATERALS']['USDC.e']
VALUATION_FIELDS = {'valuation_policy_id', 'quote_cash_address', 'pUSD_per_underlying_atom_ratio',
                    'expected_conversion_fee_fraction', 'fixed_conversion_cost_pUSD_atoms_per_condition'}


def require(predicate, reason):
    if not predicate:
        raise ValueError(reason)


def ratio(words, *, positive):
    require(isinstance(words, list) and len(words) == 2 and all(type(value) is int for value in words),
            'Valuation ratios must use exact integer numerator and denominator')
    numerator, denominator = words
    require(denominator > 0 and (numerator > 0 if positive else numerator >= 0), 'Invalid valuation ratio')
    return Fraction(numerator, denominator)


def fraction(value):
    return {'numerator': str(value.numerator), 'denominator': str(value.denominator)}


def valuation_values(policy):
    require(isinstance(policy, dict) and policy.keys() == VALUATION_FIELDS
            and isinstance(policy['valuation_policy_id'], str) and policy['valuation_policy_id'].strip()
            and policy['quote_cash_address'] == CASH['PUSD'], 'Specify an explicit labelled pUSD valuation policy')
    rate = ratio(policy['pUSD_per_underlying_atom_ratio'], positive=True)
    variable = ratio(policy['expected_conversion_fee_fraction'], positive=False)
    fixed = policy['fixed_conversion_cost_pUSD_atoms_per_condition']
    require(0 <= variable <= 1 and type(fixed) is int and fixed >= 0, 'Invalid conversion costs')
    return rate, variable, fixed


def mark_account(event, arm, account, credits, terms, used_credits):
    start = account['pUSD_starting_atoms']
    require(type(start) is int and start > 0, 'Expected a positive exact account starting value')
    if 'pUSD_after_entries_atoms' not in account:
        require(not credits, 'Unavailable execution account cannot carry unverified settlement credits')
        return {'status': 'execution_unavailable', 'upstream_status': account['status'],
                'starting_pUSD_atoms': start, 'spendable_pUSD_atoms': None,
                'accrued_receivable_pUSD_atoms': None, 'economic_equity_pUSD_atoms': None,
                'economic_net_return': None}

    rate, variable, fixed = terms
    entries = account['executions']
    held = account['position_atoms_by_condition']
    entitlements = account['protocol_payout_entitlement_by_condition']
    derived_positions = {key: {row['asset_id']: row['filled_atoms']} for key, row in entries.items() if row['filled_atoms']}
    require(derived_positions == held and held.keys() == entitlements.keys() and set(credits) <= set(held),
            'The executed shares, settled positions, or credit conditions do not reconcile')
    after_entry = account['pUSD_after_entries_atoms']
    require(type(after_entry) is int and after_entry == start - sum(row['pUSD_debit_atoms'] for row in entries.values())
            and after_entry >= 0, 'Entry debits do not reconcile before valuation')

    received = 0
    missing = []
    receivables = {}
    horizon = event.clock.account_as_of
    for condition, entitlement in entitlements.items():
        if entitlement is None:
            missing.append(condition)
            continue
        require(entitlement['condition_id'] == condition and entitlement['entitlement_collateral_address'] == COLLATERAL,
                'Payout evidence has the wrong condition or underlying collateral')
        release = PAYOUT['strict_utc'](datetime.fromisoformat(entitlement['resolution_usable_at_utc']))
        require(release <= horizon, 'A future payout cannot mark equity at this horizon')
        owed = entitlement['total_entitlement_collateral_base_units']
        require(type(owed) is int and owed >= 0, 'Invalid exact entitlement amount')
        if not owed:
            require(condition not in credits, 'Zero payout cannot carry an attributed credit')
            continue
        recognized = CASH['recognized_credit'](credits.get(condition), entitlement, event.key, arm, horizon, used_credits)
        if recognized is not None:
            received += recognized
            continue
        receivables[condition] = max(Fraction(0), owed * rate * (1 - variable) - fixed)

    require(received == account['pUSD_conversion_credits_atoms'], 'Cash maturity evidence differs from the execution account')
    spendable = after_entry + received
    economic = None
    if not missing:
        economic = spendable + sum(receivables.values(), Fraction(0))
    return {'status': 'pending_payout_evidence' if missing else 'marked_economic_equity',
            'upstream_status': account['status'], 'starting_pUSD_atoms': start,
            'spendable_pUSD_atoms': spendable, 'recognized_cash_credit_pUSD_atoms': received,
            'unmarked_conditions': missing, 'receivables_by_condition_pUSD_atoms': {key: fraction(value) for key, value in receivables.items()},
            'accrued_receivable_pUSD_atoms': None if missing else fraction(sum(receivables.values(), Fraction(0))),
            'economic_equity_pUSD_atoms': None if economic is None else fraction(economic),
            'economic_net_return': None if economic is None else fraction(Fraction(economic - start, start))}


def economic_paired_values(event, account_pair, credits, valuation_policy):
    terms = valuation_values(valuation_policy)
    accounts = account_pair['accounts']
    require(set(accounts) == set(credits) == set(ARMS), 'Each arm requires the same valuation horizon and one explicit credit map')
    require(len({account['pUSD_starting_atoms'] for account in accounts.values()}) == 1,
            'Paired arms need the same starting value')
    used_credits = set()
    data = {arm: mark_account(event, arm, accounts[arm], credits[arm], terms, used_credits) for arm in ARMS}
    values = [data[arm]['economic_net_return'] for arm in ARMS]
    spread = None
    if all(value is not None for value in values):
        spread = fraction(Fraction(int(values[0]['numerator']), int(values[0]['denominator']))
                          - Fraction(int(values[1]['numerator']), int(values[1]['denominator'])))
    return {'economic_endpoint': 'explicit_paper_accrued_settlement_value', 'event_group': event.key,
            'account_horizon_utc': event.clock.account_as_of.isoformat(), 'valuation_policy': valuation_policy,
            'economic_agent_minus_kalman': spread, 'accounts': data,
            'redeemable_cash_claim': 'Recognized cash only; expected receivables cannot fund another order',
            'formal_primary_endpoint_selected': False}


def fixture_cases():
    benchmark = runpy.run_path(str(BENCHMARK_SOURCE))
    policy = {'valuation_policy_id': 'artificial_accrued_test_only', 'quote_cash_address': CASH['PUSD'],
              'pUSD_per_underlying_atom_ratio': [1, 1], 'expected_conversion_fee_fraction': [0, 1],
              'fixed_conversion_cost_pUSD_atoms_per_condition': 5000}
    cases = [('agent', 'agent_only_fills'), ('kalman', 'kalman_only_fills'), ('agent', 'late_cash_credit'),
             ('agent', 'missing_native_book')]
    values, fixture_inputs = {}, {}
    with TemporaryDirectory() as folder:
        for day, (payer, scenario) in enumerate(cases, start=1):
            _, event, source = benchmark['fixture_event'](day, scenario)
            condition, (yes, _) = event.roster[0]
            ledger = benchmark['run_fixture'](Path(folder), day, payer, scenario)['cash_ledger']
            credits = {arm: {} for arm in ARMS}
            if scenario != 'missing_native_book':
                credits[payer][condition] = benchmark['fixture_cash_credit'](source, event, yes, payer, scenario)
            values[scenario] = economic_paired_values(event, ledger, credits, policy)
            fixture_inputs[scenario] = event, ledger, credits

    credited = values['agent_only_fills']['accounts']['agent']
    timing = values['late_cash_credit']['accounts']['agent']
    closed_return = {'numerator': '2963', 'denominator': '10000'}
    checks = {
        'credited_payment_not_counted_twice': credited['recognized_cash_credit_pUSD_atoms'] == 995000
        and credited['accrued_receivable_pUSD_atoms'] == {'numerator': '0', 'denominator': '1'},
        'late_credit_is_marked_without_being_spendable': timing['recognized_cash_credit_pUSD_atoms'] == 0
        and timing['spendable_pUSD_atoms'] == 1597600
        and timing['accrued_receivable_pUSD_atoms'] == {'numerator': '995000', 'denominator': '1'},
        'equal_explicit_mark_rule_matches_completed_cash_when_costs_match': timing['economic_net_return'] == credited['economic_net_return'] == closed_return,
        'both_directions_supported': values['kalman_only_fills']['economic_agent_minus_kalman'] ==
        {'numerator': '-2963', 'denominator': '10000'},
        'missing_book_preserved': values['missing_native_book']['economic_agent_minus_kalman'] is None,
    }
    event, ledger, credits = fixture_inputs['late_cash_credit']
    condition, _ = event.roster[0]
    early = replace(event, clock=replace(event.clock, account_as_of=event.clock.cutoff + timedelta(seconds=6)))
    unknown = deepcopy(ledger)
    unknown['accounts']['agent']['protocol_payout_entitlement_by_condition'][condition] = None
    blocked = economic_paired_values(early, unknown, {arm: {} for arm in ARMS}, policy)
    checks['an_unresolved_entitlement_is_not_zero'] = blocked['economic_agent_minus_kalman'] is None and (
        blocked['accounts']['agent']['unmarked_conditions'] == [condition])
    values['unresolved_at_account_horizon'] = blocked
    event_with_cash, complete, posted = fixture_inputs['agent_only_fills']
    partial = deepcopy(posted)
    credited_condition = event_with_cash.roster[0][0]
    partial['agent'][credited_condition]['converted_underlying_atoms'] = 500000
    wrong_cash = deepcopy(complete)
    wrong_cash['accounts']['agent']['pUSD_after_entries_atoms'] += 1
    for name, case_event, case_ledger, case_credits in (
        ('future_release_cannot_value_past_account', early, ledger, credits),
        ('unsupported_partial_credit_rejected', event_with_cash, complete, partial),
        ('inconsistent_entry_cash_rejected', event_with_cash, wrong_cash, posted),
    ):
        try:
            economic_paired_values(case_event, case_ledger, case_credits, policy)
        except ValueError:
            checks[name] = True
        else:
            checks[name] = False
    require(all(checks.values()), f'Accrual fixture failed: {checks}')
    return {'artificial_only': True, 'checks': checks, 'cases': values}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = fixture_cases()
    args.output.mkdir(parents=True, exist_ok=True)
    detail = args.output / 'artificial_accrued_settlement_values.json'
    detail.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    paths = (Path(__file__).resolve(), CASH_SOURCE, BENCHMARK_SOURCE)
    receipt = {'status': 'artificial_paper_accrual_mechanics_verified', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'checks_passed': len(result['checks']), 'artificial_cases': len(result['cases']),
               'formal_valuation_policy_chosen': False, 'actual_market_outcomes_read': 0,
               'actual_market_results': 0, 'orders_sent': 0,
               'source_files_sha256': {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths},
               'files_sha256': {detail.name: hashlib.sha256(detail.read_bytes()).hexdigest()}}
    (args.output / 'completion.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
    print(f"{len(result['cases'])} artificial cases and {len(result['checks'])} checks")


if __name__ == '__main__':
    main()
