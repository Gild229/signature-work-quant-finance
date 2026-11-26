import argparse
import csv
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import io
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
PREVIOUS_PATH = HERE / '174_build_btc_daily_source_factor_components.py'
PREVIOUS = runpy.run_path(str(PREVIOUS_PATH))
ROOT, require, digest, read = (PREVIOUS[key] for key in ('ROOT', 'require', 'digest', 'read'))
BASE = ROOT / 'btc_daily_source_factor_components_20261126'
EXTENSION = ROOT / 'btc_daily_november_development_history_20261126'
OUTPUT = ROOT / 'btc_daily_source_factor_components_november_complete_20261126'
BASE_LEAF = 'daily_components_by_development_event.jsonl'
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
MARKET_COLUMNS = ('open', 'high', 'low', 'close', 'volume_btc', 'quote_volume_usdt')


def timestamps(day):
    opened = datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=UTC)
    return opened, opened + DAY


def to_utc_microseconds(stamp):
    elapsed = stamp - EPOCH
    return (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds


def read_archived_bar(day, fields, manifest, bindings):
    name = f'BTCUSDT-1d-{day}'
    zip_name = name + '.zip'
    archive = 'raw/' + zip_name
    check = archive + '.CHECKSUM'
    raw = read(EXTENSION / archive, bindings, manifest[archive])
    expected, target = read(EXTENSION / check, bindings, manifest[check]).decode('ascii').strip().split(maxsplit=1)
    require(target.lstrip('*') == zip_name and digest(raw) == expected, 'Archive checksum does not bind exact native file')
    with ZipFile(io.BytesIO(raw)) as source:
        member, = source.infolist()
        require(member.filename == name + '.csv' and member.file_size <= 4096, 'Unexpected native archive member or size')
        bars = list(csv.reader(io.StringIO(source.read(member).decode())))
    native, = bars
    require(len(native) == 12, 'Expected one native Binance spot kline row')
    opening, ending = timestamps(day)
    require(int(native[0]) == to_utc_microseconds(opening) and int(native[6]) + 1 == to_utc_microseconds(ending),
            'Incorrect original native UTC bar bounds')
    require(datetime.fromisoformat(fields['open_time_utc']) == opening and datetime.fromisoformat(fields['bar_end_exclusive_utc']) == ending,
            'Normalized row changed the source UTC boundaries')
    source_numbers = tuple(Decimal(native[index]) for index in (1, 2, 3, 4, 5, 7))
    opening_price, high, low, close, base, quote = source_numbers
    require(all(value.is_finite() and value > 0 for value in source_numbers)
            and low <= min(opening_price, close) <= max(opening_price, close) <= high
            and low * base <= quote <= high * base and 0 < int(native[8]) == int(fields['trade_count']),
            'Invalid or inconsistent archive price, trade count or native turnover')
    require(source_numbers == tuple(Decimal(fields[key]) for key in MARKET_COLUMNS), 'Normalized row changed native OHLCV or USDT turnover')


def extended_daily(bindings):
    acquisition = json.loads(read(EXTENSION / 'completion.json', bindings))
    manifest = acquisition['files_sha256']
    raw = read(EXTENSION / 'daily_extension.csv', bindings, manifest['daily_extension.csv'])
    reader = csv.DictReader(io.StringIO(raw.decode()))
    expected_header = ['date', 'symbol', 'exchange', 'open_time_utc', 'bar_end_exclusive_utc', *MARKET_COLUMNS, 'trade_count']
    require(reader.fieldnames == expected_header, 'Daily extension uses a different normalized input schema')
    rows = list(reader)
    expected = [(date(2026, 11, 1) + i * DAY).isoformat() for i in range(23)]
    require([row['date'] for row in rows] == expected, 'New development dates are missing, reordered, or outside the bounded period')
    for row in rows:
        require((row['symbol'], row['exchange']) == ('BTCUSDT', 'Binance'), 'Unexpected symbol or exchange in extension')
        read_archived_bar(row['date'], row, manifest, bindings)
    frame = pd.read_csv(io.BytesIO(raw)).rename(columns={'volume_btc': 'volume', 'quote_volume_usdt': 'amount'})
    ends = pd.to_datetime(frame['bar_end_exclusive_utc'], utc=True)
    return frame[PREVIOUS['INPUT']], ends, expected


def run():
    bindings = {}
    prior = json.loads(read(BASE / 'completion.json', bindings))
    read(PREVIOUS_PATH, bindings, prior['runner_sha256'])
    expected = [json.loads(line) for line in read(BASE / BASE_LEAF, bindings, prior['files_sha256'][BASE_LEAF]).splitlines()]
    transform, feature_order, slice_hash = PREVIOUS['compile_source_projection'](bindings)
    require(prior['source_ast_projection_sha256'] == slice_hash and prior['original_baseline_feature_order_reused'] == feature_order,
            'The original 14-component candidate transform changed')
    old, old_ends, known_warnings, _ = PREVIOUS['clean_frame'](bindings)
    added, added_ends, added_dates = extended_daily(bindings)
    require(old_ends.iloc[-1] + DAY == added_ends.iloc[0], 'Archive extension failed to join the original UTC daily tape')
    daily = pd.concat((old, added), ignore_index=True)
    ends = pd.concat((old_ends, added_ends), ignore_index=True)
    require(ends.diff().iloc[1:].eq(DAY).all() and daily['date'].is_unique, 'Daily tape contains a missing or repeated bar')
    by_date = {day: i for i, day in enumerate(daily['date'])}
    full_components = transform(daily)[feature_order]
    later = []
    original_count = 0
    for before in expected:
        cutoff = datetime.fromisoformat(before['decision_cutoff_utc'])
        required_day = (cutoff.date() - DAY).isoformat()
        require(before['required_previous_utc_day'] == required_day and cutoff.utcoffset() == timedelta(0), 'Event cutoff does not match UTC prior bar')
        index = by_date[required_day]
        prefix = daily.iloc[:index + 1]
        end = ends.iloc[index]
        require(end < cutoff and (index + 1 == len(ends) or ends.iloc[index + 1] > cutoff), 'Included a bar after the event cutoff')
        components = transform(prefix)[feature_order].iloc[-1].to_numpy(dtype=float)
        require(np.isfinite(components).all() and np.array_equal(components, full_components.iloc[index].to_numpy(dtype=float)),
                'Later archived data changed pre-cutoff feature components')
        require(np.allclose(components, PREVIOUS['independent_last_row'](prefix), rtol=0, atol=1e-12),
                'The authoritative transform and independent real-prefix arithmetic differ')
        if before['source_components_in_original_order'] is not None:
            require(components.tolist() == before['source_components_in_original_order'] and end.isoformat() == before['source_bar_end_utc'],
                    'Extending the daily tape altered an earlier checked development event')
            original_count += 1
            later.append(before)
            continue
        dependencies = prefix['date'].tail(21).tolist()
        later.append(before | {'status': 'nominal_pre_cutoff_source_components_materialized',
                               'source_bar_end_utc': end.isoformat(), 'source_components_in_original_order': components.tolist(),
                               'latest_21_source_bar_dates': dependencies,
                               'latest_21_source_bars_with_original_quality_warning': sorted(set(dependencies) & known_warnings)})

    require(len(later) == 18 and original_count == 14 and all(record['actual_historical_available_at_utc'] is None
                                                             and record['admitted_to_common_method_input'] is False for record in later),
            'Expected development-only daily component scope')
    return {'state': 'nominal_utc_daily_feature_context_completed_for_all_eighteen_development_groups',
            'recorded_at_utc': datetime.now(UTC).isoformat(), 'previous_daily_rows': len(old), 'added_daily_rows': len(added),
            'total_daily_rows': len(daily), 'new_btc_underlying_archive_dates_utc': added_dates,
            'earlier_group_components_exactly_reproduced': original_count, 'latest_group_components_added': len(later) - original_count,
            'development_event_groups_with_candidate_components': len(later), 'point_in_time_historical_receipt_verified': 0,
            'historical_available_at_utc': None, 'formal_method_input_admissions': 0,
            'original_baseline_feature_order_reused': feature_order, 'source_ast_projection_sha256': slice_hash,
            'original_three_stock_limit_fields_omitted': prior['omitted_stock_price_limit_fields'],
            'network_requests': 0, 'settlement_outcomes_read': 0, 'labels_generated': 0, 'models_fit': 0, 'returns_calculated': 0,
            'source_files_sha256': bindings, 'runner_sha256': digest(Path(__file__).read_bytes()),
            'limits': ['Archive bars are historical underlying-price context. Nominal completion before cutoff does not establish historical delivery.',
                       'No feature set or method was approved; this extension is segregated from evaluation.',
                       'Full BTC spot bars from November 21–23 are now development access and future studies must record that exposure separately.']}, later


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    output = parser.parse_args().output
    if output.exists():
        raise FileExistsError(output)
    report, rows = run()
    values = ''.join(json.dumps(row, sort_keys=True, allow_nan=False) + '\n' for row in rows).encode()
    report['files_sha256'] = {BASE_LEAF: digest(values)}
    with TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / output.name
        stage.mkdir()
        (stage / BASE_LEAF).write_bytes(values)
        (stage / 'completion.json').write_text(json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + '\n')
        stage.rename(output)
    print(json.dumps({key: report[key] for key in ('added_daily_rows', 'earlier_group_components_exactly_reproduced',
                                                   'latest_group_components_added', 'point_in_time_historical_receipt_verified')}))


if __name__ == '__main__':
    main()
