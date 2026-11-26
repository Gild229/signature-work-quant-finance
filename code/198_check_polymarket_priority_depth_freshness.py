import argparse
from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
LEVEL_SOURCE = HERE / '197_replay_polymarket_excluded_quote_level_ages.py'
LEVEL = runpy.run_path(str(LEVEL_SOURCE))
ROOT, INPUT, INPUT_PIN, AFTER, BEFORE, CHECKER, REPLAY, encode, digest, require = (LEVEL[key] for key in (
    'ROOT', 'INPUT', 'INPUT_PIN', 'AFTER', 'BEFORE', 'CHECKER', 'REPLAY', 'encode', 'digest', 'require'))
LEVEL_RECEIPT = LEVEL['OUTPUT'] / 'completion.json'
LEVEL_PIN = 'd77dbc0b46bd7fdb88f55af51e449d859209dc0cbda66cd09bf8094fb6ad4628'
OUTPUT = ROOT / 'polymarket_priority_depth_freshness_20261126'
ILLUSTRATIVE_AGES = (5, 15, 30, 60)
ZERO = Decimal(0)


def depth_support(levels, side, cutoff_ns, age_cap_ns, *, price_limit=None, wanted=None):
    require(side in ('bids', 'asks') and type(cutoff_ns) is int and type(age_cap_ns) is int and age_cap_ns >= 0,
            'Use an explicit side, monotonic cutoff and age bound')
    require(price_limit is None or isinstance(price_limit, Decimal) and price_limit.is_finite() and 0 < price_limit < 1,
            'Invalid price limit')
    require(wanted is None or isinstance(wanted, Decimal) and wanted.is_finite() and wanted > 0, 'Invalid requested share quantity')
    require(all(isinstance(price, Decimal) and price.is_finite() and 0 < price < 1
                and isinstance(size, Decimal) and size.is_finite() and size > 0 and (stamp is None or type(stamp) is int)
                for price, size, stamp in levels) and len({price for price, _, _ in levels}) == len(levels),
            'Displayed levels must use unique native decimal prices and positive sizes')
    inspected, current = [], []
    for price, size, stamp in sorted(levels, key=lambda row: row[0], reverse=side == 'bids'):
        if price_limit is not None and ((side == 'asks' and price > price_limit) or (side == 'bids' and price < price_limit)):
            break
        age = None if stamp is None else cutoff_ns - stamp
        if age is None:
            status = 'missing_level_receipt'
        elif age <= 0:
            status = 'level_not_strictly_before_cutoff'
        elif age > age_cap_ns:
            status = 'level_older_than_age_bound'
        else:
            status = 'level_within_age_bound'
            current.append(size)
        inspected.append((price, size, age, status))
    pending = next((index for index, row in enumerate(inspected) if row[-1] != 'level_within_age_bound'), len(inspected))
    prefix = inspected[:pending]
    prefix_size = sum((row[1] for row in prefix), ZERO)
    unknown = inspected[pending] if pending < len(inspected) else None
    conclusion = 'coverage_only'
    if wanted is not None:
        if wanted <= prefix_size:
            conclusion = 'requested_size_has_supported_display_prefix'
        elif unknown is not None:
            conclusion = 'requested_size_depends_on_unverified_price_priority'
        else:
            conclusion = 'retained_in_limit_depth_below_requested_size'
    blocker = None if unknown is None else {'price': str(unknown[0]), 'displayed_size': str(unknown[1]),
                                           'local_receipt_age_ns': unknown[2], 'reason': unknown[3]}
    return {'inspected_price_levels': len(inspected), 'levels_within_age_bound_at_any_price': len(current),
            'displayed_shares_within_age_bound_at_any_price': str(sum(current, ZERO)), 'contiguous_priority_levels': len(prefix),
            'contiguous_priority_displayed_shares': str(prefix_size), 'first_level_without_priority_evidence': blocker,
            'quantity_support_status': conclusion, 'fills_authenticated': False}


def fixture_checks():
    def check(levels, side='asks', **settings):
        native = [(Decimal(price), Decimal(size), stamp) for price, size, stamp in levels]
        return depth_support(native, side, 100, 10, **settings)

    buy = [('0.42', '10', 98), ('0.41', '4', 70), ('0.40', '2', 95)]
    sell = [('0.58', '10', 95), ('0.60', '4', 70), ('0.59', '2', 95)]
    exact = check(buy, wanted=Decimal('2'))
    larger = check(buy, wanted=Decimal('3'))
    strictly_limited = check(buy, price_limit=Decimal('0.40'), wanted=Decimal('3'))
    sell_block = check(sell, 'bids', wanted=Decimal('1'))
    old_touch = check([('0.40', '2', None), ('0.41', '5', 99)])
    tied = check([('0.40', '2', 100), ('0.41', '5', 99)])
    exact_cap = check([('0.40', '2', 90)], wanted=Decimal('2'))
    floor = check(sell, 'bids', price_limit=Decimal('0.61'), wanted=Decimal('1'))
    empty = check([], wanted=Decimal('1'))
    checks = {
        'fresh_better_buy_level_supports_its_own_size': exact['quantity_support_status'] == 'requested_size_has_supported_display_prefix',
        'stale_buy_level_stops_entry_before_fresher_worse_price': larger['contiguous_priority_displayed_shares'] == '2'
            and larger['displayed_shares_within_age_bound_at_any_price'] == '12'
            and larger['quantity_support_status'] == 'requested_size_depends_on_unverified_price_priority',
        'stale_level_outside_buy_limit_does_not_create_in_limit_uncertainty': strictly_limited['first_level_without_priority_evidence'] is None
            and strictly_limited['quantity_support_status'] == 'retained_in_limit_depth_below_requested_size',
        'sell_priority_starts_at_highest_bid': sell_block['first_level_without_priority_evidence']['price'] == '0.60'
            and sell_block['contiguous_priority_levels'] == 0 and sell_block['levels_within_age_bound_at_any_price'] == 2,
        'missing_clock_preserved_as_missing': old_touch['first_level_without_priority_evidence']['reason'] == 'missing_level_receipt',
        'clock_tie_cannot_be_used': tied['first_level_without_priority_evidence']['reason'] == 'level_not_strictly_before_cutoff',
        'inclusive_age_bound_is_consistent': exact_cap['quantity_support_status'] == 'requested_size_has_supported_display_prefix',
        'sell_floor_preserves_in_limit_depth_shortage': floor['first_level_without_priority_evidence'] is None
            and floor['inspected_price_levels'] == 0 and floor['quantity_support_status'] == 'retained_in_limit_depth_below_requested_size',
        'empty_display_does_not_create_a_fill': empty['quantity_support_status'] == 'retained_in_limit_depth_below_requested_size'
            and empty['fills_authenticated'] is False,
    }
    require(all(checks.values()), f'Depth fixture failed: {[key for key, passed in checks.items() if not passed]}')
    return checks


