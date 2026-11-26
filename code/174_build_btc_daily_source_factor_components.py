import argparse
import ast
import csv
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import io
import json
from pathlib import Path
from statistics import mean, stdev
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
ROOT = PROJECT / 'evidence/restart_20261009'
DAILY = ROOT / 'btc_history_20261108'
SPOT = ROOT / 'polymarket_btc_spot_quote_turnover_20261126'
PINS = ROOT / 'polymarket_nov21_24_matched_kalman_input_preflight_20261126'
ORIGINAL = PROJECT / 'evidence/local_snapshot/kalman_price_volume_model.py'
RELATIVE = PROJECT / 'evidence/local_snapshot/read_parquet_data.py'
RELATIVE_SHA = 'a921c07bfb6ba527240bf2f8245df6c0b80a3f0a443324bd206b2484ec1ea10b'
OUTPUT = ROOT / 'btc_daily_source_factor_components_20261126'
CLEAN = HERE / 'data/clean/BTCUSDT-1d-2018-01_2026-10.csv'
INPUT = ['symbol', 'date', 'open', 'high', 'low', 'close', 'volume', 'amount']
STOCK_ONLY = ['C_limit', 'K_limit', 'sp_limit']


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(body):
    return sha256(body).hexdigest()


def read(path, bindings, expected=None):
    body = path.read_bytes()
    observed = digest(body)
    require(expected is None or expected == observed, f'Source hash mismatch for {path.name}')
    bindings[str(path)] = observed
    return body


def bound(directory, name, bindings):
    receipt = json.loads(read(directory / 'completion.json', bindings))
    return receipt, json.loads(read(directory / name, bindings, receipt['files_sha256'][name]))


def named_body(tree, name):
    node, = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == name]
    return node


def assigned(node, text):
    return isinstance(node, ast.Assign) and len(node.targets) == 1 and ast.unparse(node.targets[0]) == text


def compile_source_projection(bindings):
    _, pins = bound(PINS, 'kernel_and_feature_order_pins.json', bindings)
    source = ast.parse(read(ORIGINAL, bindings, pins['original_snapshot_sha256']))
    relative = named_body(ast.parse(read(RELATIVE, bindings, RELATIVE_SHA)), 'add_relative_kline_features')
    baseline_node, = [node for node in source.body if assigned(node, 'BASELINE_FEATURE_COLUMNS')]
    original_order = ast.literal_eval(baseline_node.value)
    feature_order = original_order[:-len(STOCK_ONLY)]
    require(original_order[-len(STOCK_ONLY):] == STOCK_ONLY and len(feature_order) == 14,
            'Expected the pinned baseline order and stock-limit tail')
    cutoff_at, = [i for i, node in enumerate(relative.body) if assigned(node, "df['fwd_ret_cc_1d']")]
    volume_block, = [node for node in relative.body if isinstance(node, ast.If) and ast.unparse(node.test) == "'volume' in df.columns"]
    relative.body = relative.body[1:cutoff_at] + [volume_block, relative.body[-1]]
    panel = named_body(source, 'add_panel_features')
    before_volume, = [i for i, node in enumerate(panel.body) if assigned(node, 'volume_ma5')]
    windows, = [node for node in panel.body if assigned(node, 'momentum_windows')]
    momentum, = [node for node in panel.body if isinstance(node, ast.For) and ast.unparse(node.iter) == 'momentum_windows']
    vol_loop, = [node for node in panel.body if isinstance(node, ast.For) and any(
        assigned(child, "df[f'volatility_{window}']") for child in node.body)]
    volatility, = [child for child in vol_loop.body if assigned(child, "df[f'volatility_{window}']")]
    declared_windows = ast.literal_eval(windows.value)
    declared_vol_windows = ast.literal_eval(vol_loop.iter)
    require(all(value > 0 for value in declared_windows) and (20, 10) in declared_vol_windows,
            'Original backward feature windows changed')
    windows.value = ast.parse('[1, 5, 20]', mode='eval').body
    vol_loop.iter = ast.parse('[(20, 10)]', mode='eval').body
    vol_loop.body = [volatility]
    panel.body = panel.body[:before_volume] + [windows, momentum, vol_loop, ast.parse('return df').body[0]]
    for function in (relative, panel):
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'shift':
                require(len(node.args) == 1 and (ast.unparse(node.args[0]) == '1' or ast.unparse(node.args[0]) == 'window'),
                        'Source projection includes a shift other than an allowed backward lag')
    module = ast.fix_missing_locations(ast.Module(body=[relative, panel], type_ignores=[]))
    namespace = {'pd': pd, 'np': np}
    exec(compile(module, str(ORIGINAL), 'exec'), namespace)
    return namespace['add_panel_features'], feature_order, digest(ast.dump(module).encode())


