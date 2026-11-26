from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUTPUT = ROOT / 'polymarket_nov24_quote_fee_nonidentification_20261126'
WITNESS = 'polymarket_nov24_fee_book_witness_20261126'
QUOTE = 'polymarket_nov24_prior_quote_fill_check_20261126'
POST = 'polymarket_post_fee_taker_sample_20261126'
EARLY = 'polymarket_nov21_23_precutoff_taker_fees_20261126'
SIDE = 'polymarket_nov24_trade_side_calibration_20261126'
INTERVAL = 'polymarket_nov24_book_trade_interval_20261126'
ARITHMETIC = 'polymarket_nov21_24_fee_arithmetic_20261126'
NATIVE = 'polymarket_nov21_24_native_fee_field_20261126'
ATOM = Decimal('0.000001')


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(body):
    return sha256(body).hexdigest()


def read_json(path, bindings):
    body = path.read_bytes()
    bindings[str(path)] = digest(body)
    return json.loads(body)


def bound(folder, name, bindings):
    base = ROOT / folder
    manifest = read_json(base / 'completion.json', bindings)
    data = read_json(base / name, bindings)
    require(manifest['files_sha256'][name] == bindings[str(base / name)], f'Unbound source file {folder}/{name}')
    return data


def by_transaction(rows, transaction):
    row, = (item for item in rows if item['transaction_hash'] == transaction)
    return row


def onchain_group(row, proof, bindings):
    dependencies = {number: next(HERE.glob(f'{number}_*.py')) for number in (48, 51, 104)}
    bindings.update({str(path): digest(path.read_bytes()) for path in dependencies.values()})
    decoder, flow, arithmetic = (runpy.run_path(str(path)) for path in dependencies.values())
    receipt = proof['receipt_exchange_and_collateral_logs'][row['transaction_hash']]
    header = proof['headers'][str(row['block_number'])]
    require(header['hash'].lower() == row['block_hash'] == receipt['blockHash'].lower() and
            int(proof['collateral_decimals_raw'][str(row['block_number'])], 16) == row['collateral_decimals'] == 6,
            'Collateral denomination or block identity differs')
    taker, (maker,) = arithmetic['receipt_fills'](row, receipt)
    require(decoder['classify'](taker, [maker]) == 'single_same_token_opposite_side_exact_amounts',
            'The retained transactions did not yield one matched maker leg')
    charges = [line for line in receipt['logs'] if line['topics'][0].lower() == flow['FEE_CHARGED']]
    charge, = charges
    fee = flow['event_amount'](charge, flow['EXCHANGE'], flow['FEE_CHARGED'], 2)
    receiver = flow['address_topic'](charge['topics'][1])
    transfers = [{'from': flow['address_topic'](line['topics'][1]), 'to': flow['address_topic'](line['topics'][2]),
                  'amount_units': flow['event_amount'](line, flow['COLLATERAL'], flow['TRANSFER'], 3)}
                 for line in receipt['logs'] if line['topics'][0].lower() == flow['TRANSFER']]
    transfers_net = flow['reconcile']('BUY', {'taker_owner': taker['maker'], 'maker_owner': maker['maker'],
                                            'exchange': flow['EXCHANGE'], 'fee_receiver': receiver},
                                      taker['maker_amount'], fee, transfers)
    require(taker['fee'] == fee and transfers_net == row['net_collateral_changes_units'], 'Fee flow differs')
    matched, = (line for line in receipt['logs'] if line['topics'][0].lower() == decoder['MATCHED'])
    block_time = datetime.fromtimestamp(int(header['timestamp'], 16), UTC)
    require(block_time == datetime.fromisoformat(row['block_time_utc']), 'Changed recorded block timestamp')
    return {'normalized_repeated_amount_event_views': {'maker_order_filled_index': maker['log_index'],
                                                        'taker_order_filled_index': taker['log_index'],
                                                        'orders_matched_index': int(matched['logIndex'], 16)},
            'fee_charged_index': int(charge['logIndex'], 16), 'distinct_economic_match_groups': 1,
            'shares_atoms': taker['taker_amount'], 'gross_atoms': taker['maker_amount'], 'fee_atoms': fee,
            'net_taker_debit_atoms': -int(transfers_net['taker_owner']), 'block_inclusion_utc': block_time.isoformat(),
            'signed_order_calldata_retained': 'input' in receipt or 'transactions' in header}


