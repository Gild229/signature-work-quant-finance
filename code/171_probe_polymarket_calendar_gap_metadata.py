import importlib.util
import json
import re
import ssl
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener


EVIDENCE = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
SOURCE = EVIDENCE / 'polymarket_metadata_inventory_20261125'
OUTPUT = EVIDENCE / 'polymarket_long_calendar_gap_metadata_20261126'
PARSER = Path(__file__).with_name('14_inventory_polymarket_event_metadata.py').resolve()
ENDPOINT = 'https://gamma-api.polymarket.com/events/keyset'
DOCS = 'https://docs.polymarket.com/api-reference/events/list-events-keyset-pagination'
DATES = ('2026-07-17', '2026-07-18', '2026-07-19', '2026-08-02', '2026-08-03')
RULE = '613a7d9d98c613e2f86ee7bbe3d808c24121d00ea87889d8424874c5fc8ca81d'
CONTROL = DATES[0]
MAX_BYTES = 2_000_000
FIELDS = {'events', 'next_cursor', 'id', 'slug', 'title', 'endDate', 'negRisk', 'markets',
          'conditionId', 'groupItemTitle', 'startDate', 'acceptingOrdersTimestamp', 'description', 'outcomes'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def digest(data):
    return sha256(data).hexdigest()


def source_inputs():
    inputs = {}
    receipt_file = SOURCE / 'completion.json'
    receipt_data = receipt_file.read_bytes()
    receipt = json.loads(receipt_data)
    inputs[str(receipt_file)] = digest(receipt_data)
    parser_hash = digest(PARSER.read_bytes())
    if parser_hash != receipt['runner_sha256']:
        raise ValueError('Prior metadata parser differs from the original runner')
    inputs[str(PARSER)] = parser_hash
    for key in ('v2-resolved/coverage.json', 'v2-resolved/event_inventory.jsonl'):
        path = SOURCE / key
        contents = path.read_bytes()
        checksum = digest(contents)
        if checksum != receipt['files_sha256'][key]:
            raise ValueError(f'Prior source hash mismatch for {key}')
        inputs[str(path)] = checksum
        if key.endswith('coverage.json'):
            rule = json.loads(contents)['operative_rule_clause']
        else:
            rows = [json.loads(line) for line in contents.splitlines()]
    if digest(rule.encode()) != RULE:
        raise ValueError('Previous rule fingerprint differs from the intended early cohort')
    indexed = {row['event_date_et']: row for row in rows}
    if len(indexed) != len(rows) or not indexed[CONTROL]['metadata_ready']:
        raise ValueError('Prior inventory is not unique or July 17 control is unavailable')
    for day in DATES[1:]:
        previous = indexed[day]
        if (previous['gamma_fetch_status'] != 'http_404' or previous['listed_contract_count'] != 0
                or [item['status'] for item in previous['prior_slug_attempts']] != ['http_404']):
            raise ValueError(f'Expected two prior slug failures for {day}')
    spec = importlib.util.spec_from_file_location('sealed_metadata_parser', PARSER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return indexed, inputs, rule, module


def project_fields(obj):
    return {key: value for key, value in obj.items() if key in FIELDS}


def get_catalog(opener, url):
    request = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'SW-bounded-metadata-audit/1.0'})
    try:
        with opener.open(request, timeout=12) as response:
            if response.status != 200:
                return None, f'http_{response.status}'
            payload = response.read(MAX_BYTES + 1)
    except HTTPError as error:
        error.close()
        return None, f'http_{error.code}'
    except (OSError, URLError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        return None, f'transport_{type(reason).__name__}'
    if len(payload) > MAX_BYTES:
        return None, 'response_exceeds_byte_cap'
    try:
        return json.loads(payload, object_hook=project_fields), 'http_200'
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, 'invalid_json'


def event_probe(opener, day_text, previous, expected_rule, parser):
    day = date.fromisoformat(day_text)
    ref = datetime.combine(day, time(12), parser.NY).astimezone(UTC)
    cutoff = ref - timedelta(hours=6)
    if parser.timestamp(previous['expected_reference_open_utc']) != ref:
        raise ValueError(f'Prior ET reference differs for {day_text}')
    params = {'limit': 20, 'title_search': 'Bitcoin above', 'closed': 'any',
              'end_date_min': (ref - timedelta(minutes=1)).isoformat(),
              'end_date_max': (ref + timedelta(minutes=1)).isoformat()}
    url = ENDPOINT + '?' + urlencode(params)
    payload, status = get_catalog(opener, url)
    result = {'date_et': day_text, 'request_url': url, 'planned_reference_utc': ref.isoformat(),
              'expected_control': day_text == CONTROL, 'archive_shard_listed_in_previous_inventory': previous['archive_shard_listed'],
              'source_status': status, 'candidate_events': [], 'first_page_truncated_or_cursor_present': None}
    if not isinstance(payload, dict) or not isinstance(payload.get('events'), list):
        result['catalog_state'] = 'request_or_schema_unverified'
        return result
    events = payload['events']
    truncated = len(events) >= params['limit'] or bool(payload.get('next_cursor'))
    result['first_page_truncated_or_cursor_present'] = truncated
    result['returned_event_count'] = len(events)
    title_pattern = re.compile(rf'^Bitcoin\s+above\b.*\bon\s+{day.strftime("%B")}\s+{day.day}(?!\d)', re.I)
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get('title'), str) or not title_pattern.match(event['title']):
            continue
        if parser.timestamp(event.get('endDate')) != ref:
            continue
        markets = event.get('markets')
        event_id, slug = event.get('id'), event.get('slug')
        if (not isinstance(event_id, (int, str)) or not str(event_id).isdigit()
                or not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9-]+', slug)
                or event.get('negRisk') is not False or not isinstance(markets, list) or not markets
                or not all(isinstance(market, dict) for market in markets)):
            result['candidate_events'].append({'validation': 'candidate_event_fields_unverified'})
            continue
        projected = [parser.pick_market_fields(market, ref, cutoff - timedelta(hours=6), cutoff, expected_rule)
                     for market in markets]
        identifiers = [row['condition_id'] for row in projected]
        strikes = [row['strike_usdt'] for row in projected]
        exact_rule = not any(row['metadata_issues'] for row in projected)
        unique = len(set(identifiers)) == len(identifiers) and len(set(strikes)) == len(strikes)
        result['candidate_events'].append({'event_id': str(event_id), 'slug': slug,
                                           'catalog_end_utc': ref.isoformat(), 'contracts': projected,
                                           'validation': 'matched_date_and_early_rule' if exact_rule and unique else 'contract_roster_unverified'})
    result['catalog_state'] = 'no_exact_title_and_noon_reference_in_response'
    if result['candidate_events']:
        result['catalog_state'] = 'candidate_requiring_identity_reconciliation'
    return result


