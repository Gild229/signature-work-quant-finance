import argparse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener


API = 'https://clob.polymarket.com'
MAX_BODY = 2**20
SIDES = ('yes', 'no')
SCHEMA = 'polymarket_public_rest_observations_v1'
HEADERS = ('Date', 'Age', 'Cache-Control', 'Content-Type')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(body):
    return hashlib.sha256(body).hexdigest()


def unique_pairs(pairs):
    body = dict(pairs)
    require(len(body) == len(pairs), 'Duplicate JSON fields')
    return body


def read_json(body):
    return json.loads(body, object_pairs_hook=unique_pairs, parse_float=Decimal)


def roster_paths(roster):
    require(set(roster) == {'condition_id', 'yes', 'no'}, 'Declare one condition and both outcome token IDs')
    condition = roster['condition_id']
    require(isinstance(condition, str) and re.fullmatch('0x[0-9a-f]{64}', condition), 'Invalid condition ID')
    tokens = [roster[side] for side in SIDES]
    require(all(isinstance(token, str) and re.fullmatch('[1-9][0-9]{0,77}', token) for token in tokens)
            and tokens[0] != tokens[1], 'Invalid or duplicated token ID')
    return {'market_info': '/clob-markets/' + condition,
            **{side: '/book?' + urlencode({'token_id': roster[side]}) for side in SIDES}}


def decimal(value, *, zero=False, maximum=None):
    require(isinstance(value, (Decimal, int, str)) and not isinstance(value, bool), 'Expected an exact decimal')
    number = Decimal(value)
    require(number.is_finite() and (number >= 0 if zero else number > 0)
            and (maximum is None or number < maximum), 'Nonfinite or out-of-range decimal')
    return number


def project_market(body, roster):
    tokens = body['t']
    require(isinstance(tokens, list) and len(tokens) == 2, 'Expected two CLOB tokens')
    matches = {token['o'].lower(): token['t'] for token in tokens}
    require(matches == {key: roster[key] for key in SIDES}, 'CLOB outcome slots or tokens differ from the declared roster')
    taker_delay = body.get('itode')
    require(taker_delay is None or type(taker_delay) is bool, 'Invalid reported taker-delay flag')
    base_fees = {field: body.get(field) for field in ('mbf', 'tbf')}
    order_age = body.get('oas')
    require(all(value is None or type(value) is int and value >= 0 for value in (*base_fees.values(), order_age)),
            'Invalid base fee or minimum order age')
    descriptor = body.get('fd')
    fee = None
    if descriptor is not None:
        exponent = descriptor['e']
        taker_only = descriptor['to']
        require(type(exponent) is int and exponent >= 0 and type(taker_only) is bool, 'Invalid fee descriptor')
        fee = {'rate': str(decimal(descriptor['r'], zero=True)), 'exponent': exponent, 'taker_only': taker_only}
    return {'min_order_size': str(decimal(body['mos'])), 'tick_size': str(decimal(body['mts'], maximum=1)),
            'maker_base_fee_bps': base_fees['mbf'], 'taker_base_fee_bps': base_fees['tbf'], 'fee_descriptor': fee,
            'reported_taker_delay_enabled': taker_delay, 'reported_minimum_order_age_seconds': order_age}


def project_book(body, roster, side):
    require(body['market'] == roster['condition_id'] and body['asset_id'] == roster[side], 'Mismatched book identity')
    minimum = decimal(body['min_order_size'])
    tick = decimal(body['tick_size'], maximum=1)
    timestamp = body['timestamp']
    require(isinstance(timestamp, str) and re.fullmatch('[1-9][0-9]{12}', timestamp), 'Missing millisecond snapshot clock')
    require(isinstance(body['hash'], str) and bool(body['hash']), 'Missing venue book hash')
    require(type(body['neg_risk']) is bool, 'Missing venue negative-risk flag')
    level_prices = {}
    for label in ('bids', 'asks'):
        require(isinstance(body[label], list), 'Order book side is not a list')
        prices = [decimal(level['price'], maximum=1) for level in body[label]]
        require(len(prices) == len(set(prices)), 'Multiple displayed levels at one price')
        for level in body[label]:
            decimal(level['size'])
        level_prices[label] = prices
    bid = max(level_prices['bids'], default=None)
    ask = min(level_prices['asks'], default=None)
    status = 'missing_side'
    if bid is not None and ask is not None:
        status = 'locked_or_crossed' if bid >= ask else 'two_sided'
    return {'timestamp_ms': int(timestamp), 'venue_hash': body['hash'], 'status': status, 'min_order_size': str(minimum),
            'tick_size': str(tick), 'neg_risk': body['neg_risk'], 'bid_levels': len(level_prices['bids']),
            'ask_levels': len(level_prices['asks'])}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(role, path, destination, context):
    url = API + path
    request = Request(url, headers={'Accept': 'application/json'})
    opener = build_opener(NoRedirect(), HTTPSHandler(context=context))
    utc_start, mono_start = time.time_ns(), time.monotonic_ns()
    status, headers, body, reason = None, {}, b'', None
    try:
        try:
            response = opener.open(request, timeout=8)
        except HTTPError as error:
            response = error
        with response:
            status = response.code
            headers = {key: response.headers.get(key) for key in HEADERS}
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                body = b''
                reason = 'response_body_limit_exceeded'
    except (URLError, OSError) as error:
        reason = type(error.reason if isinstance(error, URLError) and isinstance(error.reason, BaseException) else error).__name__
    mono_end, utc_end = time.monotonic_ns(), time.time_ns()
    body_path = destination / f'{role}_response.bin'
    body_path.write_bytes(body)
    return {'request_url': url, 'http_status': status, 'headers': headers, 'failure': reason,
            'sent_utc_epoch_ns': utc_start, 'completed_utc_epoch_ns': utc_end,
            'sent_monotonic_ns': mono_start, 'completed_monotonic_ns': mono_end,
            'body_file': body_path.name, 'body_bytes': len(body), 'body_sha256': digest(body)}


