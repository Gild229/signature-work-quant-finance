import argparse
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
CASH_PATH = HERE / '113_rehearse_polymarket_paired_cash_ledger.py'
CASH = runpy.run_path(str(CASH_PATH))
BOOK, REPLAY, ACTION, FEE, UNIT, require = (CASH[key] for key in ('BOOK', 'REPLAY', 'ACTION', 'FEE', 'UNIT', 'require'))
ROOT = CASH['ROOT']
OUTPUT = ROOT / 'polymarket_timed_liquidation_rehearsal_20261126'
ARMS = CASH['ARMS']
URLS = ['https://docs.polymarket.com/trading/place-orders#market-order-types',
        'https://docs.polymarket.com/trading/fees']


@dataclass(frozen=True)
class Event:
    key: str
    cutoff: datetime
    entry: datetime
    position_available: datetime
    exit: datetime
    roster: tuple
    feeds: dict


@dataclass(frozen=True)
class ExitRules:
    minimum_atoms: int
    lot_atoms: int
    tick: Fraction
    allow_partial: bool
    fee: object


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def digest(raw):
    return sha256(raw).hexdigest()


def book_at(event_key, when, expected_roster, feeds, tick, max_age):
    require(tick > 0 and isinstance(max_age, timedelta) and max_age >= timedelta(0),
            'Use explicit price tick and maximum quote age')
    books, evidence = {}, {}
    for asset, condition in expected_roster.items():
        stream, messages, coverage = feeds[asset]
        require((stream.session, stream.condition, stream.asset) == (event_key, condition, asset),
                'A book belongs to a different event, condition or native asset')
        status, state = REPLAY['replay'](stream, messages, when, coverage)
        if state is not None:
            venue = min(state.bid_clocks[0], state.ask_clocks[0])
            received = max(state.bid_clocks[1], state.ask_clocks[1])
            valid_ticks = all(Fraction(price) % tick == 0 for levels in (state.bids, state.asks) for price, _ in levels)
            if when - venue > max_age:
                status = 'stale_side_at_query'
            elif not valid_ticks:
                status = 'book_off_leg_tick'
            else:
                books[asset] = BOOK['PAPER']['Book'](asset, venue, received, state.bids, state.asks, state.evidence_id)
        evidence[asset] = {'status': status, 'book_evidence_id': None if state is None else state.evidence_id}
    return books, evidence


