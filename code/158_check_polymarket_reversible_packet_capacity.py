import argparse
from datetime import UTC, datetime
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PRIOR_SCRIPT = HERE / '156_profile_shared_development_market_and_spot.py'
PRIOR = runpy.run_path(str(PRIOR_SCRIPT))
require, compact, sha = (PRIOR[key] for key in ('require', 'compact', 'sha'))
PROJECT = PRIOR['PROJECT']
DEFAULT = PROJECT / 'evidence/restart_20261009/polymarket_reversible_market_spot_capacity_20261126'
SIGNED_RULE = 'null means +total reported notional; minus string means -total; number is unchanged'


def shrink(number, fraction_digits):
    whole, point, fraction = number.partition('.')
    require(point == '.' and whole.isdecimal() and fraction.isdecimal() and len(fraction) == fraction_digits,
            'Unexpected source decimal scale')
    fraction = fraction.rstrip('0')
    return whole + ('.' + fraction if fraction else '')


def restore(number, scale):
    whole, _, fraction = number.partition('.')
    return whole + '.' + fraction.ljust(scale, '0')


def pack_spot(spot):
    interval = spot['native_bar_interval_seconds']
    start = spot['rows'][0][0]
    values = []
    for index, (offset, *row) in enumerate(spot['rows']):
        require(offset == start + interval * index, 'Spot grid is not strictly regular')
        values.append([shrink(value, 8) for value in row])
    return {**spot, 'rows': values, 'column_order': spot['column_order'][1:], 'first_open_seconds_from_nominal_cutoff': start,
            'decimal_fraction_digits_in_source': 8}


def unpack_spot(packed):
    spot = dict(packed)
    interval = spot['native_bar_interval_seconds']
    start = spot.pop('first_open_seconds_from_nominal_cutoff')
    scale = spot.pop('decimal_fraction_digits_in_source')
    spot['column_order'] = ['open_seconds_from_nominal_cutoff', *spot['column_order']]
    spot['rows'] = [[start + interval * index, *(restore(value, scale) for value in row)]
                    for index, row in enumerate(spot['rows'])]
    return spot


def pack_aggregate(market):
    cases = []
    for case in market['cases']:
        observations = []
        for stamp, count, total, signed, mark in case['observations']:
            require(stamp == int(stamp), 'Legacy relative stamp is not a whole second')
            reduced = None if signed == total else '-' if signed == -total else signed
            observations.append([int(stamp), count, total, reduced, mark])
        cases.append({**case, 'observations': observations})
    return {**market, 'cases': cases, 'signed_reported_notional_encoding': SIGNED_RULE}


def unpack_aggregate(packed):
    market = dict(packed)
    require(market.pop('signed_reported_notional_encoding') == SIGNED_RULE, 'Unexpected polarity encoding')
    market['cases'] = [{**case, 'observations': [[float(stamp), count, total, total if signed is None else -total if signed == '-' else signed, mark]
                     for stamp, count, total, signed, mark in case['observations']]}
                     for case in market['cases']]
    return market


def pack_trades(market):
    last_offset = 0
    trades = []
    for condition, offset, lag, asset, price, amount, side in market['trade_rows']:
        require(offset >= last_offset, 'Archived receive times are out of order')
        trades.append([condition, offset - last_offset, lag, asset, shrink(price, 4), shrink(amount, 6), side])
        last_offset = offset
    columns = list(market['trade_columns'])
    columns[1] = 'received_offset_increment_ms_from_prior_row_or_window_start'
    return {**market, 'trade_rows': trades, 'trade_columns': columns, 'source_price_fraction_digits': 4, 'source_size_fraction_digits': 6}


def unpack_trades(packed):
    market = dict(packed)
    price_scale, size_scale = (market.pop(key) for key in ('source_price_fraction_digits', 'source_size_fraction_digits'))
    offset = 0
    rows = []
    for condition, increment, lag, asset, price, amount, side in market['trade_rows']:
        offset += increment
        rows.append([condition, offset, lag, asset, restore(price, price_scale), restore(amount, size_scale), side])
    market['trade_columns'] = list(market['trade_columns'])
    market['trade_columns'][1] = 'received_offset_ms'
    market['trade_rows'] = rows
    return market


def encode(packet):
    market = packet['market']
    reduce_market = pack_aggregate if market['schema'] == 'polymarket_v2_common_inputs_v1' else pack_trades
    return compact({**packet, 'encoding': 'lossless_fixed_grid_and_duplicate_field_removal_v1',
                    'btc_spot': pack_spot(packet['btc_spot']), 'market': reduce_market(market)})


