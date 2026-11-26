from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PROJECT = Path('/Users/lyc1z/Documents/ChatGPT/SW')
ROOT = PROJECT / 'evidence/restart_20261009'
OUTPUT = ROOT / 'polymarket_nov21_24_execution_parameter_admission_20261126'
STATIC = ROOT / 'polymarket_post_fee_threshold_identity_20261126'
TIMELINE = ROOT / 'polymarket_nov21_24_combined_direct_ladder_timeline_20261126'
EXECUTION = ROOT / 'polymarket_nov21_24_common_execution_evidence_20261126'
DISPLAY = ROOT / 'polymarket_nov21_24_paired_displayed_depth_20261126'
TICK = ROOT / 'polymarket_nov21_24_archived_tick_grid_20261126'
TICK_WITNESS = ROOT / 'polymarket_nov24_tick_change_witnesses_20261126'
DOCS = ROOT / 'polymarket_dated_fee_documents_20261126'
FEES = ROOT / 'polymarket_nov21_23_precutoff_taker_fees_20261126'
FEE_CASH = ROOT / 'polymarket_nov21_23_precutoff_fee_transfers_20261126'
AFTER_CUTOFF = ROOT / 'polymarket_post_fee_taker_sample_20261126'
FEE_MATH = ROOT / 'polymarket_nov21_24_fee_arithmetic_20261126'
TRADE_WITNESS = ROOT / 'polymarket_nov24_fee_book_witness_20261126'
SHARED = ROOT / 'polymarket_nov21_24_shared_development_events_20261126'
DAYS = tuple(f'2026-11-{day}' for day in range(21, 25))
SIDES = ('yes', 'no')
PARAMS = ('minimum_order_size_shares', 'active_tick_pusd_per_share', 'taker_fee_coefficient', 'taker_fee_rounding')
TICKS_TO_COMPARE = ('0.01', '0.001', '0.0001')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return sha256(data).hexdigest()


def sealed(directory, name, bindings):
    receipt_path, path = directory / 'completion.json', directory / name
    manifest_raw, raw = receipt_path.read_bytes(), path.read_bytes()
    manifest = json.loads(manifest_raw)
    require((manifest.get('files_sha256') or manifest['artifact_files_sha256'])[name] == sha(raw), f'Bound receipt mismatch: {path}')
    bindings.update({str(receipt_path): sha(manifest_raw), str(path): sha(raw)})
    return manifest, ([json.loads(line) for line in raw.splitlines()] if path.suffix == '.jsonl' else json.loads(raw))


def utc(value):
    result = datetime.fromisoformat(value)
    require(result.utcoffset() == timedelta(0), 'Expected exact original UTC timestamp')
    return result.astimezone(UTC)


def checked_runner(receipt, filename, bindings):
    path = HERE / filename
    expected = receipt['runner_sha256']
    require(sha(path.read_bytes()) == expected, f'Changed audited source runner: {path}')
    bindings[str(path)] = expected


def keyed(rows, key):
    result = {key(row): row for row in rows}
    require(len(result) == len(rows), 'Ambiguous source identity')
    return result


def clock_key(row, clock_field):
    return row['event_date_et'], row['condition_id'], utc(row[clock_field])


def book_key(row):
    return row['manifest_generation'], row['row_ordinal']


def condition_key(row):
    return row['event_date_et'], row['condition_id']


def native_amount(value):
    require(isinstance(value, str), 'Use retained exact decimal spelling')
    parsed = Decimal(value)
    require(parsed.is_finite() and parsed > 0, 'Invalid actual level or parameter amount')
    return parsed


def current_configuration(event, condition):
    return {'observation_utc': utc(event['observed_at_utc']).isoformat(),
            'source': event['identity_source'], 'minimum_order_size_shares_reported': condition['observed_current_min_order'],
            'market_minimum_tick_reported': condition['observed_current_min_tick'],
            'fee_schedule_reported': condition['observed_current_fee'],
            'historical_parameter_record': False, 'historical_as_of_interval': None}


def historical_parameters():
    return dict.fromkeys(PARAMS)