def cutoff_projection(book, trade, inclusion):
    cutoffs = (('benchmark_observation_cutoff', book.replace(minute=0, second=0, microsecond=0)),
               ('earlier_book_receipt_exact_clock', book), ('archive_trade_receipt_exact_clock', trade),
               ('chain_inclusion_exact_clock', inclusion))
    return [{'boundary': name, 'cutoff_utc_exclusive': cutoff.isoformat(),
             'archived_book_strictly_before': book < cutoff,
             'archived_trade_strictly_before': trade < cutoff,
             'named_block_inclusion_strictly_before': inclusion < cutoff,
             'actual_chain_receipt_before_cutoff_verified': False,
             'ex_ante_executable_fee_quote_observed': False} for name, cutoff in cutoffs]


def same_quantity_arithmetic(shares, price, gross, fee):
    candidate_coefficient = Decimal('0.01')
    rounded = Decimal('0.00001')
    artificial = (Decimal('24.30'), Decimal('24.31'))
    terms = [part * candidate_coefficient * price * (1 - price) for part in artificial]
    total_unrounded = shares * candidate_coefficient * price * (1 - price)
    require(sum(artificial) == shares and sum(part * price for part in artificial) == gross == shares * price
            and sum(terms) == total_unrounded == Decimal('0.00481239'), 'Amounts differ from the exact witness anchor')
    aggregate_floor = total_unrounded.quantize(rounded, rounding=ROUND_DOWN)
    aggregate_half = total_unrounded.quantize(rounded, rounding=ROUND_HALF_UP)
    split_floor = sum(amount.quantize(rounded, rounding=ROUND_DOWN) for amount in terms)
    split_half = sum(amount.quantize(rounded, rounding=ROUND_HALF_UP) for amount in terms)
    require(aggregate_floor == aggregate_half == fee and split_floor == Decimal('0.00480') and
            split_half == Decimal('0.00482'), 'Unidentified rounding hypotheses did not separate')
    return {'candidate_coefficient_only': str(candidate_coefficient), 'per_share_price': str(price),
            'same_shares': str(shares), 'same_gross': str(gross), 'same_unrounded_fee': str(total_unrounded),
            'artificial_subdivision_share_sizes': list(map(str, artificial)),
            'artificial_subdivision_unrounded_fees': list(map(str, terms)),
            'aggregate_round_down_5dp': str(aggregate_floor), 'aggregate_round_half_up_5dp': str(aggregate_half),
            'artificial_sum_of_per_leg_round_down_5dp': str(split_floor),
            'artificial_sum_of_per_leg_round_half_up_5dp': str(split_half),
            'subdivision_is_not_an_order_or_observed_trade': True}


