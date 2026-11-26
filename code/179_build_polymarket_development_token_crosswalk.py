import argparse
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUTPUT = ROOT / 'polymarket_development_token_crosswalk_20261126'
SEALED = 'polymarket_shared_development_inputs_20261126'
EARLY = 'polymarket_shared_benchmark_inputs_20261125'
INVENTORY = 'polymarket_metadata_inventory_20261125'
ARCHIVE = 'polymarket_l2_academic_request_scope_20261126'
LATE = 'polymarket_post_fee_threshold_identity_20261126'
WITNESSES = 'polymarket_remaining_depth_token_identity_20261126'
PINS = {
    SEALED: 'a40d971a122e126b583e82eea9641ec8e429f636d6af553678bc898025af7363',
    EARLY: '9c40b5834fca23cecfb6744a3d3af2b74e75e6bde0494deba565f8bc55c1f41a',
    INVENTORY: 'bd5fea426a021b2c1f4e49704872e7802756f123a56b1cf7461882dcba699951',
    ARCHIVE: 'eee0bd700bc5796409d7ab5dacd4ca8219323f6cc4cc17d279c2695ca2703ad2',
    LATE: 'f3e3f69d3e6b3c175cfea86b5400cd60c97fb60018ff1eb8e20c796ec055b70f',
    WITNESSES: 'f5d64fe4c55c3ddf38769ec2c2e5ba206086bd630bf8c43303f06d07f8907f78',
}
GAMMA = 'https://gamma-api.polymarket.com/events/slug/'
DOCS = 'https://docs.polymarket.com/api-reference/events/get-event-by-slug'
FIELDS = {'slug', 'markets', 'conditionId', 'outcomes', 'clobTokenIds', 'groupItemTitle'}
CONDITION = re.compile(r'0x[0-9a-f]{64}')
ASSET = re.compile(r'[1-9][0-9]{0,77}')
SLUG = re.compile(r'bitcoin-above-on-(?:april|may)-[0-9]{1,2}')
DIGEST = re.compile(r'[0-9a-f]{64}')
STRIKE = re.compile(r'\$?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?')
CAP = 900_000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def packed(value, pretty=False):
    formatting = {'indent': 2} if pretty else {'separators': (',', ':')}
    return (json.dumps(value, sort_keys=True, allow_nan=False, **formatting) + '\n').encode()


def digest(raw):
    return sha256(raw).hexdigest()


def read(path, expected, bindings):
    raw = path.read_bytes()
    require(digest(raw) == expected, f'Pinned source differs: {path.name}')
    bindings[str(path)] = expected
    return raw


def index(rows, key):
    data = {row[key]: row for row in rows}
    require(len(data) == len(rows), f'Duplicate {key}')
    return data


def strikes(rows):
    data = {key: Decimal(str(row['strike_usdt'])) for key, row in index(rows, 'condition_id').items()}
    require(all(value.is_finite() and value > 0 for value in data.values()) and len(set(data.values())) == len(data),
            'Invalid or repeated strike')
    return data


def assets(rows, roster):
    mapped = {key: {side: row[field] for side, field in (('Yes', 'yes_asset_id'), ('No', 'no_asset_id'))}
              for key, row in index(rows, 'condition_id').items()}
    tokens = [value for pairs in mapped.values() for value in pairs.values()]
    require(mapped.keys() == set(roster) and len(tokens) == len(set(tokens)) == 2 * len(roster)
            and all(type(value) is str and ASSET.fullmatch(value) and int(value) < 2**256 for value in tokens),
            'Asset identity does not form a complete positive uint256 bijection')
    return mapped