def admission_status(static_quote, archived_clock):
    require(utc(static_quote['observation_utc']) > archived_clock and static_quote['historical_parameter_record'] is False
            and static_quote['historical_as_of_interval'] is None, 'This gate is for strictly later static reads only')
    return {'historical_parameters': historical_parameters(),
            'status': 'no_authenticated_time_specific_execution_parameters',
            'missing_historical_minimum': 'later_market_metadata_not_a_dated_order_constraint',
            'missing_active_tick': 'book_ladder_granularity_is_not_an_active_tick_record',
            'missing_historical_fee': 'category_schedule_and_exact_charge_examples_do_not_bind_the_quote',
            'missing_historical_rounding': 'sample_arithmetic_does_not_identify_the_venue_rule',
            'quote_parameters_admitted_for_execution': False}


def grid_diagnostic(points, minimum):
    levels = [(native_amount(row[0]), native_amount(row[1])) for row in points]
    require(all(price < 1 for price, size in levels), 'Archived native price outside unit interval')
    return {'displayed_levels': len(levels), 'displayed_levels_with_quantity_below_current_reported_minimum':
            sum(size < minimum for _, size in levels), 'displayed_prices_off_candidate_grid': {
                grid: sum(price % Decimal(grid) != 0 for price, _ in levels) for grid in TICKS_TO_COMPARE}}


