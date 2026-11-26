import argparse
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from pathlib import Path


ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
FEE_SOURCE = ROOT / 'polymarket_nov21_24_native_fee_field_20261126'
ARITHMETIC = ROOT / 'polymarket_nov21_24_fee_arithmetic_20261126'
EARLY_21 = ROOT / 'polymarket_nov21_fee_book_witness_20261126'
EARLY_22 = ROOT / 'polymarket_nov22_fee_book_witness_20261126'
EARLY_23 = ROOT / 'polymarket_nov23_fee_book_witness_20261126'
PRIOR_HOUR_23 = ROOT / 'polymarket_nov23_prior_hour_fee_book_20261126'
DEFAULT_23 = ROOT / 'polymarket_nov23_t05_default_fee_book_witness_20261126'
LATE_24 = ROOT / 'polymarket_nov24_fee_book_witness_20261126'
LATE_AMOUNT = ROOT / 'polymarket_nov24_prior_quote_fill_check_20261126'
EVENTS = ROOT / 'polymarket_nov21_24_shared_development_events_20261126'
IDENTITY = ('event_date_et', 'condition_id', 'asset_id', 'transaction_hash')


def require(predicate, reason):
    if not predicate:
        raise ValueError(reason)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def key(row):
    return tuple(row[field] for field in IDENTITY)


def read_bound(directory, leaf, sources):
    receipt_path = directory / 'completion.json'
    receipt = json.loads(receipt_path.read_bytes())
    path = directory / leaf
    require(digest(path) == receipt['files_sha256'][leaf], f'Byte binding failed for {path}')
    sources[str(path)] = digest(path)
    sources[str(receipt_path)] = digest(receipt_path)
    return receipt, json.loads(path.read_bytes())


def exact_utc(value):
    moment = datetime.fromisoformat(value)
    require(moment.utcoffset() == UTC.utcoffset(moment), 'Expected an explicit UTC clock')
    return moment


def lead_ms(book, trade):
    delta = exact_utc(trade) - exact_utc(book)
    microseconds = (delta.days * 86400 + delta.seconds) * 10**6 + delta.microseconds
    require(microseconds % 1000 == 0, 'Observer clock difference is not an exact millisecond')
    return microseconds // 1000


def early_book_evidence(directory, sources):
    receipt, rows = read_bound(directory, 'exact_prior_native_books.json', sources)
    point = receipt['exact_fee_print']
    eligible = [row for row in rows if row['same_retained_primary'] and row['same_retained_witness']
                and row['earlier_on_both_clocks'] and row['depth_status'] == 'valid_uncrossed_two_sided']
    result = []
    for row in eligible:
        collector = lead_ms(row['received_at_utc'], point['archive_received_at_utc'])
        venue = lead_ms(row['venue_at_utc'], point['archive_venue_at_utc'])
        require(collector == row['collector_lead_ms'] > 0 and venue == row['venue_lead_ms'] > 0,
                'Retained quote provenance and clock calculation differ')
        require(row['trade_provenance']['row_ordinal'] == point['archive_row_ordinal'], 'Related trade ordinal differs')
        result.append({'book_ordinal': row['book_row_ordinal'], 'trade_ordinal': point['archive_row_ordinal'],
                       'collector_lead_ms': collector, 'venue_lead_ms': venue,
                       'same_retained_observer': row['book_provenance']['source_witness'],
                       'book_received_at_utc': row['received_at_utc'], 'best_ask': row['asks'][0],
                       'source': str(directory / 'completion.json')})
    return key(point), {'books': result, 'complete_on_selected_source_and_window': receipt['lean_projection_complete'],
                        'window_start_inclusive_utc': receipt['start_utc_inclusive'],
                        'window_end_exclusive_utc': receipt['end_utc_exclusive'],
                        'search_source': str(directory / 'completion.json')}


