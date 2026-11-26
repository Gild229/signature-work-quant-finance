import argparse
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile


HOME = Path(__file__).resolve().parent
BASE_HISTORY = HOME / 'data/clean/BTCUSDT-1d-2018-01_2026-10.csv'
BASE_QA = HOME / 'reports/quality/BTCUSDT-1d-2018-01_2026-10-quality.json'
EVIDENCE = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009/btc_daily_november_development_history_20261126')
ENDPOINT = 'https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1d'
SPECIFICATION = 'https://github.com/binance/binance-public-data#klines'
TERMS = 'https://data.binance.vision/terms-of-use.html'
CA_FILE = '/etc/ssl/cert.pem'
START, END = date(2026, 11, 1), date(2026, 11, 23)
DAYS = tuple(START + timedelta(days=i) for i in range((END - START).days + 1))
COLUMNS = ('date', 'symbol', 'exchange', 'open_time_utc', 'bar_end_exclusive_utc', 'open', 'high', 'low', 'close',
           'volume_btc', 'quote_volume_usdt', 'trade_count')
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check(allowed, reason):
    if not allowed:
        raise ValueError(reason)


def digest(contents):
    return sha256(contents).hexdigest()


def encode_json(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()


def base_binding():
    raw, qa_raw = BASE_HISTORY.read_bytes(), BASE_QA.read_bytes()
    checksum, qa = digest(raw), json.loads(qa_raw)
    check(checksum == qa['clean_sha256'] and qa['status'] in {'PASS', 'PASS_WITH_FLAGS'},
          'Existing clean data differs from its successful quality report')
    reader = csv.DictReader(StringIO(raw.decode('ascii')))
    check(tuple(reader.fieldnames or ()) == COLUMNS, 'Existing clean history columns changed')
    history = list(reader)
    end = datetime.combine(START, time(), UTC).isoformat()
    check(len(history) == qa['output_rows'] and history[-1]['date'] == '2026-10-31'
          and history[-1]['bar_end_exclusive_utc'] == end and history[-1]['exchange'] == 'Binance',
          'Existing daily endpoint does not meet the requested extension')
    return {str(BASE_HISTORY): checksum, str(BASE_QA): digest(qa_raw)}


def bounded_get(opener, url, maximum):
    request = Request(url, headers={'User-Agent': 'SW-development-market-data/1.0'})
    try:
        with opener.open(request, timeout=12) as response:
            check(response.status == 200, f'http_{response.status}')
            body = response.read(maximum + 1)
    except HTTPError as error:
        error.close()
        raise ValueError(f'http_{error.code}') from None
    except (URLError, OSError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        raise ValueError(f'transport_{type(reason).__name__}') from None
    check(0 < len(body) <= maximum, 'empty_or_oversized_response')
    return body


def decimal_value(value):
    check(re.fullmatch(r'[0-9]{1,16}(?:\.[0-9]{1,18})?', value) is not None, 'invalid_native_decimal')
    result = Decimal(value)
    check(result > 0, 'nonpositive_price_or_turnover')
    return result


def decode_bar(raw_zip, raw_checksum, archive_name, day):
    summation = raw_checksum.decode('ascii').split()
    check(len(summation) == 2 and summation[1].lstrip('*') == archive_name
          and re.fullmatch(r'[0-9a-f]{64}', summation[0]) is not None, 'invalid_published_checksum_record')
    check(digest(raw_zip) == summation[0], 'archive_sha256_does_not_match_published_checksum')
    member = archive_name.removesuffix('.zip') + '.csv'
    with ZipFile(BytesIO(raw_zip)) as archive:
        check(archive.namelist() == [member] and 0 < archive.getinfo(member).file_size <= 2_048,
              'unexpected_archive_members_or_size')
        native = archive.read(member).decode('ascii')
    rows = list(csv.reader(StringIO(native)))
    check(len(rows) == 1 and len(rows[0]) == 12, 'expected_one_native_spot_kline_without_header')
    opened, opening, high, low, closing, btc, closed, usdt, trade_count, *_ = rows[0]
    start = datetime.combine(day, time(), UTC)
    finish = start + timedelta(days=1)
    start_us = (start - EPOCH) // timedelta(microseconds=1)
    finish_us = (finish - EPOCH) // timedelta(microseconds=1)
    check(opened == str(start_us) and closed == str(finish_us - 1), 'day_open_or_close_not_exact_native_microsecond_boundary')
    prices = tuple(map(decimal_value, (opening, high, low, closing)))
    volume, quote = map(decimal_value, (btc, usdt))
    op, maximum, minimum, cl = prices
    check(minimum <= min(op, cl) <= max(op, cl) <= maximum, 'daily_ohlc_order_inconsistent')
    check(minimum * volume <= quote <= maximum * volume, 'native_quote_turnover_outside_daily_price_volume_envelope')
    check(re.fullmatch(r'[1-9][0-9]{0,15}', trade_count) is not None, 'invalid_native_trade_count')
    return (day.isoformat(), 'BTCUSDT', 'Binance', start.isoformat(), finish.isoformat(), opening, high, low, closing,
            btc, usdt, trade_count)


def acquire(day):
    check(day in DAYS, 'date_outside_authorized_range')
    name = f'BTCUSDT-1d-{day.isoformat()}.zip'
    url = f'{ENDPOINT}/{name}'
    note = {'date_utc': day.isoformat(), 'archive_url': url, 'checksum_url': url + '.CHECKSUM',
            'retrieval_started_at_utc': datetime.now(UTC).isoformat(), 'historical_available_at_utc': None,
            'requests_attempted': 0, 'state': 'unavailable'}
    raw_zip, checksum, bar = None, None, None
    opener = build_opener(HTTPSHandler(context=ssl.create_default_context(cafile=CA_FILE)), NoRedirect())
    try:
        note['requests_attempted'] += 1
        checksum = bounded_get(opener, url + '.CHECKSUM', 1_024)
        note['requests_attempted'] += 1
        raw_zip = bounded_get(opener, url, 32_768)
        bar = decode_bar(raw_zip, checksum, name, day)
        note.update(state='checksum_and_native_bar_verified', archive_path=f'raw/{name}',
                    checksum_path=f'raw/{name}.CHECKSUM', published_archive_sha256=digest(raw_zip))
    except (BadZipFile, ArithmeticError, ValueError) as error:
        note.update(failure=str(error))
    note['retrieval_finished_at_utc'] = datetime.now(UTC).isoformat()
    return note, raw_zip, checksum, bar


def csv_bytes(rows):
    output = StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(COLUMNS)
    writer.writerows(rows)
    return output.getvalue().encode('ascii')


def run():
    binding = base_binding()
    EVIDENCE.mkdir()
    (EVIDENCE / 'raw').mkdir()
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(acquire, DAYS))
    all_results = [item[0] for item in results]
    files, bars = {}, []

    def preserve(name, raw):
        with (EVIDENCE / name).open('xb') as handle:
            handle.write(raw)
        files[name] = digest(raw)

    for note, raw_zip, checksum, bar in results:
        if bar is not None:
            preserve(note['archive_path'], raw_zip)
            preserve(note['checksum_path'], checksum)
            bars.append(bar)
    preserve('intake_by_date.json', encode_json(all_results))
    complete = tuple(row[0] for row in bars) == tuple(day.isoformat() for day in DAYS)
    if complete:
        preserve('daily_extension.csv', csv_bytes(bars))
    receipt = {'state': 'verified_development_daily_extension' if complete else 'partial_development_daily_acquisition',
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'development_only': True,
               'symbol': 'BTCUSDT', 'exchange': 'Binance', 'source_specification': SPECIFICATION, 'source_terms': TERMS,
               'first_date_utc': START.isoformat(), 'last_date_utc': END.isoformat(), 'requested_day_count': len(DAYS),
               'rows': len(bars), 'verified_days': [bar[0] for bar in bars], 'utc_daily_continuity_verified': complete,
               'request_attempts': sum(row['requests_attempted'] for row in all_results),
               'retry_count': 0, 'followed_redirects': 0, 'verified_ca_file': CA_FILE,
               'raw_archive_and_published_checksum_retained_for_verified_days': True,
               'historical_available_at_utc': None, 'daily_history_point_in_time_verified': False,
               'decision_cutoff_inclusion_policy_selected': False,
               'labels_constructed': 0, 'settlement_outcomes_read': False, 'models_run': 0, 'orders_placed': 0,
               'input_files_sha256': binding, 'files_sha256': files, 'runner_sha256': digest(Path(__file__).read_bytes())}
    (EVIDENCE / 'completion.json').write_bytes(encode_json(receipt))
    return receipt


def verify():
    receipt = json.loads((EVIDENCE / 'completion.json').read_bytes())
    check(receipt['input_files_sha256'] == base_binding(), 'extension must bind the same October history')
    check(receipt['runner_sha256'] == digest(Path(__file__).read_bytes()), 'extension runner hash differs')
    for filename, expected in receipt['files_sha256'].items():
        check(digest((EVIDENCE / filename).read_bytes()) == expected, f'retained evidence differs: {filename}')
    if receipt['state'] == 'verified_development_daily_extension':
        bars = []
        for day in DAYS:
            name = f'BTCUSDT-1d-{day.isoformat()}.zip'
            source = EVIDENCE / 'raw' / name
            bars.append(decode_bar(source.read_bytes(), source.with_suffix('.zip.CHECKSUM').read_bytes(), name, day))
        check((EVIDENCE / 'daily_extension.csv').read_bytes() == csv_bytes(bars), 'exact daily extension re-projection differs')
    return receipt


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--acquire', action='store_true')
    modes.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    receipt = run() if args.acquire else verify()
    print(json.dumps({key: receipt[key] for key in ('state', 'rows', 'first_date_utc', 'last_date_utc', 'request_attempts')}))
    if not receipt['utc_daily_continuity_verified']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
