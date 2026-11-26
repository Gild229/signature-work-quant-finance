import argparse
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
GUARD_PATH = HERE / '198_check_polymarket_priority_depth_freshness.py'
EXIT_PATH = HERE / '181_rehearse_polymarket_timed_liquidation.py'
GUARD = runpy.run_path(str(GUARD_PATH))
EXIT = runpy.run_path(str(EXIT_PATH))
ROOT, encode, digest, require = (GUARD[key] for key in ('ROOT', 'encode', 'digest', 'require'))
CASH, BOOK, FEE, UNIT = (EXIT[key] for key in ('CASH', 'BOOK', 'FEE', 'UNIT'))
OUTPUT = ROOT / 'polymarket_age_guarded_cash_20261126'
SOURCE_SEALS = {
    GUARD['OUTPUT'] / 'completion.json': '0f4ac84ea9339220254d660d77ac688de1fa44b821eb9873c91e692a77c8307b',
    EXIT['OUTPUT'] / 'completion.json': 'e9f35f93df0348c3b3e593f84c6a4f7e6d138de97d03d58c0c021dacacf90076',
}
ARMS = ('agent', 'kalman')
@dataclass(frozen=True)
class ObservedLeg:
    book: object
    observation_by_price: dict
    cutoff_ns: int
    maximum_age_ns: int