def clean_frame(bindings):
    receipt = json.loads(read(DAILY / 'completion.json', bindings))
    clean_raw = read(CLEAN, bindings, receipt['file_sha256'][str(CLEAN)])
    frame = pd.read_csv(io.BytesIO(clean_raw))
    require(set(frame['symbol']) == {'BTCUSDT'} and set(frame['exchange']) == {'Binance'}, 'Unexpected raw spot identity')
    ends = pd.to_datetime(frame['bar_end_exclusive_utc'], utc=True)
    opens = pd.to_datetime(frame['open_time_utc'], utc=True)
    dates = pd.to_datetime(frame['date'], utc=True)
    require(opens.equals(dates) and (ends - opens).eq(pd.Timedelta(days=1)).all()
            and opens.diff().iloc[1:].eq(pd.Timedelta(days=1)).all(), 'Expected unique continuous native UTC daily bars')
    require(len(frame) == receipt['period']['daily_rows'], 'Daily tape differs from original receipt')
    numbers = frame[['open', 'high', 'low', 'close', 'volume_btc', 'quote_volume_usdt']]
    require(np.isfinite(numbers.to_numpy()).all() and (numbers.iloc[:, :4] > 0).all().all()
            and (numbers.iloc[:, 4:] >= 0).all().all(), 'Invalid measured daily input')
    quality = DAILY / 'BTCUSDT-1d-2018-01_2026-10-issues.csv'
    warnings = list(csv.DictReader(io.StringIO(read(quality, bindings).decode())))
    require(len(warnings) == receipt['actual_quality']['warning_issues'] and all(row['severity'] == 'WARNING' for row in warnings),
            'Quality warning projection differs from the original daily receipt')
    source = frame.rename(columns={'volume_btc': 'volume', 'quote_volume_usdt': 'amount'})
    return source[INPUT], ends, {row['date'] for row in warnings}, receipt


def independent_last_row(prefix):
    opens, highs, lows, closes, volumes, amounts = (prefix[column].tolist() for column in INPUT[2:])
    ref, opened, high, low, close = closes[-2], opens[-1], highs[-1], lows[-1], closes[-1]
    returns = [current / previous - 1 for previous, current in zip(closes[-21:-1], closes[-20:], strict=True)]
    return [opened / ref - 1, high / ref - 1, low / ref - 1, close / ref - 1, (high - low) / ref,
            (close - opened) / ref, (high - max(opened, close)) / ref, (min(opened, close) - low) / ref,
            volumes[-1] / mean(volumes[-20:]) - 1, amounts[-1] / mean(amounts[-20:]) - 1,
            close / closes[-2] - 1, close / closes[-6] - 1, close / closes[-21] - 1, stdev(returns)]