def analyze(output, capture):
    require(capture['schema'] == SCHEMA, 'Unexpected capture schema')
    roster = capture['roster']
    paths = roster_paths(roster)
    records, observed, failures = capture['requests'], {}, {}
    require(set(records) == set(paths), 'Capture omitted or repeated a request role')
    for role, path in paths.items():
        record = records[role]
        require(record['request_url'] == API + path and record['body_file'] == f'{role}_response.bin',
                'Source URL or body path does not match the declared role')
        require(record['sent_monotonic_ns'] <= record['completed_monotonic_ns'], 'Request clocks are out of order')
        raw = (output / record['body_file']).read_bytes()
        require(digest(raw) == record['body_sha256'] and len(raw) == record['body_bytes'], 'Response evidence changed')
        if record['http_status'] != 200 or record['failure'] is not None:
            failures[role] = record['failure'] or f"http_{record['http_status']}"
            continue
        try:
            body = read_json(raw)
            observed[role] = project_market(body, roster) if role == 'market_info' else project_book(body, roster, role)
        except (ArithmeticError, KeyError, TypeError, ValueError) as failure:
            failures[role] = {'reason_class': type(failure).__name__, 'reason': str(failure)[:200]}

    books = [observed[side] for side in SIDES if side in observed]
    info = observed.get('market_info')
    agreement = None
    if info is not None and len(books) == 2:
        agreement = all(all(Decimal(book[field]) == Decimal(info[field]) for field in ('min_order_size', 'tick_size'))
                        for book in books) and books[0]['neg_risk'] == books[1]['neg_risk']
    return {'observed_public_fields': observed, 'unusable_endpoints': failures,
            'both_native_books_two_sided': len(books) == 2 and all(book['status'] == 'two_sided' for book in books),
            'book_snapshot_venue_clock_delta_ms': abs(books[0]['timestamp_ms'] - books[1]['timestamp_ms']) if len(books) == 2 else None,
            'bundle_request_envelope_duration_ns': max(record['completed_monotonic_ns'] for record in records.values())
            - min(record['sent_monotonic_ns'] for record in records.values()),
            'metadata_and_book_minimum_tick_agreement': agreement,
            'fee_rounding_and_aggregation_venue_verified': False,
            'venue_parameter_effective_interval_verified': False,
            'common_order_arrival_quote_verified': False,
            'eligible_for_market_return': False}


def serialize(record):
    return json.dumps(record, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False) + '\n'


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    remote = commands.add_parser('capture')
    remote.add_argument('--roster', type=Path, required=True)
    remote.add_argument('--output', type=Path, required=True)
    remote.add_argument('--ca-bundle', type=Path)
    local = commands.add_parser('audit')
    local.add_argument('capture_directory', type=Path)
    args = parser.parse_args()
    if args.command == 'audit':
        capture = read_json((args.capture_directory / 'capture.json').read_bytes())
        print(serialize(analyze(args.capture_directory, capture)), end='')
        return
    roster = read_json(args.roster.read_bytes())
    paths = roster_paths(roster)
    context = ssl.create_default_context(cafile=args.ca_bundle)
    args.output.mkdir()
    with ThreadPoolExecutor(max_workers=len(paths)) as pool:
        futures = {role: pool.submit(fetch, role, path, args.output, context) for role, path in paths.items()}
        records = {role: future.result() for role, future in futures.items()}
    capture = {'schema': SCHEMA, 'roster': roster, 'requests': records,
               'runner_sha256': digest(Path(__file__).read_bytes()),
               'custom_ca_bundle_sha256': digest(args.ca_bundle.read_bytes()) if args.ca_bundle else None}
    (args.output / 'capture.json').write_text(serialize(capture), encoding='utf-8')
    result = analyze(args.output, capture)
    (args.output / 'execution_observation.json').write_text(serialize(result), encoding='utf-8')
    print(serialize(result), end='')


if __name__ == '__main__':
    main()