def observed_depth():
    saved = LEVEL_RECEIPT.read_bytes()
    require(digest(saved) == LEVEL_PIN, 'Prior quote provenance receipt changed')
    prior = json.loads(saved)
    require(digest(LEVEL_SOURCE.read_bytes()) == prior['source_code_sha256'][str(LEVEL_SOURCE)]
            and prior['sample_excluded_from_evaluation'], 'Quote ages are not bound to the excluded sample')
    capture = (INPUT / 'completion.json').read_bytes()
    require(digest(capture) == INPUT_PIN == prior['input_receipt_sha256'], 'Initial public sample receipt differs')
    raw = INPUT / 'frames.jsonl'
    require(digest(raw.read_bytes()) == json.loads(capture)['journal_sha256'] == prior['input_journal_sha256'], 'Original journal changed')
    frames = CHECKER['load_lines'](raw)
    roster = frames[0]['payload']['roster']
    projected = CHECKER['projection'](frames)
    results = []
    for mark in (row for row in frames if row['kind'] in ('common_marker', 'transport_checkpoint')):
        prefix, book_views, _ = LEVEL['make_view'](frames, projected, roster, mark)
        cutoff = mark['clock'][BEFORE]
        age_sources = LEVEL['level_sources'](prefix, roster)
        for seconds in ILLUSTRATIVE_AGES:
            sides = []
            for asset in sorted(book_views):
                for side in ('bids', 'asks'):
                    levels = [(price, size, source['clock'][AFTER]) for price, (size, source) in age_sources[asset][side].items()]
                    sides.append({'asset_id': asset, 'side': side, **depth_support(levels, side, cutoff, seconds * 10**9)})
            results.append({'post_readiness_seconds': mark['payload'].get('seconds_after_local_readiness', 0),
                            'hypothetical_age_cap_seconds': seconds, 'sides': sides})
    require(len(results) == len(ILLUSTRATIVE_AGES) * prior['coverage']['markers'], 'Incomplete checkpoint replay')
    last = {row['hypothetical_age_cap_seconds']: row['sides'] for row in results if row['post_readiness_seconds'] == 15}
    summary = {str(seconds): {
        'sides_with_some_levels_within_age_bound': sum(row['levels_within_age_bound_at_any_price'] > 0 for row in sides),
        'sides_with_contiguous_priority_depth': sum(row['contiguous_priority_levels'] > 0 for row in sides),
        'levels_within_age_bound_anywhere': sum(row['levels_within_age_bound_at_any_price'] for row in sides),
    } for seconds, sides in last.items()}
    return results, summary


def run(output, verify):
    checks = fixture_checks()
    age_table, summary = observed_depth()
    name = 'excluded_price_priority_depth_coverage.json'
    payload = encode(age_table)
    result = {'state': 'level_age_price_priority_checked', 'fixture_checks': checks,
              'latest_excluded_sample_checkpoint': summary, 'source_level_receipt_sha256': LEVEL_PIN,
              'source_capture_receipt_sha256': INPUT_PIN, 'runner_sha256': digest(Path(__file__).read_bytes()),
              'files_sha256': {name: digest(payload)}, 'formal_age_bound_adopted': False, 'evaluation_orders_simulated': 0,
              'market_requests': 0, 'formal_scoring_runs': 0,
              'limits': ['The guard reports the contiguous observed depth prefix in price priority for an explicit hypothetical age rule.',
                         'A missing or over-age level is not proof of zero liquidity. Deeper recently observed levels cannot resolve a higher-priority unknown.',
                         'Actual observation ages come from one excluded public session. No timing convention, executable size, price or return is adopted.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require((output / name).read_bytes() == payload and saved == result | {'recorded_at_utc': saved['recorded_at_utc']},
                'Saved price-priority age evidence did not reproduce')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-depth-priority-ages-', dir=output.parent) as folder:
        stage = Path(folder) / output.name
        stage.mkdir()
        receipt = result | {'recorded_at_utc': datetime.now(UTC).isoformat()}
        (stage / name).write_bytes(payload)
        (stage / 'completion.json').write_bytes(encode(receipt))
        stage.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    receipt = run(args.output, args.verify)
    print(json.dumps({'state': receipt['state'], 'fixture_checks': len(receipt['fixture_checks']),
                      'latest_excluded_sample_checkpoint': receipt['latest_excluded_sample_checkpoint']}, sort_keys=True, indent=2))