def run():
    bindings = {}
    transform, feature_order, source_slice_hash = compile_source_projection(bindings)
    source, ends, warn_dates, daily_receipt = clean_frame(bindings)
    all_components = transform(source)[feature_order]
    source_dates = {day: i for i, day in enumerate(source['date'])}
    spot, events = bound(SPOT, 'intake_by_event.json', bindings)
    require(spot['requested_event_groups'] == len(events) == spot['successful_projections'] == 18
            and spot['historical_information_availability_verified'] == 0 and spot['settlement_outcomes_read'] is False,
            'Unexpected inspected event scope or historical timing claims')
    results = []
    complete = set()
    for episode in events:
        window = episode['window']
        cutoff = datetime.fromisoformat(window['cutoff'])
        require(cutoff.utcoffset() == timedelta(0) and cutoff.date().isoformat() == window['date'], 'Invalid event cutoff')
        exact_day = (cutoff.date() - timedelta(days=1)).isoformat()
        packet = json.loads(read(SPOT / episode['file'], bindings, spot['files_sha256'][episode['file']]))
        require(packet['decision_cutoff_utc'] == window['cutoff'] and packet['event_group'] == window['event_group']
                and packet['historical_available_at_utc'] is None, 'Event identity or availability changed')
        row = {'event_group': window['event_group'], 'decision_cutoff_utc': window['cutoff'],
               'required_previous_utc_day': exact_day, 'actual_historical_available_at_utc': None,
               'source_bar_end_utc': None, 'source_components_in_original_order': None,
               'admitted_to_common_method_input': False, 'status': 'previous_complete_daily_bar_missing'}
        index = source_dates.get(exact_day)
        if index is not None:
            prefix = source.iloc[:index + 1].copy()
            cause = ends.iloc[index]
            require(cause < cutoff and (index + 1 == len(source) or ends.iloc[index + 1] > cutoff), 'Daily prefix crosses the cutoff')
            candidate = transform(prefix)[feature_order].iloc[-1].to_numpy(dtype=float)
            comparison = all_components.iloc[index].to_numpy(dtype=float)
            require(np.array_equal(candidate, comparison, equal_nan=True), 'Future daily suffix changed pre-cutoff components')
            require(np.isfinite(candidate).all() and np.allclose(candidate, independent_last_row(prefix), rtol=0, atol=1e-12),
                    'Pinned causal equations differ from independent arithmetic on the real daily prefix')
            row.update(status='nominal_pre_cutoff_source_components_materialized', source_bar_end_utc=cause.isoformat(),
                       source_components_in_original_order=candidate.tolist(),
                       latest_21_source_bars_with_original_quality_warning=sorted(set(prefix['date'].tail(21)) & warn_dates))
            complete.add(exact_day)
        results.append(row)
    require(len({row['event_group'] for row in results}) == len(results), 'Duplicate event identities')
    return {'state': 'original_causal_formula_components_measured_on_retained_daily_btc',
            'recorded_at_utc': datetime.now(UTC).isoformat(), 'original_baseline_feature_order_reused': feature_order,
            'source_ast_projection_sha256': source_slice_hash, 'omitted_stock_price_limit_fields': STOCK_ONLY,
            'raw_mapping': {'price': 'raw BTCUSDT UTC OHLC', 'previous_close': 'observed previous UTC daily close',
                            'volume': 'native BTC volume', 'amount': 'native USDT quote turnover'},
            'daily_input_period': daily_receipt['period'], 'event_windows_examined': len(results),
            'event_windows_with_nominal_causal_daily_prefix': len(complete),
            'events_with_missing_daily_context': len(results) - len(complete),
            'historical_receipt_attested_event_windows': 0, 'formal_method_input_admissions': 0,
            'real_prefix_and_independent_arithmetic_crosschecks': len(complete), 'formal_factor_vector_selected': False,
            'future_label_expressions_executed': 0, 'model_fits_or_prediction_runs': 0, 'market_scores_calculated': 0,
            'network_requests': 0, 'numpy_version': np.__version__, 'pandas_version': pd.__version__,
            'source_files_sha256': bindings, 'runner_sha256': digest(Path(__file__).read_bytes()),
            'limits': ['Raw daily BTC prices do not establish stock adjustment or exchange-session semantics.',
                       'Only baseline price-volume formulas were projected. Stock controls, weights and estimator inputs remain subject to review.',
                       'Nominal daily close before cutoff leaves historical receipt unverified. The minutes cannot stand in for missing daily history.']}, results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    output = parser.parse_args().output
    if output.exists():
        raise FileExistsError(output)
    report, values = run()
    rows = ''.join(json.dumps(row, sort_keys=True, allow_nan=False) + '\n' for row in values).encode()
    report['files_sha256'] = {'daily_components_by_development_event.jsonl': digest(rows)}
    with TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / output.name
        stage.mkdir()
        (stage / 'daily_components_by_development_event.jsonl').write_bytes(rows)
        (stage / 'completion.json').write_text(json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + '\n')
        stage.rename(output)
    print(json.dumps({key: report[key] for key in ('event_windows_examined', 'event_windows_with_nominal_causal_daily_prefix',
                                                  'events_with_missing_daily_context', 'formal_method_input_admissions')}))


if __name__ == '__main__':
    main()