def late_book_evidence(sources):
    _, joined = read_bound(LATE_24, 'fee_book_witness_pair.json', sources)
    point = joined['point']
    _, amount = read_bound(LATE_AMOUNT, 'prior_quote_and_observed_fill.json', sources)
    require(all(point[field] == amount[field] for field in IDENTITY[1:]), 'Late quote amount uses a different fill identity')
    require(set(joined['records']) == {'book', 'last_trade_price'}, 'The prior book and exact trade must be separate observations')
    book, trade = (joined['records'][role] for role in ('book', 'last_trade_price'))
    collector = lead_ms(book['collector_received_at_utc'], trade['collector_received_at_utc'])
    venue = lead_ms(book['venue_at_utc'], trade['venue_at_utc'])
    require(joined['same_retained_witness'] and book['source_witness'] == trade['source_witness']
            and book['is_primary_copy'] and trade['is_primary_copy']
            and collector == joined['archive_collector_difference_ms'] > 0
            and venue == joined['venue_timestamp_difference_ms'] > 0,
            'The late receipt is missing a strict same-observer quote lead')
    example = {'book_ordinal': book['row_ordinal'], 'trade_ordinal': trade['row_ordinal'],
               'collector_lead_ms': collector, 'venue_lead_ms': venue,
               'same_retained_observer': book['source_witness'], 'book_received_at_utc': book['collector_received_at_utc'],
               'best_ask': [amount['prior_best_ask_price_pusd'], amount['prior_best_ask_shares']],
               'source': str(LATE_24 / 'completion.json')}
    return key(point), {'books': [example], 'complete_on_selected_source_and_window': None,
                        'search_source': str(LATE_24 / 'completion.json')}