def load_sources():
    bound = {}
    receipts = {key: json.loads(read(ROOT / key / 'completion.json', pin, bound)) for key, pin in PINS.items()}

    def leaf(folder, name):
        path = ROOT / folder / name
        hashes = receipts[folder].get('files_sha256', receipts[folder].get('output_files_sha256'))
        return read(path, hashes[name] if name in hashes else hashes[str(path)], bound)

    sealed = json.loads(leaf(SEALED, 'events.json'))
    expected = index(sealed, 'event_group')
    roster = [row['condition_id'] for event in sealed for row in event['conditions']]
    require(len(sealed) == 18 and len(roster) == len(set(roster)) == 198
            and len({row['event_date_et'] for row in sealed}) == len(sealed)
            and all(CONDITION.fullmatch(value) for value in roster) and all(len(event['conditions']) == 11 for event in sealed)
            and receipts[SEALED]['formal_input_admissions'] == 0, 'Inconsistent 177 development roster')
    early = index(json.loads(leaf(EARLY, 'local_pairing_manifest.json'))['events'], 'event_group')
    inventory = index([item for line in leaf(INVENTORY, 'v2/event_inventory.jsonl').splitlines()
                       if (item := json.loads(line))['event_slug'] in early], 'event_slug')
    archived = index(json.loads(leaf(ARCHIVE, 'rocklabs_request_scope.json'))['events'], 'event_slug')
    require(len(early) == 14 and len(archived) == 3 and archived.keys() <= early.keys(), 'Unexpected early source coverage')
    late = index([row for row in json.loads(leaf(LATE, 'event_rosters.json')) if row['event_slug'] in expected], 'event_slug')
    require(len(late) == 4 and set(expected) == early.keys() | late.keys() and not early.keys() & late.keys(),
            'Unexpected late source coverage')
    witness = index([row for row in json.loads(leaf(WITNESSES, 'snapshot_token_identities.json'))['results']
                     if row.get('gamma_static_condition_token_sha256')], 'event_group')
    require(witness.keys() <= early.keys() - archived.keys(), 'Unexpected witness scope')

    source_hashes = receipts[SEALED]['source_files_sha256']
    capacity = ROOT / 'polymarket_common_market_spot_capacity_20261126/capacity_by_event.json'
    sources = index(json.loads(read(capacity, source_hashes[str(capacity)], bound)), 'event_group')
    known, strike_map = {}, {}
    for row in sealed:
        group, day, cutoff = (row[key] for key in ('event_group', 'event_date_et', 'cutoff_utc'))
        conditions = [item['condition_id'] for item in row['conditions']]
        if group in early:
            entry, gamma = early[group], inventory[group]
            packet = json.loads(leaf(EARLY, 'inputs/' + entry['file']))
            rows = [{'condition_id': entry['case_to_condition'][case['case_id']], 'strike_usdt': case['strike_usdt']}
                    for case in packet['cases']]
            require(entry['event_date_et'] == gamma['event_date_et'] == day
                    and entry['decision_time_utc'] == gamma['candidate_cutoff_utc'] == cutoff
                    and [item['condition_id'] for item in rows] == conditions
                    and gamma['metadata_ready'] and strikes(rows) == strikes(gamma['contracts']),
                    'Early packet differs from sealed roster or archived Gamma strikes')
            if group in archived:
                record = archived[group]
                require(record['event_date_et'] == day and record['candidate_cutoff_utc'] == cutoff
                        and record['gamma_http_status'] == 200 and record['gamma_identity_url'] == GAMMA + group
                        and digest(packed(record['conditions'], pretty=True)) == record['gamma_static_token_mapping_sha256'],
                        'Archived early token source changed')
                known[group] = ('archived_gamma_identity', assets(record['conditions'], conditions))
        else:
            gamma, source = late[group], sources[group]
            path = Path(source['source_market_path'])
            require(path.is_relative_to(ROOT) and source_hashes[str(path)] == source['market_file_sha256'],
                    'Late transport is not receipt-bound')
            packet = json.loads(read(path, source['market_file_sha256'], bound))
            rows = packet['conditions']
            identity = assets(row['conditions'], conditions)
            require(gamma['event_date_et'] == packet['event_date_et'] == day
                    and gamma['diagnostic_cutoff_utc'] == packet['cutoff_exclusive_utc'] == cutoff
                    and packet['event_group'] == group and [item['condition_id'] for item in rows] == conditions
                    and strikes(rows) == strikes(gamma['contracts'])
                    and identity == assets(rows, conditions) == assets(gamma['contracts'], conditions),
                    'Late Gamma, market transport or 177 identity differs')
            known[group] = ('sealed_transport_and_archived_gamma', identity)
        strike_map[group] = strikes(rows)
    return sealed, known, strike_map, witness, bound


def select_fields(pairs):
    projected = {key: value for key, value in pairs if key in FIELDS}
    require(len(projected) == sum(key in FIELDS for key, _ in pairs), 'Duplicate projected Gamma field')
    return projected


def array(value):
    return json.loads(value) if isinstance(value, str) else value


def parse_gamma(raw, group):
    event = json.loads(raw, object_pairs_hook=select_fields)
    require(isinstance(event, dict) and event.get('slug') == group and isinstance(event.get('markets'), list),
            'Gamma event slug or schema differs')
    projection = []
    for market in event['markets']:
        projected = {'conditionId': market['conditionId'], 'outcomes': array(market['outcomes']),
                     'clobTokenIds': array(market['clobTokenIds'])}
        title = market.get('groupItemTitle')
        if title is not None and title != '':
            require(isinstance(title, str) and STRIKE.fullmatch(title.strip()), 'Unparseable Gamma strike')
            projected['groupItemTitle'] = format(Decimal(title.strip().replace('$', '').replace(',', '')), 'f')
        projection.append(projected)
    return {'slug': group, 'markets': sorted(projection, key=lambda row: row['conditionId'])}