def fee_points(bindings, roster, event_index, source_books):
    earlier_report, earlier = sealed(FEES, 'observed_taker_fees.json', bindings)
    _, cash = sealed(FEE_CASH, 'verified_aggregate_fee_transfers.json', bindings)
    later_report, after = sealed(AFTER_CUTOFF, 'observed_taker_fees.json', bindings)
    calc, arithmetic = sealed(FEE_MATH, 'observed_candidate_fee_arithmetic.json', bindings)
    _, witness = sealed(TRADE_WITNESS, 'fee_book_witness_pair.json', bindings)
    checked_runner(calc, '104_check_polymarket_fee_arithmetic.py', bindings)
    require(not earlier_report['settlement_outcomes_used'] and not later_report['outcome_labels_read']
            and calc['chosen_fee_convention'] is None and len(arithmetic) == 4 and calc['candidate_rate'] == '0.01',
            'Unexpected audited fee scope')
    def execution_key(row):
        return condition_key(row) + (row['asset_id'], row['transaction_hash'])
    transfers = keyed(cash, execution_key)
    calculations = keyed(arithmetic, execution_key)
    checked_83 = {}
    for event in event_index.values():
        path = Path(event['packet_path'])
        raw = path.read_bytes()
        require(sha(raw) == event['packet_sha256'], 'Raw shared packet changed since 83')
        bindings[str(path)] = sha(raw)
        checked_83[event['event_date_et']] = json.loads(raw)['observations']
    out = []
    for row in earlier + after:
        market = roster[condition_key(row)]
        exec_key = execution_key(row)
        asset = row['asset_id']
        require(asset in {market[f'{side}_asset_id'] for side in SIDES}, 'Unbound historical fee native asset')
        amount = int(row['fee_collateral_units'])
        collector = utc(row.get('received_at_utc') or row['collector_received_at_utc'])
        venue, chain_clock = utc(row['venue_at_utc']), utc(row['block_time_utc'])
        is_pre = row in earlier
        cutoff = utc(event_index[row['event_date_et']]['decision_time_utc'])
        require((collector < cutoff) is is_pre and venue <= collector < chain_clock and amount > 0, 'Wrong exact fee clock or paid amount')
        cash_verified = row.get('fee_charged_and_collateral_transfers_verified', False)
        archived = None
        if is_pre:
            transfer = transfers[exec_key]
            require(int(transfer['fee_collateral_units']) == int(transfer['fee_recipient_collateral_inflow_units']) == amount
                    and transfer['observed_aggregate_fee_and_taker_cash_debit_verified'] is True
                    and transfer['block_hash'] == row['block_hash'] and transfer['taker_fill_log_index'] == row['taker_fill_log_index'],
                    'Earlier actual fee transfer does not match exact aggregate taker receipt')
            print_row, = [item for item in checked_83[row['event_date_et']]
                          if item['condition_id'] == row['condition_id'] and item['asset_id'] == asset
                          and item['transaction_hash'] == row['transaction_hash']]
            require(utc(print_row['received_at_utc']) == collector and utc(print_row['venue_at_utc']) == venue,
                    'Earlier actual charge does not match 83 packet clocks')
            archived = {key: print_row[key] for key in ('archive_file', 'manifest_generation', 'row_ordinal')}
            cash_verified = True
        candidate = calculations.get(exec_key)
        require((candidate is not None) is cash_verified, 'Unexpected difference between cash-backed points and 104')
        if candidate is not None:
            require(candidate['observed_fee_collateral_atoms'] == amount, '104 used a different observed fee charge')
        out.append({'event_date_et': row['event_date_et'], 'condition_id': row['condition_id'], 'asset_id': asset,
                    'transaction_hash': row['transaction_hash'], 'block_hash': row['block_hash'],
                    'taker_log_index': row['taker_fill_log_index'], 'archive_received_at_utc': collector.isoformat(),
                    'archive_venue_at_utc': venue.isoformat(), 'chain_inclusion_time_utc': chain_clock.isoformat(),
                    'archived_print_identity_from_83': archived, 'fee_collateral_atoms_observed': amount,
                    'fee_collateral_decimals': row['collateral_decimals'], 'aggregate_cash_transfer_verified': cash_verified,
                    'status': 'actual_fee_and_cash_at_exact_taker_transaction' if cash_verified else 'actual_taker_log_fee_only',
                    'sample_fee_arithmetic_at_candidate_rate': None if candidate is None else {'coefficient': calc['candidate_rate'],
                        'exponent': calc['candidate_exponent'], 'tested_results': [
                            {k: comparison[k] for k in ('aggregation', 'rounding', 'rounding_decimal_places', 'status', 'exact_observed_fee_match')}
                            for comparison in candidate['comparisons']]},
                    'extends_to_another_trade_or_quote': False})
    point = witness['point']
    witness_book = witness['records']['book']
    link, = [row for row in out if row['transaction_hash'] == point['transaction_hash']]
    chosen = [ref for ref in source_books.values() if ref['event_date_et'] == link['event_date_et']
              and ref['condition_id'] == link['condition_id'] and ref['asset_id'] == link['asset_id']
              and ref['row_ordinal'] == witness_book['row_ordinal']]
    book, = chosen
    delay = utc(link['archive_received_at_utc']) - utc(book['received_at_utc'])
    require(delay == timedelta(milliseconds=witness['archive_collector_difference_ms']) and delay > timedelta(0)
            and utc(book['received_at_utc']) == utc(witness_book['collector_received_at_utc'])
            and book['source_file'] == witness_book['archive_part'] and witness['same_retained_witness'],
            'The one quote-adjacent fee must bind to distinct exact source clocks')
    return out, {'observed_trade_transaction': link['transaction_hash'], 'condition_id': link['condition_id'],
                 'asset_id': link['asset_id'], 'earlier_book_source_record_sha256': book['source_record_sha256'],
                 'earlier_book_received_at_utc': book['received_at_utc'], 'trade_received_at_utc': link['archive_received_at_utc'],
                 'archive_clock_difference_ms': delay // timedelta(milliseconds=1), 'same_retained_witness': True,
                 'fee_verified_for_earlier_book_or_hypothetical_fill': False}


def tick_points(bindings, roster, event_index):
    report, rows = sealed(TICK, 'observed_tick_change_events.jsonl', bindings)
    _, witnesses = sealed(TICK_WITNESS, 'tick_witness_rows.json', bindings)
    linked = keyed(witnesses, book_key)
    require(report['continuous_tick_state_verified'] is False and report['active_minimum_notional_or_size_known'] is False
            and set(linked) == {book_key(row) for row in rows}, 'Incomplete or overclaimed tick evidence')
    for row in rows:
        market = roster[condition_key(row)]
        side = row['outcome_token_side']
        source = linked[book_key(row)]
        require(all(source[field] == value for field, value in row.items()) and market[f'{side}_asset_id'] == row['asset_id'],
                'Tick transition evidence does not bind exact source token')
        cutoff = utc(event_index[row['event_date_et']]['decision_time_utc'])
        require(cutoff <= utc(row['venue_at_utc']) <= utc(row['received_at_utc']) < cutoff + timedelta(hours=1)
                and native_amount(row['old_tick_size']) != native_amount(row['new_tick_size']), 'Unbound tick transition clock')
    return [{**row, 'admission': 'native_point_transition_fields_only', 'active_tick_time_interval': None,
             'active_tick_at_another_quote_established': False} for row in witnesses]