def reconcile(rows, indexed):
    previous_owners = {}
    for day, event in indexed.items():
        for contract in event['contracts']:
            cid = contract['condition_id']
            if cid is not None:
                previous_owners.setdefault(cid, set()).add(day)
    matches = [entry for row in rows for entry in row['candidate_events']
               if entry['validation'] == 'matched_date_and_early_rule']
    candidate_ids = Counter(contract['condition_id'] for entry in matches for contract in entry['contracts'])
    event_ids = Counter(entry['event_id'] for entry in matches)
    control_confirmed = False
    for result in rows:
        if len(result['candidate_events']) != 1:
            continue
        candidate = result['candidate_events'][0]
        if candidate['validation'] != 'matched_date_and_early_rule':
            continue
        day = result['date_et']
        cids = {contract['condition_id'] for contract in candidate['contracts']}
        disjoint_new_matches = event_ids[candidate['event_id']] == 1 and all(candidate_ids[cid] == 1 for cid in cids)
        if day == CONTROL:
            expected = {contract['condition_id'] for contract in indexed[day]['contracts']}
            control_confirmed = (candidate['slug'] == indexed[day]['event_slug'] and cids == expected
                                 and disjoint_new_matches and all(previous_owners[cid] == {day} for cid in cids))
            result['catalog_state'] = 'exact_known_positive_control' if control_confirmed else 'positive_control_did_not_bind'
        elif disjoint_new_matches and cids.isdisjoint(previous_owners):
            result['catalog_state'] = 'new_exact_gamma_metadata_roster'
        else:
            result['catalog_state'] = 'condition_or_event_identity_overlap'
    return control_confirmed


def main():
    if OUTPUT.exists():
        raise FileExistsError('Refusing to repeat the five-request catalogue probe')
    indexed, inputs, rule, parser = source_inputs()
    fixture = json.loads('{"events":[{"slug":"a","outcomePrices":[1,0],"volume":3}],"next_cursor":null}',
                         object_hook=project_fields)
    if fixture != {'events': [{'slug': 'a'}], 'next_cursor': None}:
        raise AssertionError('Unexpected fields survived metadata projection')
    context = ssl.create_default_context(cafile='/etc/ssl/cert.pem')
    opener = build_opener(HTTPSHandler(context=context), NoRedirect())
    OUTPUT.mkdir()
    rows = [event_probe(opener, day, indexed[day], rule, parser) for day in DATES]
    control = reconcile(rows, indexed)
    exact = [row for row in rows if row['catalog_state'] == 'new_exact_gamma_metadata_roster']
    records = OUTPUT / 'calendar_gap_catalogue.json'
    records.write_text(json.dumps(rows, indent=2) + '\n', encoding='utf-8')
    completion = {'recorded_at_utc': datetime.now(UTC).isoformat(), 'source_docs': DOCS,
                  'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__).read_bytes()),
                  'input_sha256': inputs, 'output_sha256': {records.name: digest(records.read_bytes())},
                  'public_get_requests': len(DATES), 'followed_redirects': 0, 'retry_count': 0,
                  'verified_system_ca': '/etc/ssl/cert.pem', 'maximum_response_body_bytes_per_request': MAX_BYTES,
                  'earlier_operative_rule_sha256': RULE, 'control_exact_prior_identity_confirmed': control,
                  'new_exact_same_rule_metadata_dates': [row['date_et'] for row in exact],
                  'new_exact_same_rule_metadata_conditions': sum(len(row['candidate_events'][0]['contracts']) for row in exact),
                  'states_by_date': {row['date_et']: row['catalog_state'] for row in rows},
                  'limitations': ['Gamma event catalogue first page only.', 'Unresolved dates are not proof that markets did not exist.',
                                  'No settlement value, outcome price, order, or trade field inspected or retained.',
                                  'No archive contents or trade eligibility checked. No role or holdout assigned.'],
                  'models_run': 0, 'orders_placed': 0, 'strategy_scores': 0}
    (OUTPUT / 'completion.json').write_text(json.dumps(completion, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'source_status': {row['date_et']: row['source_status'] for row in rows},
                      'states_by_date': completion['states_by_date'], 'new_dates': completion['new_exact_same_rule_metadata_dates'],
                      'new_conditions': completion['new_exact_same_rule_metadata_conditions']}))


if __name__ == '__main__':
    main()