def age_proof(leg, side, wanted_atoms, limit, lot_atoms):
    displayed = getattr(leg.book, side)
    native = [(Decimal(price), Decimal(size), leg.observation_by_price.get(Decimal(price))) for price, size in displayed]
    proof = GUARD['depth_support'](native, side, leg.cutoff_ns, leg.maximum_age_ns,
                                   price_limit=limit, wanted=Decimal(wanted_atoms) / UNIT)
    ordered = sorted(displayed, key=lambda row: Decimal(row[0]), reverse=side == 'bids')
    prefix = tuple(ordered[:proof['contiguous_priority_levels']])
    available_lot_atoms = sum((Fraction(size) * UNIT // lot_atoms) * lot_atoms for _, size in prefix)
    has_blocker = proof['first_level_without_priority_evidence'] is not None
    proof |= {'native_asset_id': leg.book.asset, 'book_evidence_id': leg.book.evidence_id, 'cutoff_ns': leg.cutoff_ns,
              'max_age_ns': leg.maximum_age_ns, 'lot_rounded_contiguous_depth_atoms': available_lot_atoms,
              'unverified_required_after_lot_rounding': has_blocker and available_lot_atoms < wanted_atoms}
    return proof, replace(leg.book, **{side: prefix})


def terminal(status, cash, held, entry=None, sale=None, settled_return=None):
    return {'status': status, 'cash_atoms_at_last_modeled_step': cash, 'residual_share_atoms': held,
            'entry': entry, 'exit': sale, 'fully_liquidated_return': settled_return}


def account(opening, liquidation, requested_atoms, buy_limit, sell_limit, capital, order_cap, buy_rules, sell_rules):
    require(type(capital) is int and type(order_cap) is int and 0 < order_cap <= capital, 'Invalid common fixture capital or order cap')
    if requested_atoms is None:
        return terminal('intentional_flat', capital, 0, settled_return=FEE['fraction_record'](Fraction(0)))
    require(type(requested_atoms) is int and requested_atoms >= buy_rules.minimum_atoms and requested_atoms % buy_rules.lot_atoms == 0
            and Fraction(buy_limit) % buy_rules.tick == 0, 'Buy request violates specified minimum, lot or tick')
    if opening is None:
        return terminal('entry_display_unavailable', capital, None, entry={'age_proof': None, 'fill': None})
    entry_proof, entry_book = age_proof(opening, 'asks', requested_atoms, buy_limit, buy_rules.lot_atoms)
    if entry_proof['unverified_required_after_lot_rounding']:
        return terminal('entry_required_depth_unverified', capital, None, entry={'age_proof': entry_proof, 'fill': None})
    filled = CASH['quote_walk'](entry_book, requested_atoms, Fraction(buy_limit), min(capital, order_cap),
                                buy_rules.lot_atoms, buy_rules.allow_partial, buy_rules.fee)
    entry = {'age_proof': entry_proof, 'fill': filled}
    cash = capital - filled['pUSD_debit_atoms']
    position = filled['filled_atoms']
    if not position:
        return terminal('no_entry_fill_under_fixture_model', cash, 0, entry=entry,
                        settled_return=FEE['fraction_record'](Fraction(cash - capital, capital)))
    if liquidation is None:
        return terminal('exit_display_unavailable', cash, position, entry, sale={'age_proof': None, 'fill': None})
    require(opening.book.asset == liquidation.book.asset and opening.cutoff_ns < liquidation.cutoff_ns,
            'Liquidation must refer to the same native asset at a later cutoff')
    submitted = position - position % sell_rules.lot_atoms
    if submitted < sell_rules.minimum_atoms:
        return terminal('unsellable_size', cash, position, entry, sale={'age_proof': None, 'fill': None})
    sale_proof, sale_book = age_proof(liquidation, 'bids', submitted, sell_limit, sell_rules.lot_atoms)
    if sale_proof['unverified_required_after_lot_rounding']:
        return terminal('exit_required_depth_unverified', cash, position, entry, sale={'age_proof': sale_proof, 'fill': None})
    sold = EXIT['sell_walk'](sale_book, position, Fraction(sell_limit), sell_rules)
    require(sold['filled_atoms'] + sold['residual_atoms'] == position, 'Sale does not conserve retained share units')
    cash += sold['net_proceeds_atoms']
    outcome = FEE['fraction_record'](Fraction(cash - capital, capital)) if sold['residual_atoms'] == 0 else None
    return terminal(sold['status'], cash, sold['residual_atoms'], entry, sale={'age_proof': sale_proof, 'fill': sold},
                    settled_return=outcome)


def paired(opening, liquidation, requested, *, buy_limit, sell_limit, capital, order_cap, buy_rules, sell_rules):
    require(set(requested) == set(ARMS), 'Require both methods on common fixture inputs')
    accounts = {arm: account(opening, liquidation, requested[arm], buy_limit, sell_limit, capital,
                             order_cap, buy_rules, sell_rules) for arm in ARMS}
    difference = None
    if all(row['fully_liquidated_return'] is not None for row in accounts.values()):
        values = [accounts[arm]['cash_atoms_at_last_modeled_step'] for arm in ARMS]
        difference = FEE['fraction_record'](Fraction(values[0] - values[1], capital))
    return {'scope': 'artificial_explicit_age_rule_only', 'accounts': accounts, 'fully_liquidated_agent_minus_kalman': difference}


def fixtures():
    epoch = datetime(2000, 1, 1, tzinfo=UTC)
    fee = FEE['FeeConvention'](rate=Decimal('0.01'), exponent=1, rounding='floor', rounding_decimal_places=5,
                               aggregation='sum_exact_legs_then_round', share_decimals=6, collateral_decimals=6)
    buy = EXIT['ExitRules'](UNIT, UNIT, Fraction('0.01'), True, fee)
    sell = replace(buy, fee=replace(fee, rate=Decimal('0.02')))

    def leg(side, cutoff, rows, asset='fictional-token'):
        ordered = sorted(rows, key=lambda row: Decimal(row[0]), reverse=side == 'bids')
        ladder = tuple((Decimal(price), Decimal(size)) for price, size, _ in ordered)
        book = BOOK['PAPER']['Book'](asset, epoch, epoch, ladder if side == 'bids' else (), ladder if side == 'asks' else (),
                                     digest(encode({'asset': asset, 'side': side, 'rows': ordered})))
        return ObservedLeg(book, {Decimal(price): stamp for price, _, stamp in ordered}, cutoff, 10)

    buy_open = leg('asks', 100, [('0.4', '2', 95), ('0.5', '3', 70)])
    buy_old = leg('asks', 100, [('0.4', '2', 70), ('0.5', '3', 95)])
    fresh_sale = leg('bids', 200, [('0.55', '2', 195), ('0.5', '3', 180)])
    old_sale = leg('bids', 200, [('0.55', '2', 180), ('0.5', '3', 195)])
    shallow_sale = leg('bids', 200, [('0.55', '1', 195)])
    split_sale = leg('bids', 200, [('0.55', '1', 195), ('0.5', '3', 180)])
    fractional_buy = leg('asks', 100, [('0.40', '0.75', 95), ('0.41', '0.75', 95), ('0.50', '3', 70)])

    def check(entry=buy_open, sale=fresh_sale, *, size=2 * UNIT, ask='0.55', bid='0.48', sell_policy=sell, swap=False):
        requested = {'agent': None if swap else size, 'kalman': size if swap else None}
        return paired(entry, sale, requested, buy_limit=Decimal(ask), sell_limit=Decimal(bid), capital=2 * UNIT,
                      order_cap=2 * UNIT, buy_rules=buy, sell_rules=sell_policy)

    full = check()
    blocked_entry = check(entry=buy_old)
    needed_deep_entry = check(size=3 * UNIT)
    blocked_exit = check(sale=old_sale)
    needed_deep_exit = check(sale=split_sale)
    known_shallow = check(sale=shallow_sale)
    known_fok_short = check(sale=shallow_sale, sell_policy=replace(sell, allow_partial=False))
    no_cross = check(ask='0.39')
    mirrored = check(swap=True)
    missing_entry = check(entry=None)
    missing_exit = check(sale=None)
    lot_edge = check(entry=fractional_buy, size=UNIT)
    metric = 'fully_liquidated_agent_minus_kalman'

    def a(result):
        return result['accounts']['agent']

    difference = FEE['fraction_record'](Fraction(285_300, 2 * UNIT))
    checks = {
        'fresh_required_depth_uses_both_original_fee_legs': full[metric] == difference
            and a(full)['entry']['fill']['pUSD_debit_atoms'] == 804_800 and a(full)['exit']['fill']['fee_atoms'] == 9900,
        'same_market_inputs_are_used_when_arms_swap': mirrored[metric] == FEE['fraction_record'](Fraction(-285_300, 2 * UNIT)),
        'stale_touch_buy_withholds_fill_and_paired_return': blocked_entry[metric] is None
            and a(blocked_entry)['entry']['fill'] is None and a(blocked_entry)['cash_atoms_at_last_modeled_step'] == 2 * UNIT,
        'fresh_buy_prefix_is_not_promoted_through_stale_deeper_depth': needed_deep_entry[metric] is None
            and a(needed_deep_entry)['entry']['age_proof']['contiguous_priority_displayed_shares'] == '2',
        'stale_sell_preserves_all_held_inventory_and_entry_cash': blocked_exit[metric] is None
            and a(blocked_exit)['residual_share_atoms'] == 2 * UNIT and a(blocked_exit)['exit']['fill'] is None
            and a(blocked_exit)['cash_atoms_at_last_modeled_step'] == 1_195_200,
        'stale_deeper_sell_is_distinct_from_known_partial_depth': needed_deep_exit[metric] is None
            and a(needed_deep_exit)['exit']['age_proof']['contiguous_priority_displayed_shares'] == '1'
            and a(needed_deep_exit)['residual_share_atoms'] == 2 * UNIT,
        'known_partial_exit_reconciles_proceeds_and_residual_without_return': known_shallow[metric] is None
            and a(known_shallow)['exit']['fill']['filled_atoms'] == UNIT and a(known_shallow)['residual_share_atoms'] == UNIT,
        'known_insufficient_fok_keeps_all_shares_without_fake_proceeds': known_fok_short[metric] is None
            and a(known_fok_short)['exit']['fill']['status'] == 'unfilled_fill_or_kill'
            and a(known_fok_short)['cash_atoms_at_last_modeled_step'] == 1_195_200,
        'known_nonmarketable_limit_remains_distinct_from_missing_evidence': no_cross[metric] == FEE['fraction_record'](Fraction(0))
            and a(no_cross)['status'] == 'no_entry_fill_under_fixture_model' and no_cross['accounts']['kalman']['status'] == 'intentional_flat',
        'raw_display_does_not_override_per_level_lot_rounding': lot_edge[metric] is None
            and a(lot_edge)['entry']['age_proof']['contiguous_priority_displayed_shares'] == '1.50'
            and a(lot_edge)['entry']['age_proof']['lot_rounded_contiguous_depth_atoms'] == 0,
        'absent_book_never_became_empty_qualified_book': missing_entry[metric] is None and missing_exit[metric] is None
            and a(missing_entry)['status'] == 'entry_display_unavailable' and a(missing_exit)['status'] == 'exit_display_unavailable'
            and a(missing_exit)['residual_share_atoms'] == 2 * UNIT,
    }
    require(all(checks.values()), f'Fixture checks failed: {[key for key, value in checks.items() if not value]}')
    return checks, {'fresh_round_trip': full, 'blocked_entry': blocked_entry, 'blocked_exit': blocked_exit,
                    'known_partial_exit': known_shallow, 'known_fok_short_exit': known_fok_short, 'lot_rounding_blocks_entry': lot_edge}


def run(output, verify):
    for path, pin in SOURCE_SEALS.items():
        require(digest(path.read_bytes()) == pin, f'Underlying development record changed: {path.parent.name}')
    guard_receipt = json.loads(next(iter(SOURCE_SEALS)).read_bytes())
    exit_receipt = json.loads((EXIT['OUTPUT'] / 'completion.json').read_bytes())
    require(digest(GUARD_PATH.read_bytes()) == guard_receipt['runner_sha256']
            and digest(EXIT_PATH.read_bytes()) == exit_receipt['source_code_sha256'][str(EXIT_PATH)], 'Cash or age guard source differs')
    checks, examples = fixtures()
    leaf = 'artificial_age_guarded_accounts.json'
    contents = encode(examples)
    status = {'state': 'candidate_price_level_age_guard_preserves_cash_and_inventory_boundaries', 'checks': checks,
              'source_receipts_sha256': {str(path): pin for path, pin in SOURCE_SEALS.items()},
              'runner_sha256': digest(Path(__file__).read_bytes()), 'files_sha256': {leaf: digest(contents)},
              'formal_age_policy_adopted': False, 'market_rows_read': 0, 'model_calls': 0, 'formal_scoring_runs': 0, 'orders_sent': 0,
              'limits': ['One artificial native token and a common cash ledger using supplied age, quote and fee assumptions.',
                         'This candidate withholds the whole affected leg when its requested size reaches unverified depth. The recorded prefix remains available as evidence.',
                         'Known insufficient depth uses the explicit partial or fill-or-kill policy. A residual or unverified result is not an account return.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require((output / leaf).read_bytes() == contents and saved == status | {'recorded_at_utc': saved['recorded_at_utc']},
                'Saved guarded cash fixtures did not reproduce')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-age-gate-cash-', dir=output.parent) as folder:
        stage = Path(folder) / output.name
        stage.mkdir()
        receipt = status | {'recorded_at_utc': datetime.now(UTC).isoformat()}
        (stage / leaf).write_bytes(contents)
        (stage / 'completion.json').write_bytes(encode(receipt))
        stage.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    options = parser.parse_args()
    receipt = run(options.output, options.verify)
    print(json.dumps({'state': receipt['state'], 'checks': receipt['checks'], 'formal_scoring_runs': receipt['formal_scoring_runs']}, sort_keys=True))