def evaluate(bindings):
    current_scope = PROJECT / 'configs/current_research_scope.json'
    scope_raw = current_scope.read_bytes()
    scope = json.loads(scope_raw)
    bindings[str(current_scope)] = sha(scope_raw)
    require(scope['polymarket_net_return_execution_audit']['post_fee_epoch_development_probe']['historical_fee_verified'] is False,
            'Current scope has changed; review the latest historical fee evidence before reusing the gate')
    static_report, static = sealed(STATIC, 'event_rosters.json', bindings)
    _, shared = sealed(SHARED, 'event_index.json', bindings)
    _, shared_roster = sealed(SHARED, 'condition_coverage.json', bindings)
    _, books = sealed(TIMELINE, 'source_key_index.jsonl', bindings)
    timeline_report, timeline_pairs = sealed(TIMELINE, 'same_archive_millisecond_pairs.jsonl', bindings)
    common, late = sealed(EXECUTION, 'observed_pair_source_keys.jsonl', bindings)
    depth_report, depth = sealed(DISPLAY, 'paired_displayed_depth_curves.jsonl', bindings)
    _, facts = sealed(DOCS, 'source_facts.json', bindings)
    for report, runner in ((timeline_report, '114_index_polymarket_combined_direct_ladder_timeline.py'),
                           (common, '94_check_polymarket_common_execution_evidence.py'),
                           (depth_report, '118_measure_polymarket_paired_displayed_depth.py')):
        checked_runner(report, runner, bindings)
    docs_epoch, = [entry for entry in facts['current_official_changelog']['sections'] if entry.get('is_explicit_effective_timestamp')]
    require(static_report['historical_taking_fee_verified'] is False
            and utc(docs_epoch['effective_time_utc']) == utc(static_report['official_fee_epoch_reference_utc'])
            and common['clocked_arrival_contexts_authenticated'] == 0 and depth_report['real_requested_trade_size_used'] is None,
            'Unexpected historical evidence or chosen execution rule')
    event_index = keyed(shared['events'], lambda row: row['event_date_et'])
    require(set(event_index) == set(DAYS) and shared['development_only'], 'Incompatible event scope')
    static = keyed([event for event in static if event['event_date_et'] in DAYS], lambda row: row['event_date_et'])
    original = keyed(shared_roster, condition_key)
    known_books = keyed(books, book_key)
    roster = {}
    for day, event in event_index.items():
        require(static[day]['diagnostic_cutoff_utc'] == event['decision_time_utc']
                and static[day]['event_slug'] == event['event_group'], 'Static cohort mismatch')
        for row in static[day]['contracts']:
            key = day, row['condition_id']
            require(all(original[key][field] == row[field] for field in ('yes_asset_id', 'no_asset_id', 'strike_usdt')),
                    'Historical conditions do not match current metadata join')
            roster[key] = row
    require(len(roster) == len(original) == 44 and len(known_books) == timeline_report['source_records_indexed'], 'Wrong condition or book count')
    actual_fees, quote_adjacent = fee_points(bindings, roster, event_index, known_books)
    actual_ticks = tick_points(bindings, roster, event_index)
    pair_clock = 'archive_received_millisecond_utc'
    timeline_index = keyed(timeline_pairs, lambda row: clock_key(row, pair_clock))
    late_index = keyed(late, lambda row: clock_key(row, 'archive_observation_time_utc'))
    group_counts, outputs = Counter(), []
    fee_times = {clock_key(row, 'archive_received_at_utc') for row in actual_fees}
    tick_times = {clock_key(row, 'received_at_utc') for row in actual_ticks}
    for row in depth:
        key = clock_key(row, pair_clock)
        day, condition, observed = key
        group = day, condition
        tariff = current_configuration(static[day], roster[group])
        point = timeline_index[key]
        require(set(row['native_display']) == set(SIDES) and row['segment'] == point['segment'], 'Pair not bound to exact timeline point')
        native = {}
        for side in SIDES:
            source = row['native_display'][side]['source']
            match, = point['source_snapshot_refs_by_side'][side]
            book = known_books[book_key(source)]
            require(book['asset_id'] == source['asset_id'] == match['asset_id'] == roster[group][f'{side}_asset_id']
                    and book['condition_id'] == condition and utc(book['received_at_utc']) == observed
                    and source['source_record_sha256'] == book['source_record_sha256'] == match['source_record_sha256'],
                    'Native displayed depth row not bound to exact 114 source')
            if row['segment'] == 'archive_15_60min':
                require(book_key(late_index[key]['source_rows'][side]) == book_key(book)
                        and not late_index[key]['order_arrival_authenticated'], 'Exact late 94 point differs')
            native[side] = {'source_record_sha256': book['source_record_sha256'], 'asset_id': source['asset_id'],
                            'archived_venue_time_utc': book['venue_at_utc'], 'archive_ordinal': book['row_ordinal']}
            for ladder_side in ('asks', 'bids'):
                curve = row['native_display'][side][ladder_side]
                grid = grid_diagnostic(curve['ordered_display_curve'], native_amount(tariff['minimum_order_size_shares_reported']))
                require(curve['levels'] == grid['displayed_levels'], 'Native displayed level count differs from 118')
                native[side][ladder_side] = grid
        group_counts[group] += 1
        outputs.append({'event_date_et': day, 'condition_id': condition, 'segment': row['segment'],
                        'archive_receive_time_utc': observed.isoformat(), 'witness_pair_status': row['witness_pair_status'],
                        'exact_clock_is_an_observed_fee_print': key in fee_times,
                        'exact_clock_is_a_retained_tick_update': key in tick_times,
                        'native_level_diagnostics': native, **admission_status(tariff, observed)})
    require(set(timeline_index) == {clock_key(row, 'archive_receive_time_utc') for row in outputs}
            and len(outputs) == depth_report['pair_coordinates'] == len(timeline_index) == 159
            and set(late_index) == {clock_key(row, 'archive_receive_time_utc') for row in outputs if row['segment'] == 'archive_15_60min'},
            'Unmatched existing displayed point or late 94 scope')
    conditions = []
    for (day, condition), market in sorted(roster.items()):
        cutoff = utc(event_index[day]['decision_time_utc'])
        conditions.append({'event_date_et': day, 'condition_id': condition, 'strike_usdt': market['strike_usdt'],
                           'yes_asset_id': market['yes_asset_id'], 'no_asset_id': market['no_asset_id'],
                           'diagnostic_cutoff_utc': cutoff.isoformat(), 'current_metadata_only': current_configuration(static[day], market),
                           'paired_displayed_depth_coordinates': group_counts[day, condition],
                           'actual_fee_sample_transactions': [row['transaction_hash'] for row in actual_fees if condition_key(row) == (day, condition)],
                           'actual_tick_transition_archive_ordinals': [row['row_ordinal'] for row in actual_ticks if condition_key(row) == (day, condition)],
                           **admission_status(current_configuration(static[day], market), cutoff)})
    doc_context = {'recorded_category_fee_epoch_utc': docs_epoch['effective_time_utc'], 'official_changelog_source': facts['current_official_changelog']['url'],
                   'published_current_other_crypto_coefficient': facts['current_fee_pages']['current_crypto_other_coefficient'],
                   'published_current_btc_5m_15m_coefficient': facts['current_fee_pages']['current_crypto_btc_5m_15m_updown_coefficient'],
                   'historical_fee_query_verified_in_preserved_source_review': facts['condition_metadata_limits']['documented_historical_asof_fee_query_found'],
                   'official_rounding_direction_specified_in_retained_archived_fee_pages': [
                       page['facts']['rounding_direction_specified'] for page in facts['archived_official_fee_documents']],
                   'cohort_condition_level_tariff_interval_authenticated': False}
    return conditions, outputs, {'observed_fee_points': actual_fees, 'observed_tick_event_rows': actual_ticks,
                                 'dated_document_context': doc_context, 'one_fee_and_prior_book_neighbor': quote_adjacent}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    bindings = {}
    conditions, quotes, points = evaluate(bindings)
    probes = [side for row in quotes for token in row['native_level_diagnostics'].values()
              for name, side in token.items() if name in ('bids', 'asks')]
    grids = {grid: sum(row['displayed_prices_off_candidate_grid'][grid] for row in probes) for grid in TICKS_TO_COMPARE}
    with TemporaryDirectory(dir=ROOT) as stage:
        directory = Path(stage) / OUTPUT.name
        directory.mkdir()
        hashes = {}
        for name, value in (('condition_parameter_status.json', conditions), ('observed_parameter_points.json', points),
                            ('paired_quote_parameter_admission.jsonl', quotes)):
            raw = (''.join(json.dumps(row, sort_keys=True) + '\n' for row in value) if name.endswith('.jsonl')
                   else json.dumps(value, indent=2, sort_keys=True) + '\n').encode()
            (directory / name).write_bytes(raw)
            hashes[name] = sha(raw)
        result = {'status': 'observed_execution_parameter_sources_reconciled_no_eligible_historical_quote',
                  'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                  'runner_sha256': sha(Path(__file__).read_bytes()), 'files_sha256': hashes, 'input_files_sha256': bindings,
                  'conditions': len(conditions), 'conditions_with_observed_snapshot_pairs': sum(row['paired_displayed_depth_coordinates'] > 0 for row in conditions),
                  'paired_archive_quote_coordinates': len(quotes), 'known_displayed_levels': sum(row['displayed_levels'] for row in probes),
                  'displayed_levels_below_current_reported_minimum': sum(row['displayed_levels_with_quantity_below_current_reported_minimum'] for row in probes),
                  'displayed_levels_off_candidate_price_grids': grids, 'observed_fee_log_points': len(points['observed_fee_points']),
                  'observed_fee_points_with_cash_transfers': sum(row['aggregate_cash_transfer_verified'] for row in points['observed_fee_points']),
                  'native_tick_transition_rows': len(points['observed_tick_event_rows']),
                  'native_tick_transition_tokens': len({row['asset_id'] for row in points['observed_tick_event_rows']}),
                  'native_tick_transition_conditions': len({row['condition_id'] for row in points['observed_tick_event_rows']}),
                  'archive_quote_coordinates_equal_to_fee_print_clock': sum(row['exact_clock_is_an_observed_fee_print'] for row in quotes),
                  'archive_quote_coordinates_equal_to_tick_update_clock': sum(row['exact_clock_is_a_retained_tick_update'] for row in quotes),
                  'quote_coordinates_with_historical_min_size': 0, 'quote_coordinates_with_authenticated_active_tick': 0,
                  'quote_coordinates_with_historical_taker_coefficient': 0, 'quote_coordinates_with_historical_rounding': 0,
                  'quote_coordinates_with_admissible_execution_parameters': 0, 'net_returns_computed': False, 'settlement_outcomes_read': False,
                  'network_requests': 0, 'model_calls': 0, 'orders_simulated': 0,
                  'limits': ['Point quote arithmetic diagnoses displayed rows only. Level quantity is not submitted order quantity, and compatibility with a candidate grid is not proof of venue admissibility.',
                             'All per-condition static venue fields were observed later. No effective historical interval is assigned from them or from the category document.',
                             'An actual fee on a specific fill and one observed tick old/new transition do not supply the fee design, active tick, or minimum size at another historical clock.',
                             'No simulation convention was chosen. Missing historical constraints stay null for all supplied development conditions and quote coordinates.']}
        (directory / 'completion.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
        directory.rename(OUTPUT)
    print(f"conditions={len(conditions)} pairs={len(quotes)} fee_points={len(points['observed_fee_points'])} "
          f"tick_rows={len(points['observed_tick_event_rows'])} executable_parameter_pairs=0", flush=True)


if __name__ == '__main__':
    main()
