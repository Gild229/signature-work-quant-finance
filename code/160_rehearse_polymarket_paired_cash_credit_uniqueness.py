import argparse
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
PREVIOUS = HERE / '113_rehearse_polymarket_paired_cash_ledger.py'
PREVIOUS_DIGEST = '1d97a4fc2fbecf00920ce8c93a8de29063da86a8e488b1bff448bbcb3d4b83fd'
VERSION = 'paired_pusd_cash_credit_identity_v2'


def checksum(path):
    return sha256(path.read_bytes()).hexdigest()


if checksum(PREVIOUS) != PREVIOUS_DIGEST:
    raise ValueError('The sealed legacy cash reconciler changed')

CASH = runpy.run_path(str(PREVIOUS))
RECONCILE = CASH['paired']
ARMS = CASH['ARMS']


def paired(event, methods, books, terms, settlement, credits):
    result = RECONCILE(event, methods, books, terms, settlement, credits)
    seen = set()
    horizon = event.clock.account_as_of
    for arm, account in result['accounts'].items():
        if 'pUSD_conversion_credits_atoms' not in account:
            continue
        recognized = 0
        for condition, credit in credits[arm].items():
            entitlement = account['protocol_payout_entitlement_by_condition'][condition]
            if entitlement is None:
                continue
            atoms = CASH['recognized_credit'](credit, entitlement, event.key, arm, horizon, seen)
            if atoms is not None:
                recognized += atoms
        if recognized != account['pUSD_conversion_credits_atoms']:
            raise ValueError('Paired cash-credit evidence does not reconcile to the arm account')
    return result


def fixture():
    inherited = CASH['fixture']
    namespace = inherited.__globals__
    original = namespace['paired']
    reference = inherited()
    cases = []

    def control(event, methods, books, terms, settlement, credits):
        if not cases:
            cases.append((event, methods, books, terms, settlement, credits))
        return paired(event, methods, books, terms, settlement, credits)

    namespace['paired'] = control
    try:
        repeated = inherited()
    finally:
        namespace['paired'] = original
    if repeated != reference or len(repeated['checks']) != 18 or not all(repeated['checks'].values()):
        raise ValueError('A sealed artificial cash control changed under the new paired reconciler')

    event, methods, books, terms, settlement, credits = cases[0]
    condition, = credits['agent']
    agent, kalman = (credits[arm][condition] for arm in ARMS)
    distinct = paired(event, methods, books, terms, settlement, credits)
    shared_claim = agent['entitlement_projection_sha256'] == kalman['entitlement_projection_sha256']
    distinct_transfers = agent['credit_evidence_sha256'] != kalman['credit_evidence_sha256']
    alias = {**kalman, 'credit_evidence_sha256': agent['credit_evidence_sha256']}
    duplicate = {'agent': {condition: agent}, 'kalman': {condition: alias}}
    legacy_duplicate = RECONCILE(event, methods, books, terms, settlement, duplicate)
    legacy_credited = [legacy_duplicate['accounts'][arm]['pUSD_conversion_credits_atoms'] for arm in ARMS]
    try:
        paired(event, methods, books, terms, settlement, duplicate)
    except ValueError as error:
        rejected = str(error) == 'Cash credit does not match the unique identified entitlement'
    else:
        rejected = False

    after_horizon = event.clock.account_as_of + timedelta(seconds=1)
    future = {arm: {condition: {**credit, 'available_at_utc': after_horizon}}
              for arm, credit in (('agent', agent), ('kalman', alias))}
    pending = paired(event, methods, books, terms, settlement, future)
    checks = {
        'common_settlement_with_distinct_cash_transfer_proofs': shared_claim and distinct_transfers
        and all(distinct['accounts'][arm]['pUSD_conversion_credits_atoms'] == 990_000 for arm in ARMS),
        'duplicate_transfer_accepted_in_legacy_and_rejected_in_v2': legacy_credited == [990_000, 990_000] and rejected,
        'unrecognized_future_claims_leave_cash_pending': pending['agent_minus_kalman_exact_net_return'] is None
        and all(pending['accounts'][arm]['pUSD_conversion_credits_atoms'] == 0 for arm in ARMS),
    }
    if not all(checks.values()):
        raise ValueError(f'Artificial paired cash-credit regression failed: {checks}')
    return {'artificial_only': True, 'paired_cash_reconciler_version': VERSION,
            'legacy_checks_repeated': repeated['checks'], 'cash_credit_regression_checks': checks,
            'legacy_reproduced_duplicate_credit_atoms_by_arm': dict(zip(ARMS, legacy_credited, strict=True))}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    result = fixture()
    args.output.mkdir(exist_ok=False)
    detail = args.output / 'artificial_paired_cash_credit_checks.json'
    detail.write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
    receipt = {'state': 'artificial_v2_paired_credit_uniqueness_verified',
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'paired_cash_reconciler_version': VERSION,
               'runner': str(Path(__file__).resolve()), 'runner_sha256': checksum(Path(__file__)),
               'source_files_sha256': {str(PREVIOUS): checksum(PREVIOUS)},
               'legacy_artificial_checks_passed_with_v2': len(result['legacy_checks_repeated']),
               'additional_artificial_checks_passed': len(result['cash_credit_regression_checks']),
               'any_formal_accounting_endpoint_selected': False, 'actual_market_outcomes_read': 0,
               'actual_strategies_evaluated': 0, 'orders_sent': 0, 'network_requests': 0,
               'files_sha256': {detail.name: checksum(detail)}}
    (args.output / 'completion.json').write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n')
    print(f'{receipt["legacy_artificial_checks_passed_with_v2"]} retained artificial checks and '
          f'{receipt["additional_artificial_checks_passed"]} credit regressions passed')


if __name__ == '__main__':
    main()
