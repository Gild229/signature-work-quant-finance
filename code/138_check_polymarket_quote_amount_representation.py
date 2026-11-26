import argparse
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from math import lcm
from pathlib import Path
import runpy
from types import SimpleNamespace


ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
JOIN = ROOT / 'polymarket_nov24_prior_quote_fill_check_20261126'
FEE = ROOT / 'polymarket_nov21_24_fee_arithmetic_20261126'
EARLY = ROOT / 'polymarket_nov21_fee_book_witness_20261126'
EARLY_CASH = ROOT / 'polymarket_nov21_23_precutoff_fee_transfers_20261126'
SOURCE_FILES = (('prior_quote_and_observed_fill.json', JOIN), ('observed_candidate_fee_arithmetic.json', FEE))
CASH_RUNNER = Path(__file__).with_name('113_rehearse_polymarket_paired_cash_ledger.py')
ATOM = 10**6


def require(predicate, reason):
    if not predicate:
        raise ValueError(reason)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_bound(folder, leaf, sources):
    receipt_path = folder / 'completion.json'
    receipt = json.loads(receipt_path.read_bytes())
    path = folder / leaf
    require(digest(path) == receipt['files_sha256'][leaf], 'Source receipt and retained bytes disagree')
    sources[str(path)] = digest(path)
    sources[str(receipt_path)] = digest(receipt_path)
    return json.loads(path.read_bytes())


def integer_atoms(value):
    capacity = Fraction(Decimal(value)) * ATOM
    require(capacity.denominator == 1 and capacity > 0, 'Amount is not positive exact six-decimal atoms')
    return capacity.numerator


def exact_chunk_for_principal(price, declared_share_step_atoms, share_decimals=6, cash_decimals=6):
    require(type(declared_share_step_atoms) is int and declared_share_step_atoms > 0
            and type(share_decimals) is int and share_decimals >= 0
            and type(cash_decimals) is int and cash_decimals >= 0, 'Supply explicit positive step and amount precision')
    require(isinstance(price, Fraction) and 0 < price < 1, 'Supply a valid exact native quote price')
    cash_atoms_per_share_atom = price * Fraction(10**cash_decimals, 10**share_decimals)
    return lcm(declared_share_step_atoms, cash_atoms_per_share_atom.denominator)


def check_observed_arithmetic(point, price, shares, gross, fee, total):
    cash = runpy.run_path(str(CASH_RUNNER))
    level = SimpleNamespace(asks=((Decimal(point['prior_best_ask_price_pusd']), Decimal(point['prior_best_ask_shares'])),))
    chunk = exact_chunk_for_principal(price, 1)
    results = {}
    for rounding in ('floor', 'nearest_half_up'):
        convention = cash['FEE']['FeeConvention'](rate=Decimal('0.01'), exponent=1, rounding=rounding,
            rounding_decimal_places=5, aggregation='aggregate_vwap', share_decimals=6, collateral_decimals=6)
        result = cash['quote_walk'](level, shares, price, total, chunk, False, convention)
        require(result['status'] == 'filled' and (result['filled_atoms'], result['pUSD_principal_atoms'],
                result['pUSD_fee_atoms'], result['pUSD_debit_atoms']) == (shares, gross, fee, total),
                'Existing ledger kernel failed to reproduce known observed cash components')
        results[rounding] = result
    return {'scope': 'Known executed amount and earlier displayed level used as algebra inputs',
            'share_chunk_for_exact_cash_arithmetic_atoms': chunk, 'two_candidate_conventions_reproduce_observed_cash': results,
            'candidate_rate': '0.01', 'candidate_rounding_precision_decimals': 5,
            'fee_convention_identified': False, 'original_request_size_or_price_limit_recovered': False,
            'source_sha256': {str(path): digest(path) for path in (CASH_RUNNER, cash['SOURCES']['fee'])}}