def gamma_identity(projection, group, known_strikes, witness):
    require(set(projection) == {'slug', 'markets'} and projection['slug'] == group, 'Unbound Gamma projection')
    rows, verified_strikes = [], 0
    for record in projection['markets']:
        require(set(record) in ({'conditionId', 'outcomes', 'clobTokenIds'}, FIELDS - {'slug', 'markets'}),
                'Unexpected field in Gamma projection')
        names, tokens, condition = (record[key] for key in ('outcomes', 'clobTokenIds', 'conditionId'))
        require(isinstance(names, list) and len(names) == 2 and set(names) == {'Yes', 'No'}
                and isinstance(tokens, list) and len(tokens) == 2 and condition in known_strikes, 'Invalid binary market identity')
        sides = dict(zip(names, tokens, strict=True))
        rows.append({'condition_id': condition, 'yes_asset_id': sides['Yes'], 'no_asset_id': sides['No']})
        if 'groupItemTitle' in record:
            require(Decimal(record['groupItemTitle']) == known_strikes[condition], 'Gamma strike differs from sealed input')
            verified_strikes += 1
    identity = assets(rows, known_strikes)
    if witness is not None:
        require(digest(packed(identity, pretty=True)) == witness['gamma_static_condition_token_sha256']
                and all(row['token_side'] is None or identity[row['condition_id']][row['token_side']] == row['asset_id']
                        for row in witness['snapshots']), 'Gamma mapping differs from archived witnesses')
    return identity, verified_strikes


def fetch(group):
    require(SLUG.fullmatch(group), 'Only known early development slugs may be fetched')
    url = GAMMA + group
    argv = ['curl', '--disable', '--noproxy', '*', '--proto', '=https', '--tlsv1.2', '--request', 'GET',
            '--retry', '0', '--max-redirs', '0', '--connect-timeout', '5', '--max-time', '15', '--max-filesize', str(CAP),
            '--silent', '--header', 'Accept: application/json', '--write-out', '\n%{http_code}', url]
    call = subprocess.run(argv, capture_output=True, timeout=18)
    body, _, code = call.stdout.rpartition(b'\n')
    status = int(code) if re.fullmatch(rb'[0-9]{3}', code) else None
    record = {'event_group': group, 'url': url, 'http_status': status, 'curl_exit': call.returncode,
              'request_count': 1, 'raw_response_sha256': digest(body) if not call.returncode and len(body) <= CAP else None,
              'projection': None, 'failure': None}
    if call.returncode or status != 200 or len(body) > CAP:
        return {**record, 'failure': 'transport_or_http_error'}
    try:
        return {**record, 'projection': parse_gamma(body, group)}
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return {**record, 'failure': 'invalid_identity_projection'}


def assemble(source, attempts):
    sealed, known, strikes_by_group, witness, _ = source
    by_group = index(attempts, 'event_group')
    require(set(by_group) == {row['event_group'] for row in sealed} - known.keys(), 'GET records differ from unresolved roster')
    mappings, status = {}, {}
    for row in sealed:
        group = row['event_group']
        if group in known:
            origin, mapping = known[group]
            mappings[group] = mapping
            status[group] = {'origin': origin, 'independently_compared_strikes': len(mapping)}
            continue
        attempt = by_group[group]
        require(attempt['url'] == GAMMA + group and attempt['request_count'] in (0, 1), 'Invalid request provenance')
        if attempt['projection'] is None:
            status[group] = {'origin': 'unknown', 'reason': attempt['failure'], 'independently_compared_strikes': 0}
            continue
        require(attempt['request_count'] == 1 and attempt['http_status'] == 200 and attempt['curl_exit'] == 0
                and DIGEST.fullmatch(attempt['raw_response_sha256']) and attempt['failure'] is None, 'Unbound live projection')
        try:
            mapping, compared = gamma_identity(attempt['projection'], group, strikes_by_group[group], witness.get(group))
            mappings[group] = mapping
            status[group] = {'origin': 'bounded_gamma_identity_get', 'independently_compared_strikes': compared,
                             'archived_full_mapping_digest_matched': group in witness}
        except (ValueError, KeyError, TypeError, ArithmeticError):
            status[group] = {'origin': 'unknown', 'reason': 'roster_strike_or_witness_difference', 'independently_compared_strikes': 0}

    occurrences = Counter(token for mapping in mappings.values() for sides in mapping.values() for token in sides.values())
    collisions = {token for token, count in occurrences.items() if count > 1}
    for group, mapping in list(mappings.items()):
        if any(token in collisions for sides in mapping.values() for token in sides.values()):
            del mappings[group]
            status[group] = {'origin': 'unknown', 'reason': 'cross_event_token_collision', 'independently_compared_strikes': 0}

    crosswalk = []
    for row in sealed:
        group = row['event_group']
        records = []
        for condition in row['conditions']:
            key = condition['condition_id']
            sides = mappings.get(group, {}).get(key, {})
            records.append({'condition_id': key, 'yes_asset_id': sides.get('Yes'), 'no_asset_id': sides.get('No')})
        crosswalk.append({**{key: row[key] for key in ('event_group', 'event_date_et', 'cutoff_utc')}, 'conditions': records})
    return crosswalk, status


