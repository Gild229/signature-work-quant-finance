import argparse
import io
import itertools
import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile


HERE = Path(__file__).resolve().parent
SPOT = HERE / '36_export_polymarket_spot_candidate.py'
SOURCE = runpy.run_path(str(SPOT))
ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
EARLIER = 'polymarket_spot_candidate_20261125'
LATER = 'polymarket_nov21_24_shared_development_events_20261126'
DEFAULT = ROOT / 'polymarket_btc_spot_quote_turnover_20261126'
MINUTE_US = SOURCE['MINUTE_US']
COLUMNS = (*SOURCE['COLUMNS'], 'quote_volume_usdt')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def encode(item):
    return SOURCE['canonical_json'](item) + b'\n'


def load_receipt(folder, filename, bindings):
    path = folder / 'completion.json'
    receipt_raw = path.read_bytes()
    bindings[str(path)] = SOURCE['digest'](receipt_raw)
    receipt = json.loads(receipt_raw)
    raw = SOURCE['read_bound'](folder, receipt, filename)
    bindings[str(folder / filename)] = SOURCE['digest'](raw)
    return receipt, json.loads(raw)


def development_windows(root, bindings):
    early, old_spot = load_receipt(root / EARLIER, 'spot_candidate_manifest.json', bindings)
    late, new_events = load_receipt(root / LATER, 'event_index.json', bindings)
    require(early['outcomes_read'] is False and not early['formal_protocol_frozen']
            and new_events['development_only'] and not late['outcome_fields_read'] and not late['formal_evaluation_selected'],
            'Expected already inspected development-only source identities')
    recorded = {}
    for row in old_spot['events']:
        relative = row['file']
        old = SOURCE['read_bound'](root / EARLIER, early, relative)
        bindings[str(root / EARLIER / relative)] = SOURCE['digest'](old)
        require(bindings[str(root / EARLIER / relative)] == row['file_sha256'], 'Earlier spot packet digest differs')
        recorded[row['event_date_et']] = (row, json.loads(old))
    require(len(recorded) == 14 and tuple(sorted(recorded)) == SOURCE['EXPECTED_DATES'], 'Earlier development roster changed')
    early_windows = [{'event_group': row['event_group'], 'date': day, 'start': row['window_start_utc'],
                      'cutoff': row['candidate_cutoff_utc'], 'prior_archive_sha256': row['source_archive_sha256'],
                      'prior_checksum_sha256': row['published_checksum_file_sha256']}
                     for day, (row, _) in sorted(recorded.items())]
    late_windows = [{'event_group': row['event_group'], 'date': row['event_date_et'], 'start': row['start_inclusive_utc'],
                     'cutoff': row['decision_time_utc'], 'polymarket_input_packet_sha256': row['packet_sha256']}
                    for row in new_events['events']]
    require(len(late_windows) == late['events'] == 4 and all(row['precutoff_status'] == 'complete_projection' for row in new_events['events']),
            'Later development roster changed')
    require(len({item['date'] for item in early_windows + late_windows}) == 18, 'Repeated development dates')
    return early_windows + late_windows, recorded


def read_candidate_lines(lines, start_us, cutoff_us, midnight_us):
    require(cutoff_us - start_us == 360 * MINUTE_US and start_us >= midnight_us
            and (start_us - midnight_us) % MINUTE_US == 0 and cutoff_us <= midnight_us + 1440 * MINUTE_US,
            'Invalid bounded development window')
    start_row = (start_us - midnight_us) // MINUTE_US
    excluded_row = (cutoff_us - midnight_us) // MINUTE_US - 1
    rows = []
    for position, line in enumerate(itertools.islice(lines, start_row, excluded_row), start_row):
        opened, closed = SOURCE['read_time_fields'](line)
        require(opened == midnight_us + position * MINUTE_US and closed == opened + MINUTE_US - 1
                and closed + 1 < cutoff_us, 'Misaligned minute or cutoff violation')
        fields = line.rstrip(b'\r\n').split(b',')
        require(len(fields) == 12, 'Expected native spot kline schema')
        values = SOURCE['read_ohlcv'](line)
        quote = fields[7].decode('ascii')
        quote_value = Decimal(quote)
        volume = Decimal(values[-1])
        require(quote_value.is_finite() and quote_value >= 0 and (volume == 0) == (quote_value == 0),
                'Invalid base or quote volume')
        rows.append([opened, closed, *values, quote])
    require(len(rows) == 359, 'Incomplete strict-before-cutoff minute coverage')
    return rows


def read_projection(archive, filename, window):
    day = date.fromisoformat(window['date'])
    start = SOURCE['utc_time'](window['start'])
    cutoff = SOURCE['utc_time'](window['cutoff'])
    require(start.date() == cutoff.date() == day, 'Spot and development dates differ')
    epoch_us = SOURCE['epoch_us']
    midnight_us = epoch_us(datetime.combine(day, time(), UTC))
    with ZipFile(io.BytesIO(archive)) as dataset:
        require(dataset.namelist() == [filename] and dataset.getinfo(filename).file_size < 2_000_000,
                'Invalid public archive member')
        with dataset.open(filename) as handle:
            return read_candidate_lines(handle, epoch_us(start), epoch_us(cutoff), midnight_us)