def early_quote_precision(sources):
    book_rows = read_bound(EARLY, 'exact_prior_native_books.json', sources)
    transfer_rows = read_bound(EARLY_CASH, 'verified_aggregate_fee_transfers.json', sources)
    witness = json.loads((EARLY / 'completion.json').read_bytes())['exact_fee_print']
    require(witness['aggregate_cash_transfer_verified'], 'Earlier quote has no independently verified matched cash flow')
    book, = (row for row in book_rows if row['same_retained_witness'] and row['earlier_on_both_clocks'])
    transfer, = (row for row in transfer_rows if all(row[key] == witness[key]
                 for key in ('transaction_hash', 'condition_id', 'asset_id')))
    require(transfer['observed_aggregate_fee_and_taker_cash_debit_verified'], 'Cash debit or fee transfer is unverified')
    price, display = (Decimal(value) for value in book['asks'][0])
    shares, gross, fee, debit = (int(transfer[key]) for key in ('shares_units', 'gross_collateral_units',
                                'fee_collateral_units', 'taker_total_collateral_outflow_units'))
    require(shares <= integer_atoms(display) and gross + fee == debit
            and fee == witness['fee_collateral_atoms_observed'], 'Earlier observed quantities or cash do not reconcile')
    public_quote_difference = Fraction(price) * shares - gross
    return {'date_et': witness['event_date_et'], 'received_clock_quote_lead_ms': book['collector_lead_ms'],
            'venue_clock_quote_lead_ms': book['venue_lead_ms'], 'best_displayed_ask_pUSD_per_share': str(price),
            'shares_atoms': shares, 'gross_pUSD_atoms': gross, 'fee_pUSD_atoms': fee, 'total_pUSD_atoms': debit,
            'unrounded_public_ask_times_quantity_minus_observed_gross_pUSD_atoms': {
                'numerator': public_quote_difference.numerator, 'denominator': public_quote_difference.denominator},
            'exact_venue_principal_rounding_inferred': False,
            'observed_book_is_counterfactual_arrival_state': False}


def analyze():
    sources = {}
    point, observed = (read_bound(folder, leaf, sources) for leaf, folder in SOURCE_FILES)
    identity = ('condition_id', 'asset_id', 'transaction_hash')
    matching = [row for row in observed if all(row[key] == point[key] for key in identity)]
    require(len(matching) == 1 and point['taker_side'] == 'BUY', 'Expected one exact observed buy with independent fee accounting')
    matched = matching[0]
    price = Fraction(Decimal(point['prior_best_ask_price_pusd']))
    shares = integer_atoms(point['observed_fill_shares'])
    displayed = integer_atoms(point['prior_best_ask_shares'])
    gross = integer_atoms(point['observed_gross_cost_pusd'])
    fee = integer_atoms(point['observed_taker_fee_pusd'])
    total = integer_atoms(point['observed_total_cost_pusd'])
    require(price * shares == gross and gross + fee == total and shares <= displayed,
            'Prior best displayed ask does not reconcile to the observed order components')
    require((shares, gross, fee) == tuple(matched[key] for key in ('observed_aggregate_shares_atoms',
            'observed_aggregate_gross_collateral_atoms', 'observed_fee_collateral_atoms')),
            'Observed chain amounts and displayed quote join disagree')

    step_tests = []
    for tested_step in (1, 100, 10000, ATOM):
        chunk = exact_chunk_for_principal(price, tested_step)
        step_tests.append({'explicit_amount_step_atoms_for_arithmetic_only': tested_step,
                           'smallest_compatible_exact_principal_share_chunk_atoms': chunk,
                           'observed_fill_multiple_of_declared_step': shares % tested_step == 0,
                           'observed_fill_multiple_of_exact_principal_chunk': shares % chunk == 0})
    early = early_quote_precision(sources)
    result = {'status': 'two_observed_cash_diagnostics_with_one_exact_execution_kernel_regression',
              'quote_received_before_trade_ms_in_retained_archive': point['quote_to_trade_received_ms'],
              'observed_price_pUSD_per_share': point['observed_fill_price_pusd'],
              'observed_fill_share_atoms': shares, 'earlier_ask_displayed_share_atoms': displayed,
              'observed_gross_pUSD_atoms': gross, 'observed_fee_pUSD_atoms': fee, 'observed_total_pUSD_atoms': total,
              'step_diagnostics': step_tests, 'minimum_order_or_venue_size_increment_inferred': False,
              'observed_qty_fits_whole_share_fixture_step': shares % ATOM == 0,
              'ledger_kernel_observed_quantity_arithmetic_checks': check_observed_arithmetic(point, price, shares, gross, fee, total),
              'second_pre_cutoff_quote_and_observed_cash': early,
              'quote_to_hypothetical_arrival_verified': False, 'hypothetical_orders_simulated': 0,
              'research_strategy_returns': 0, 'source_sha256': sources}
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = analyze()
    result['recorded_at_utc'] = datetime.now(UTC).isoformat()
    result['runner_sha256'] = digest(Path(__file__))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    stage = args.output.with_suffix('.tmp')
    stage.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    stage.replace(args.output)
    print('Two observed quote-to-cash diagnostics; one exact execution-kernel regression.')


if __name__ == '__main__':
    main()