def sell_walk(book, requested, limit, rules):
    require(type(requested) is int and requested > 0 and 0 < limit < 1 and limit % rules.tick == 0,
            'Supply a positive held share quantity and an on-tick sell limit')
    ordered = book.bids
    require(ordered and ordered == tuple(sorted(ordered, reverse=True))
            and len({price for price, _ in ordered}) == len(ordered)
            and all(0 < Fraction(price) < 1 and Fraction(price) % rules.tick == 0
                    and Fraction(size) > 0 for price, size in ordered), 'Expected a valid native bid ladder')
    submitted = requested - requested % rules.lot_atoms
    if submitted < rules.minimum_atoms:
        return {'status': 'unsellable_size', 'requested_atoms': requested, 'filled_atoms': 0,
                'residual_atoms': requested, 'gross_atoms': 0, 'fee_atoms': 0, 'net_proceeds_atoms': 0, 'fills': []}
    left = submitted
    fills = []
    for price, size in ordered:
        price = Fraction(price)
        if left == 0 or price < limit:
            break
        depth = (Fraction(size) * UNIT // rules.lot_atoms) * rules.lot_atoms
        sold = min(left, depth)
        if sold:
            gross = price * sold
            require(gross.denominator == 1, 'Sell proceeds are not representable in collateral atoms')
            fills.append(FEE['FillAtoms'](sold, gross.numerator))
            left -= sold
    rejected = bool(left and not rules.allow_partial)
    if rejected:
        fills = []
    filled = sum(fill.shares_atoms for fill in fills)
    gross = sum(fill.collateral_atoms for fill in fills)
    fee = CASH['order_fee'](fills, rules.fee)
    require(fee <= gross, 'Exit fees exceed the modeled sale proceeds')
    remaining = requested - filled
    status = 'fully_liquidated' if not remaining else 'partially_liquidated' if filled else 'unfilled'
    if rejected:
        status = 'unfilled_fill_or_kill'
    return {'status': status, 'requested_atoms': requested, 'filled_atoms': filled, 'residual_atoms': remaining,
            'gross_atoms': gross, 'fee_atoms': fee, 'net_proceeds_atoms': gross - fee,
            'fills': [{'share_atoms': fill.shares_atoms, 'gross_atoms': fill.collateral_atoms} for fill in fills]}


def exit_account(entry, exit_books, qualified_pair, limits, rules, capital):
    cash = entry.get('pUSD_after_entries_atoms')
    if cash is None:
        return {'status': entry['status'], 'entry': entry, 'exits': {}, 'pUSD_cash_after_modeled_exits_atoms': None,
                'residual_share_atoms': None, 'fully_liquidated_net_return': None}
    positions = entry['position_atoms_by_condition']
    exits, residual = {}, {}
    for condition, holdings in positions.items():
        asset, = holdings
        held = holdings[asset]
        if asset not in exit_books:
            exits[asset] = {'status': 'exit_book_unavailable', 'requested_atoms': held, 'filled_atoms': None,
                            'net_proceeds_atoms': None, 'book_evidence_id': None}
            residual[asset] = held
            continue
        book = exit_books[asset]
        report = sell_walk(book, held, limits[asset], rules)
        require(report['filled_atoms'] + report['residual_atoms'] == held, 'Sale ledger changed the share balance')
        exits[asset] = {**report, 'book_evidence_id': book.evidence_id, 'condition_id': condition}
        if report['residual_atoms']:
            residual[asset] = report['residual_atoms']
    proceeds = sum(row['net_proceeds_atoms'] for row in exits.values() if row['net_proceeds_atoms'] is not None)
    ending = cash + proceeds
    status = 'unavailable_common_exit_book' if not qualified_pair else 'residual_inventory' if residual else 'fully_liquidated'
    result = None if status != 'fully_liquidated' else FEE['fraction_record'](Fraction(ending - capital, capital))
    return {'status': status, 'entry': entry, 'exits': exits, 'pUSD_cash_after_modeled_exits_atoms': ending,
            'residual_share_atoms': residual, 'fully_liquidated_net_return': result}


def paired(event, actions, entry_terms, exit_rules, exit_limits, *, entry_max_age, exit_max_age):
    require(all(REPLAY['is_utc'](clock) for clock in (event.cutoff, event.entry, event.position_available, event.exit))
            and event.cutoff < event.entry <= event.position_available < event.exit,
            'Exit must follow explicit modeled position availability')
    conditions = dict(event.roster)
    assets = {asset: condition for condition, tokens in event.roster for asset in tokens}
    require(len(conditions) == len(event.roster) > 0 and len(assets) == 2 * len(conditions)
            and all(len(tokens) == 2 for tokens in conditions.values())
            and set(event.feeds) == set(exit_limits) == assets.keys() and set(actions) == set(ARMS),
            'Require an exact common event, both native assets, and both method rosters')
    require(all(type(entry_terms[name]) is int and entry_terms[name] > 0 for name in ('capital', 'cap', 'lot', 'min_shares'))
            and type(entry_terms['allow_partial']) is bool and type(exit_rules.allow_partial) is bool
            and type(exit_rules.lot_atoms) is int and type(exit_rules.minimum_atoms) is int
            and exit_rules.lot_atoms > 0 and exit_rules.minimum_atoms > 0
            and all(isinstance(tick, Fraction) and 0 < tick < 1 for tick in (entry_terms['tick'], exit_rules.tick))
            and all(isinstance(limit, Fraction) and 0 < limit < 1 and limit % exit_rules.tick == 0 for limit in exit_limits.values()),
            'Require explicit arithmetic rules and well-formed entry and exit parameters')
    for convention in (entry_terms['fee'], exit_rules.fee):
        require(convention.share_decimals == convention.collateral_decimals == 6, 'Need exact six-decimal base units')
        FEE['estimate_fee']((FEE['FillAtoms'](2 * UNIT, UNIT),), convention)
    entry_books, entry_proof = book_at(event.key, event.entry, assets, event.feeds, entry_terms['tick'], entry_max_age)
    exit_books, exit_proof = book_at(event.key, event.exit, assets, event.feeds, exit_rules.tick, exit_max_age)
    entry_clock = BOOK['Clock'](event.cutoff, event.entry, event.entry, event.exit, event.exit)
    entry_event = BOOK['Event'](event.key, entry_clock, event.roster, event.feeds, {})
    capital = entry_terms['capital']
    accounts = {}
    for arm in ARMS:
        entry = CASH['account'](entry_event, arm, actions[arm], entry_books, entry_terms, {}, {})
        neutral_entry = {key: entry[key] for key in ('status', 'pUSD_starting_atoms', 'actions')}
        if 'pUSD_after_entries_atoms' in entry:
            neutral_entry.update({key: entry[key] for key in ('pUSD_after_entries_atoms', 'executions', 'position_atoms_by_condition')})
            neutral_entry['status'] = 'entry_positions_open' if entry['position_atoms_by_condition'] else 'entry_no_positions'
        accounts[arm] = exit_account(neutral_entry, exit_books, set(exit_books) == assets.keys(), exit_limits, exit_rules, capital)
    comparison = None
    if all(account['fully_liquidated_net_return'] is not None for account in accounts.values()):
        left, right = (accounts[arm]['pUSD_cash_after_modeled_exits_atoms'] for arm in ARMS)
        comparison = FEE['fraction_record'](Fraction(left - right, capital))
    return {'event_group': event.key, 'entry_at_utc': event.entry.isoformat(),
            'position_available_at_modeled_utc': event.position_available.isoformat(), 'exit_at_utc': event.exit.isoformat(),
            'entry_books': entry_proof, 'exit_books': exit_proof, 'accounts': accounts,
            'agent_minus_kalman_fully_liquidated_return': comparison}


def fixtures():
    start = datetime(2000, 1, 1, tzinfo=UTC)
    seed, entry, bid_replace, exit_at = [start + timedelta(seconds=seconds) for seconds in (1, 2, 4, 5)]
    condition, yes, no = 'fictional_condition', 'fixture_yes', 'fixture_no'
    key = 'fictional_same_event_round_trip'
    roster = ((condition, (yes, no)),)
    part = ('bids', '0.55', '1'), ('asks', '0.75', '2')
    full = (*part, ('bids', '0.50', '1'))

    def feed(asset, levels, when=bid_replace, unknown=False):
        stream = REPLAY['Stream']('artificial', key, condition, asset)
        messages = (
            REPLAY['Message'](stream, 1, seed, seed, 'snapshot',
                              REPLAY['fixture_levels'](('bids', '0.30', '4'), ('asks', '0.40', '2')), digest((asset + 'seed').encode())),
            REPLAY['Message'](stream, 2, when, when, 'snapshot', REPLAY['fixture_levels'](*levels), digest((asset + 'update').encode())),
        )
        coverage = None if unknown else REPLAY['Coverage'](stream, start, exit_at, 1, 2, 'b' * 64,
                                                           REPLAY['payload_digest'](messages))
        return stream, messages, coverage

    def event(levels=full, when=bid_replace, unknown=False):
        feeds = {yes: feed(yes, levels, when), no: feed(no, full, unknown=unknown)}
        return Event(key, start, entry, entry + timedelta(seconds=1), exit_at, roster, feeds)

    fee = FEE['FeeConvention'](rate=Decimal('0.01'), exponent=1, rounding='floor', rounding_decimal_places=5,
                               aggregation='sum_exact_legs_then_round', share_decimals=6, collateral_decimals=6)
    terms = {'capital': 2 * UNIT, 'cap': UNIT, 'lot': UNIT, 'min_shares': UNIT, 'tick': Fraction('0.01'),
             'allow_partial': True, 'fee': fee}
    exit_rules = ExitRules(UNIT, UNIT, Fraction('0.01'), True, replace(fee, rate=Decimal('0.02')))
    action = {'condition_id': condition, 'status': 'buy_intent', 'asset_id': yes, 'requested_shares': '2',
              'limit_price': '0.45', 'reason_code': None}
    flat = {'condition_id': condition, 'status': 'intentional_flat', 'asset_id': None, 'requested_shares': None,
            'limit_price': None, 'reason_code': None}
    action_pair = {'agent': [action], 'kalman': [flat]}
    limits = {yes: Fraction('0.48'), no: Fraction('0.48')}

    def run(setup, rules=exit_rules, actions=action_pair, exit_age=timedelta(seconds=1), price_limits=limits):
        return paired(setup, actions, terms, rules, price_limits,
                      entry_max_age=timedelta(seconds=1), exit_max_age=exit_age)

    exact = run(event())
    partial = run(event(part))
    all_or_none = run(event(part), replace(exit_rules, allow_partial=False))
    wrong_limit = run(event(), price_limits={yes: Fraction('0.56'), no: limits[no]})
    stale = run(event(), exit_age=timedelta(milliseconds=900))
    tied = run(event(when=exit_at))
    missing = run(event(unknown=True))
    cutoff_gap = event()
    stream, messages, coverage = cutoff_gap.feeds[yes]
    entry_prefix = replace(coverage, through_capture_utc=entry, last_sequence=1,
                           normalized_segment_sha256=REPLAY['payload_digest'](messages[:1]))
    gap = run(replace(cutoff_gap, feeds=cutoff_gap.feeds | {yes: (stream, messages[:1], entry_prefix)}))
    touch = run(event(), price_limits={yes: Fraction('0.50'), no: limits[no]})
    dusty = run(event(), replace(exit_rules, lot_atoms=750_000))
    switched = run(event(), actions={'agent': [flat], 'kalman': [action]})
    equal = run(event(), actions={'agent': [action], 'kalman': [action]})
    failed = run(event(), actions={'agent': [flat | {'status': 'not_run', 'reason_code': 'fixture'}], 'kalman': [flat]})

    def agent(report):
        return report['accounts']['agent']

    a = agent(exact)
    key_difference = 'agent_minus_kalman_fully_liquidated_return'
    require(a['entry']['executions'][condition]['pUSD_debit_atoms'] == 804_800
            and a['exits'][yes]['fills'] == [{'share_atoms': UNIT, 'gross_atoms': 550_000},
                                           {'share_atoms': UNIT, 'gross_atoms': 500_000}]
            and a['exits'][yes]['fee_atoms'] == 9_950 and a['pUSD_cash_after_modeled_exits_atoms'] == 2_235_250
            and exact[key_difference] == FEE['fraction_record'](Fraction(235_250, 2 * UNIT)),
            'Known two-sided cash, fees, price priority or return fails exact arithmetic')
    checks = {
        'independent_entry_and_exit_fees': a['exits'][yes]['fee_atoms'] != a['entry']['executions'][condition]['pUSD_fee_atoms'],
        'incomplete_fak_keeps_unsold_inventory': agent(partial)['residual_share_atoms'] == {yes: UNIT} and partial[key_difference] is None,
        'incomplete_fok_does_not_sell': agent(all_or_none)['exits'][yes]['status'] == 'unfilled_fill_or_kill'
            and agent(all_or_none)['residual_share_atoms'] == {yes: 2 * UNIT}
            and agent(all_or_none)['exits'][yes]['fee_atoms'] == 0,
        'sell_price_floor_excludes_lower_bids': agent(wrong_limit)['exits'][yes]['filled_atoms'] == 0 and wrong_limit[key_difference] is None,
        'bid_equal_to_sell_limit_can_fill': touch[key_difference] == exact[key_difference],
        'uncovered_common_input_not_zero': agent(missing)['status'] == 'unavailable_common_book' and missing[key_difference] is None,
        'entry_evidence_does_not_certify_exit': gap['exit_books'][yes]['status'] == 'query_outside_evidenced_capture_coverage'
            and agent(gap)['entry']['executions'][condition]['filled_atoms'] == 2 * UNIT
            and agent(gap)['exits'][yes]['filled_atoms'] is None and gap[key_difference] is None,
        'stale_exit_does_not_assert_zero_fill': agent(stale)['exits'][yes]['filled_atoms'] is None and stale[key_difference] is None,
        'exit_timestamp_tie_excluded': tied['exit_books'][yes]['status'] == 'capture_time_tie' and tied[key_difference] is None,
        'exit_lot_dust_is_not_cash': agent(dusty)['residual_share_atoms'] == {yes: 500_000} and dusty[key_difference] is None,
        'swap_arms_reverses_sign': switched[key_difference] == FEE['fraction_record'](Fraction(-235_250, 2 * UNIT)),
        'independent_counterfactual_depth_for_each_arm': equal[key_difference] == FEE['fraction_record'](Fraction(0))
            and equal['accounts']['agent']['exits'] == equal['accounts']['kalman']['exits'],
        'method_unrun_is_not_a_flat_account': agent(failed)['status'] == 'incomplete_action' and failed[key_difference] is None,
    }
    try:
        run(replace(event(), position_available=exit_at))
    except ValueError:
        checks['position_must_be_available_before_exit'] = True
    require(len(checks) == 14 and all(checks.values()), 'Artificial fixed-horizon liquidation checks failed')
    return {'checks': checks, 'fully_liquidated': exact, 'partial_exit': partial, 'unavailable_exit_book': stale,
            'unavailable_entry_book': missing, 'entry_only_coverage': gap, 'fee_and_price_figures_are_artificial': True}


def run(output, verify):
    name = 'artificial_liquidation_examples.json'
    examples = fixtures()
    body = encode(examples)
    sources = [Path(__file__), CASH_PATH, *CASH['SOURCES'].values(), *BOOK['LIBRARIES'].values()]
    source_digests = {str(path): digest(path.read_bytes()) for path in sources}
    if verify:
        receipt = json.loads((output / 'completion.json').read_bytes())
        require((output / name).read_bytes() == body and receipt['files_sha256'][name] == digest(body)
                and receipt['source_code_sha256'] == source_digests, 'Artificial examples or source code differ')
        return receipt
    require(not output.exists(), 'Output already exists')
    receipt = {'state': 'timed_sale_accounting_validated_on_artificial_inputs', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'artificial_checks': len(examples['checks']), 'book_data_read': 0, 'network_requests': 0, 'model_calls': 0,
               'formal_scoring_runs': 0, 'market_strategy_results': 0, 'brokerage_orders': 0,
               'formal_exit_policy_selected': False, 'official_documentation': URLS,
               'source_code_sha256': source_digests, 'files_sha256': {name: digest(body)},
               'limits': ['Both executions and balance availability are hypothetical, on scripted token books and clocks.',
                          'Partial liquidation leaves unknown terminal net return, with residual units separately reported.',
                          'Actual historical fee, lot, fill, inventory availability and executable quotes are not inferred.']}
    with TemporaryDirectory(prefix='sw-exit-fixtures-', dir=output.parent) as temp:
        stage = Path(temp) / output.name
        stage.mkdir()
        (stage / name).write_bytes(body)
        (stage / 'completion.json').write_bytes(encode(receipt))
        require(not output.exists(), 'Output appeared during fixture generation')
        stage.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    receipt = run(args.output, args.verify)
    print(receipt['state'], receipt['artificial_checks'], receipt['formal_scoring_runs'])


if __name__ == '__main__':
    main()