def fixture_checks():
    def row(index):
        start = index * MINUTE_US
        return f'{start},4,5,3,4,1,{start + MINUTE_US - 1},4.2,1,0,0,0\n'.encode()

    lines = [row(index) for index in range(360)]
    lines[-1] = b'intentionally unavailable\n'
    end = 360 * MINUTE_US
    picked = read_candidate_lines(iter(lines), 0, end, 0)
    require(len(picked) == 359 and picked[-1][1] + 1 == end - MINUTE_US
            and picked[0][-1] == '4.2', 'Fixture should keep native quote volume and skip cutoff-tied bar')
    cases = {'missing_admissible_minute': lines[:-3], 'in_range_timestamp_error': lines[:17] + lines[16:17] + lines[18:],
             'invalid_quote_turnover': [lines[0].replace(b',4.2,', b',-4.2,')] + lines[1:]}
    for name, changed in cases.items():
        try:
            read_candidate_lines(iter(changed), 0, end, 0)
        except ValueError:
            continue
        raise AssertionError(f'Artificial check failed: {name}')
    return ['native_quote_field_preserved', 'cutoff_tied_row_unread', *cases]


def fetch_window(window, old_data):
    day = window['date']
    filename = f'BTCUSDT-1m-{day}'
    url = f"{SOURCE['BINANCE']}/{filename}.zip"
    checked = {'window': window, 'url': url, 'retrieval_started_at_utc': datetime.now(UTC).isoformat()}
    try:
        archive, archive_sha, check_sha = SOURCE['get_verified_archive'](url)
        checked.update(source_zip_sha256=archive_sha, published_checksum_sha256=check_sha, source_zip_byte_count=len(archive))
        if old_data is not None:
            require(archive_sha == window['prior_archive_sha256'] and check_sha == window['prior_checksum_sha256'],
                    'Published archive no longer matches the pinned earlier copy')
        rows = read_projection(archive, filename + '.csv', window)
        if old_data is not None:
            require([row[:-1] for row in rows] == old_data['ohlcv'][:-1]
                    and old_data['ohlcv'][-1][1] + 1 == SOURCE['epoch_us'](SOURCE['utc_time'](window['cutoff'])),
                    'Earlier OHLCV rows do not match the prefix of the pinned prior projection')
        data = {'role': 'unadmitted retrospective development spot input', 'asset': 'Binance Vision BTCUSDT spot 1m',
                'event_group': window['event_group'], 'decision_cutoff_utc': window['cutoff'],
                'window_start_utc': window['start'], 'historical_available_at_utc': None,
                'columns': list(COLUMNS), 'rows': rows}
        checked.update(status='verified_projection', rows=len(rows), old_ohlcv_prefix_matched=old_data is not None)
    except (ValueError, ArithmeticError, BadZipFile, subprocess.CalledProcessError, OSError) as exc:
        checked.update(status='unavailable', reason=str(exc))
        data = None
    checked['retrieval_finished_at_utc'] = datetime.now(UTC).isoformat()
    return data, checked


def run(root, output):
    require(not output.exists(), 'Refusing to replace an existing intake or repeat archive requests')
    sources = {str(SPOT): SOURCE['digest'](SPOT.read_bytes())}
    windows, old = development_windows(root, sources)
    checks = fixture_checks()
    with TemporaryDirectory(prefix='sw-spot-turnover-', dir=output.parent) as directory:
        stage = Path(directory) / output.name
        stage.mkdir()
        files, notes = {}, []
        for window in windows:
            day = window['date']
            earlier = old[day][1] if day in old else None
            data, note = fetch_window(window, earlier)
            if data is not None:
                name = f'{day}_development_spot.json'
                raw = encode(data)
                (stage / name).write_bytes(raw)
                files[name] = SOURCE['digest'](raw)
                note['file'] = name
            notes.append(note)
        raw = encode(notes)
        (stage / 'intake_by_event.json').write_bytes(raw)
        files['intake_by_event.json'] = SOURCE['digest'](raw)
        result = {'state': 'development_spot_source_projection_complete' if len(files) == len(windows) + 1 else 'development_spot_source_projection_partial',
                  'recorded_at_utc': datetime.now(UTC).isoformat(), 'eligible_scope': 'already inspected development windows only',
                  'requested_event_groups': len(windows), 'successful_projections': len(files) - 1,
                  'strict_nominal_precutoff_rows': sum(note.get('rows', 0) for note in notes),
                  'earlier_ohlcv_prefixes_reconciled': sum(note.get('old_ohlcv_prefix_matched', False) for note in notes),
                  'historical_information_availability_verified': 0, 'admitted_to_shared_method_input': 0,
                  'out_of_window_values_parsed_or_written': 0, 'raw_zip_retained': False,
                  'formal_protocol_frozen': False, 'model_calls': 0, 'market_scores': 0, 'settlement_outcomes_read': False,
                  'source_columns': 'https://github.com/binance/binance-public-data#klines',
                  'source_terms': 'https://data.binance.vision/terms-of-use.html',
                  'limits': 'Daily archive obtained retrospectively. Minute completion is a nominal boundary and does not prove contemporaneous receipt. No feature mapping or data admission has been chosen.',
                  'artificial_checks': checks, 'files_sha256': files, 'source_files_sha256': sources,
                  'runner_sha256': SOURCE['digest'](Path(__file__).read_bytes())}
        (stage / 'completion.json').write_bytes(encode(result))
        require(not output.exists(), 'Output appeared during intake')
        stage.rename(output)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--evidence-root', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, default=DEFAULT)
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    if args.run:
        outcome = run(args.evidence_root, args.output)
        print(outcome['state'], outcome['successful_projections'], outcome['strict_nominal_precutoff_rows'])
    else:
        print(json.dumps({'artificial_checks': fixture_checks(), 'network_requests': 0}))


if __name__ == '__main__':
    main()