def main():
    bindings = {}
    witness = bound(WITNESS, 'fee_book_witness_pair.json', bindings)
    quote = bound(QUOTE, 'prior_quote_and_observed_fill.json', bindings)
    tx = quote['transaction_hash']
    observed = bound(POST, 'observed_taker_fees.json', bindings)
    earlier = bound(EARLY, 'observed_taker_fees.json', bindings)
    row = by_transaction(observed, tx)
    side = by_transaction(bound(SIDE, 'observed_trade_side_comparison.json', bindings), tx)
    native = by_transaction(bound(NATIVE, 'observed_native_fee_metadata.json', bindings), tx)
    prior = by_transaction(bound(ARITHMETIC, 'observed_candidate_fee_arithmetic.json', bindings), tx)
    interval = read_json(ROOT / INTERVAL / 'completion.json', bindings)
    proof = bound(POST, 'polygon_fee_proof.json', bindings)
    group = onchain_group(row, proof, bindings)
    book_time = datetime.fromisoformat(witness['records']['book']['collector_received_at_utc'])
    trade_time = datetime.fromisoformat(side['collector_received_at_utc'])
    inclusion = datetime.fromisoformat(group['block_inclusion_utc'])
    require(witness['point']['transaction_hash'] == tx and witness['same_retained_witness'] and
            witness['shared_primary_sequence_order'] and side['status'] == 'side_agrees' and
            side['row_ordinal'] == native['archive_row_ordinal'] == interval['anchors']['end_trade_ordinal'] and
            interval['counts']['retained_p_strict_interior'] == 0 and not interval['capture_continuity_verified'] and
            book_time < trade_time < inclusion and (trade_time - book_time).total_seconds() == 0.023 and
            trade_time == datetime.fromisoformat(native['archive_received_at_utc']) and
            inclusion == datetime.fromisoformat(native['chain_inclusion_time_utc']) and
            prior['observed_fee_collateral_atoms'] == native['fee_collateral_atoms_observed'] == group['fee_atoms'] and
            native['native_fee_rate_bps'] == 0 and not group['signed_order_calldata_retained'],
            'Archive witness, timing, fee, or missing-calldata boundary differs')
    amounts = Counter((int(item['shares_units']), int(item['gross_collateral_units'])) for item in [*earlier, *observed])
    require(len(amounts) == len(earlier) + len(observed) == 6, 'The six retained aggregate coordinates changed')
    shares, gross, fee, debit = (Decimal(group[key]) * ATOM
                                for key in ('shares_atoms', 'gross_atoms', 'fee_atoms', 'net_taker_debit_atoms'))
    ask = Decimal(quote['prior_best_ask_price_pusd'])
    require(ask * shares == gross and gross + fee == debit and Decimal(quote['prior_best_ask_shares']) >= shares,
            'Earlier ask arithmetic differs from the actual BUY transfers')
    data = {'transaction_hash': tx, 'observation': group,
            'observed_fill_minus_prior_ask_pusd': str(gross / shares - ask),
            'cutoff_projection': cutoff_projection(book_time, trade_time, inclusion),
            'distinct_retained_taker_share_gross_pairs': len(amounts), 'retained_taker_rows_compared': sum(amounts.values()),
            'equal_aggregate_artificial_split': same_quantity_arithmetic(shares, ask, gross, fee),
            'submitted_taker_limit_or_arrival_evidenced': False, 'price_improvement_relative_to_submitted_limit_evidenced': False,
            'published_per_maker_fee_algorithm_identified': False, 'archive_feed_continuity_evidenced': False}
    OUTPUT.mkdir(exist_ok=False)
    report = OUTPUT / 'quote_fee_nonidentification.json'
    report.write_text(json.dumps(data, indent=2) + '\n')
    receipt = {'state': 'one_retained_post_cutoff_reconciliation_and_exact_amount_arithmetic_counterexample_verified',
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
               'runner_sha256': digest(Path(__file__).read_bytes()), 'input_sha256': bindings,
               'files_sha256': {report.name: digest(report.read_bytes())}, 'network_calls': 0, 'outcomes_read': False,
               'strategies_run': 0, 'orders_simulated': 0, 'observed_active_fee_rule_validated': False,
               'limits': ['Matching the retained ask is a retrospective quote-distance check, not a submitted-limit or fee quote observation.',
                          'The equal-aggregate arithmetic example changes only decomposition. It does not assert admissibility or identify an exchange convention.',
                          'Three report-level representations of equal amounts in this receipt describe one match. The six distinct transaction groups have no repeated share and gross pair.']}
    (OUTPUT / 'completion.json').write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps({'result': str(report), 'strict_chain_fee_atoms': group['fee_atoms'],
                      'observed_match_groups_in_witness': group['distinct_economic_match_groups'],
                      'synthetic_floor_atoms': 4800, 'synthetic_half_up_atoms': 4820}, indent=2))


if __name__ == '__main__':
    main()