def decode(raw):
    packet = json.loads(raw)
    require(packet.pop('encoding') == 'lossless_fixed_grid_and_duplicate_field_removal_v1', 'Unrecognized shared transport')
    market = packet['market']
    expand_market = unpack_aggregate if market['schema'] == 'polymarket_v2_common_inputs_v1' else unpack_trades
    return compact({**packet, 'btc_spot': unpack_spot(packet['btc_spot']), 'market': expand_market(market)})


def run(project, output):
    require(not output.exists(), 'Output already exists')
    root = project / 'evidence/restart_20261009'
    plain = root / PRIOR['DEFAULT'].name
    bindings = {str(PRIOR_SCRIPT): PRIOR['digest_file'](PRIOR_SCRIPT)}
    archive_report = json.loads(PRIOR['read_artifact'](plain, 'capacity_by_event.json', bindings))
    require(len(archive_report) == 18 and all(not row['formal_input_eligible'] for row in archive_report),
            'Expected existing development-only output')
    with TemporaryDirectory(prefix='sw-lossless-capacity-', dir=output.parent) as scratch:
        work = Path(scratch).resolve()
        staging = work / output.name
        staging.mkdir()
        tokenizer, model, _, context, reserve = PRIOR['runtime'](project, root, work, bindings)
        cap = context - reserve - 1
        results, files = [], {}
        for row in archive_report:
            raw = PRIOR['read_artifact'](plain, row['derived_packet'], bindings)
            require(sha(raw) == row['common_packet_sha256'], 'Source candidate digest differs from capacity ledger')
            encoded = encode(json.loads(raw))
            require(decode(encoded) == raw, 'Lossless transport did not reproduce original packet bytes')
            system = PRIOR['CAPACITY']['SYSTEM']
            measurement = PRIOR['native_tokens'](tokenizer, model, PRIOR['CAPACITY']['rendered'](encoded, system))
            fits = measurement['prompt_tokens'] <= cap
            filename = row['derived_packet'].replace('_shared_development_candidate', '_reversible_development_candidate')
            PRIOR['save'](staging / filename, encoded, files)
            results.append({'event_date_et': row['event_date_et'], 'event_group': row['event_group'], 'source_packet_sha256': sha(raw),
                            'restored_packet_sha256': sha(decode(encoded)), 'reversible_packet_sha256': sha(encoded),
                            'reversible_packet': filename, 'original_neutral_prompt_tokens': row['combined_neutral_prompt']['prompt_tokens'],
                            'neutral_prompt': measurement, 'tokens_remaining_after_reserve': cap - measurement['prompt_tokens'],
                            'capacity_fit': fits, 'was_originally_within_cap': row['combined_fits_historical_context_configuration']})
        PRIOR['save'](staging / 'reversible_capacity_by_event.json', compact(results), files)
        receipt = {'state': 'reversible_offline_capacity_checked', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'byte_identical_roundtrips': len(results), 'before_capacity_fit': sum(row['was_originally_within_cap'] for row in results),
                   'after_capacity_fit': sum(row['capacity_fit'] for row in results), 'maximum_neutral_prompt_tokens': max(
                       row['neutral_prompt']['prompt_tokens'] for row in results), 'strict_prompt_token_budget': cap,
                   'historical_context_tokens': context, 'output_reserve_tokens': reserve, 'tokenizer_invocations': len(results),
                   'files_sha256': files, 'source_files_sha256': bindings, 'runner_sha256': PRIOR['digest_file'](Path(__file__)),
                   'formal_input_admissions': 0, 'inference_requests': 0, 'strategy_evaluations': 0, 'network_requests': 0,
                   'limits': ['All original development packet bytes are recoverable. The proposed encoding and local decoder are diagnostics only.',
                              'Token fit uses the neutral template. Model interpretation, prompt wording, latency, input eligibility and economic assumptions are untested.']}
        (staging / 'completion.json').write_bytes(compact(receipt))
        require(not output.exists(), 'Output appeared during diagnosis')
        staging.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path, default=DEFAULT)
    args = parser.parse_args()
    result = run(args.project.resolve(), args.output)
    print(result['state'], result['byte_identical_roundtrips'], result['after_capacity_fit'], result['maximum_neutral_prompt_tokens'])


if __name__ == '__main__':
    main()