def aggregate(optional_early=()):
    sources = {}
    _, fees = read_bound(FEE_SOURCE, 'observed_native_fee_metadata.json', sources)
    _, comparisons = read_bound(ARITHMETIC, 'observed_candidate_fee_arithmetic.json', sources)
    _, date_records = read_bound(EVENTS, 'event_index.json', sources)
    cutoff_by_date = {row['event_date_et']: exact_utc(row['decision_time_utc']) for row in date_records['events']}
    fee_index = {key(row): row for row in fees}
    arithmetic = {key(row): row for row in comparisons}
    require(len(fee_index) == len(fees) and len(arithmetic) == len(comparisons) and set(arithmetic) <= set(fee_index),
            'Missing or duplicate observed charge identity')
    candidates = [early_book_evidence(path, sources) for path in (EARLY_21, EARLY_22, EARLY_23, *optional_early)]
    candidates.append(late_book_evidence(sources))
    require(len(dict(candidates)) == len(candidates) and set(dict(candidates)) <= set(fee_index),
            'Missing or duplicate dated quote-pair identity')
    search_by_case = dict(candidates)
    prior_hour, checked_parts = read_bound(PRIOR_HOUR_23, 'book_points_and_source_coverage.json', sources)
    previous_key = key(prior_hour['exact_retained_fee_trade'])
    require(previous_key in search_by_case and prior_hour['status'] == 'projection_complete'
            and prior_hour['exact_book_observations'] == 0 and not any(part['books'] for part in checked_parts),
            'The scoped previous-hour zero search no longer matches the case inventory')
    supplemental = {'complete_on_selected_sources_and_window': True, 'exact_native_books': 0,
                    'window_start_inclusive_utc': prior_hour['nominal_receive_start_utc_inclusive'],
                    'window_end_exclusive_utc': prior_hour['nominal_receive_end_utc_exclusive'],
                    'searched_lean_parts': [part['lean_file'] for part in checked_parts],
                    'source': str(PRIOR_HOUR_23 / 'completion.json')}
    default_hour, default_books = read_bound(DEFAULT_23, 'exact_prior_native_books.json', sources)
    require(key(default_hour['exact_fee_print']) == previous_key and default_hour['lean_projection_complete']
            and default_hour['exact_native_books'] == 0 and default_books == [],
            'The default same-hour search no longer matches the scoped empty result')
    supplemental_same_hour = {'complete_on_selected_source_and_window': True, 'exact_native_books': 0,
                              'window_start_inclusive_utc': default_hour['start_utc_inclusive'],
                              'window_end_exclusive_utc': default_hour['end_utc_exclusive'],
                              'searched_lean_part': default_hour['lean_file'],
                              'source': str(DEFAULT_23 / 'completion.json')}
    result = []
    for identity, row in sorted(fee_index.items()):
        math = arithmetic.get(identity)
        outcomes = None if math is None else {
            item['rounding']: item['exact_observed_fee_match'] for item in math['comparisons']
            if item['aggregation'] == 'aggregate_vwap' and item['rounding_decimal_places'] == 5
        }
        searched = search_by_case.get(identity)
        books = None if searched is None else searched['books']
        if math is not None and books:
            for book in books:
                gross_at_displayed_ask = Fraction(Decimal(book['best_ask'][0])) * math['observed_aggregate_shares_atoms']
                residual = gross_at_displayed_ask - math['observed_aggregate_gross_collateral_atoms']
                book['displayed_ask_times_observed_quantity_minus_accounted_gross_atoms'] = {
                    'numerator': residual.numerator, 'denominator': residual.denominator}
        result.append({'identity': {field: row[field] for field in IDENTITY},
                       'trade_receipt_utc': row['archive_received_at_utc'], 'chain_inclusion_utc': row['chain_inclusion_time_utc'],
                       'trade_received_before_development_decision_cutoff': exact_utc(row['archive_received_at_utc']) < cutoff_by_date[row['event_date_et']],
                       'paid_fee_atoms': row['fee_collateral_atoms_observed'], 'collateral_decimals': row['fee_collateral_decimals'],
                       'native_fee_rate_bps_field': row['native_fee_rate_bps'],
                       'cash_transfer_confirmation_present': row['aggregate_cash_transfer_verified'],
                       'candidate_aggregate_0_01_exponent_1_rounding_match': outcomes,
                       'prior_native_same_observer_books': books,
                       'recorded_quote_search': None if searched is None else {field: value for field, value in searched.items() if field != 'books'},
                       'supplemental_previous_hour_quote_search': supplemental if identity == previous_key else None,
                       'supplemental_default_same_hour_quote_search': supplemental_same_hour if identity == previous_key else None,
                       'decision_time_order_arrival_authenticated': False})
    paired = [row for row in result if row['prior_native_same_observer_books']]
    return {'scope': 'Known exact fee points on development dates; case inventory',
            'observed_fee_cases': len(result), 'verified_transfer_cases': sum(row['cash_transfer_confirmation_present'] for row in result),
            'cases_with_bound_earlier_native_book': len(paired), 'bound_book_and_fee_dates': sorted({row['identity']['event_date_et'] for row in paired}),
            'paired_fee_trades_received_before_development_cutoff': sum(row['trade_received_before_development_decision_cutoff'] for row in paired),
            'failed_or_unscanned_cases_assigned_no_historical_book': False,
            'market_taker_fee_rule_authenticated_for_interval': False,
            'new_provider_requests': 0, 'market_strategy_results': 0, 'cases': result, 'source_sha256': sources}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--early-witness-directory', action='append', type=Path, default=[])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = aggregate(args.early_witness_directory)
    output['runner_sha256'] = digest(Path(__file__))
    output['recorded_at_utc'] = datetime.now(UTC).isoformat()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    stage = args.output.with_suffix('.tmp')
    stage.write_text(json.dumps(output, indent=2, sort_keys=True) + '\n')
    stage.replace(args.output)
    print(f"{output['cases_with_bound_earlier_native_book']} of {output['observed_fee_cases']} known fee cases have earlier observer-bound books")


if __name__ == '__main__':
    main()