def collect(source):
    known, stop = source[1], False
    attempts = []
    for row in source[0]:
        group = row['event_group']
        if group in known:
            continue
        if stop:
            result = {'event_group': group, 'url': GAMMA + group, 'request_count': 0, 'projection': None,
                      'http_status': None, 'curl_exit': None, 'raw_response_sha256': None, 'failure': 'not_attempted_after_access_limit'}
        else:
            try:
                result = fetch(group)
            except (OSError, subprocess.TimeoutExpired):
                result = {'event_group': group, 'url': GAMMA + group, 'request_count': 1, 'projection': None,
                          'http_status': None, 'curl_exit': None, 'raw_response_sha256': None, 'failure': 'local_transport_failure'}
        stop = stop or result['http_status'] in (401, 403, 429)
        attempts.append(result)
        print(f"{group} identity request status {result['http_status']}", flush=True)
    return attempts


def summary(crosswalk, status, attempts):
    ids = [item[key] for page in crosswalk for item in page['conditions'] for key in ('yes_asset_id', 'no_asset_id') if item[key] is not None]
    conditions = sum(len(page['conditions']) for page in crosswalk)
    require(len(ids) == len(set(ids)) and len(ids) % 2 == 0, 'Crosswalk repeats token IDs')
    return {'events': len(crosswalk), 'conditions': conditions, 'verified_conditions': len(ids) // 2,
            'unknown_conditions': conditions - len(ids) // 2, 'verified_token_ids': len(ids),
            'events_by_origin': dict(Counter(row['origin'] for row in status.values())),
            'independently_compared_strikes': sum(row['independently_compared_strikes'] for row in status.values()),
            'official_gamma_metadata_gets': sum(row['request_count'] for row in attempts)}


def offline_verify(directory, source):
    receipt = json.loads((directory / 'completion.json').read_bytes())
    require(receipt['source_files_sha256'] == source[4] and receipt['runner_sha256'] == digest(Path(__file__).read_bytes()),
            'Offline source or runner changed')
    evidence = json.loads(read(directory / 'identity_evidence.json', receipt['files_sha256']['identity_evidence.json'], {}))
    crosswalk, status = assemble(source, evidence['gamma_identity_attempts'])
    require(evidence['by_event'] == status and packed(crosswalk) == read(directory / 'token_crosswalk.json',
            receipt['files_sha256']['token_crosswalk.json'], {}) and summary(crosswalk, status, evidence['gamma_identity_attempts'])
            == receipt['coverage'], 'Offline crosswalk reproduction differs')
    return receipt['coverage']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--collect', action='store_true')
    args = parser.parse_args()
    source = load_sources()
    if args.collect:
        args.output.mkdir(exist_ok=False)
        attempts = collect(source)
        crosswalk, status = assemble(source, attempts)
        coverage = summary(crosswalk, status, attempts)
        leaves = {'identity_evidence.json': packed({'by_event': status, 'gamma_identity_attempts': attempts}),
                  'token_crosswalk.json': packed(crosswalk)}
        receipt = {'state': 'exact_development_token_crosswalk_with_explicit_unknowns',
                   'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                   'runner_sha256': digest(Path(__file__).read_bytes()), 'coverage': coverage,
                   'source_files_sha256': source[4], 'files_sha256': {name: digest(raw) for name, raw in leaves.items()},
                   'official_gamma_source': DOCS, 'response_limit_bytes': CAP, 'automatic_retries': 0,
                   'raw_response_bodies_retained': 0, 'settlement_labels_read': 0, 'model_calls': 0,
                   'strategy_runs': 0, 'scoring_runs': 0, 'paid_api_calls': 0, 'brokerage_orders': 0,
                   'formal_input_admissions': 0,
                   'limits': ['Raw public responses were discarded after identity projection. Offline verification checks retained projections and archive bindings; it cannot re-read discarded upstream bytes.',
                              'Yes and No are token sides. This lookup does not establish settlement, historical information availability, executable quotes or fills, or benchmark eligibility.']}
        for name, raw in {**leaves, 'completion.json': packed(receipt)}.items():
            with (args.output / name).open('xb') as stream:
                stream.write(raw)
    print(json.dumps(offline_verify(args.output, source), sort_keys=True))


if __name__ == '__main__':
    main()
