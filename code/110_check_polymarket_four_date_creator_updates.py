import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUT = ROOT / 'polymarket_nov21_24_precutoff_creator_updates_20261126'
DAYS = tuple(f'2026-11-{day}' for day in range(21, 25))
SCRIPT109 = Path('/Users/lyc1z/Desktop/SW/109_check_polymarket_final_precutoff_creator_state.py')
SCRIPT106 = Path('/Users/lyc1z/Desktop/SW/106_check_polymarket_precutoff_updates_drpc.py')
SCRIPT103 = Path('/Users/lyc1z/Desktop/SW/103_check_polymarket_precutoff_creator_updates.py')
SCRIPT97 = Path('/Users/lyc1z/Desktop/SW/97_check_polymarket_condition_preparation_locator.py')
RECEIPT_PINS = {
    'polymarket_nov21_24_original_rule_clauses_20261126': '2b79d4848303ffb0d88e7dfda6a76dcd00fd2bcedcaae59f7b12c292d61c3e69',
    'polymarket_nov21_24_ctf_preparation_bindings_20261126': '9a36ff4565d307fb908f7bda6236b49abbfe9a64ff7a402a957a8e64f9d66866',
    'polymarket_nov21_24_shared_development_events_20261126': 'e372f7469afc9815a6cf284c2999a026107c07c99ce16e1cc3f6b0661eb1126d',
    'polymarket_final_precutoff_creator_state_20261126': '8e52d6209036380a4ed8775007caf7af0ac0186b655036752e1c248e1ccd640d',
    'polymarket_precutoff_creator_updates_20261126': '9b793a97c75ac3622fdfe32debaff0d9ffde30830b5df4d1e8bf53134aa21b05',
}
SCRIPT_PINS = {
    str(SCRIPT109): '22125a8d72bccf561759c17a269c0e8e8cb2b682ef7b1b64bd4c1e1fd13aa540',
    str(SCRIPT106): 'c1964646a03b53c054323578e4cd192970b3455f03a511889f290d57a2b6597e',
    str(SCRIPT103): 'b96ff24a0f099916b4ffd8422d146ac2d643fa4b2316c70ed110c015290ba226',
    str(SCRIPT97): 'd478f91ccab1dfd067eaede5c235803216c6973baebfd032bc4bc382ad990d2d',
}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(value):
    return sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def read_bound(folder, name, bindings):
    path = ROOT / folder
    receipt = (path / 'completion.json').read_bytes()
    require(digest(receipt) == RECEIPT_PINS[folder], 'Changed source completion')
    meta = json.loads(receipt)
    body = (path / name).read_bytes()
    require(digest(body) == meta['files_sha256'][name], 'Changed source artifact')
    bindings.update({str(path / 'completion.json'): digest(receipt), str(path / name): digest(body)})
    return json.loads(body)


def read_inputs():
    bindings = dict(SCRIPT_PINS)
    for path, expected in SCRIPT_PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed helper')
    clauses = read_bound('polymarket_nov21_24_original_rule_clauses_20261126', 'oracle_rule_clause_by_condition.json', bindings)
    prepared = read_bound('polymarket_nov21_24_ctf_preparation_bindings_20261126', 'condition_preparations.json', bindings)
    event_index = read_bound('polymarket_nov21_24_shared_development_events_20261126', 'event_index.json', bindings)
    coverage = read_bound('polymarket_nov21_24_shared_development_events_20261126', 'condition_coverage.json', bindings)
    anchor = read_bound('polymarket_final_precutoff_creator_state_20261126', 'final_boundary_lookup.json', bindings)
    source = read_bound('polymarket_precutoff_creator_updates_20261126', 'verified_contract_source.json', bindings)
    events = {row['event_date_et']: row for row in event_index['events']}
    preparation = {row['condition_id']: row for row in prepared}
    covered = {row['condition_id']: row for row in coverage}
    require(set(events) == set(DAYS) and len(clauses) == len(prepared) == len(coverage) == 44, 'Changed four-date cohort')
    require(len(preparation) == len(covered) == 44 and {row['condition_id'] for row in clauses} == preparation.keys() == covered.keys(), 'Nonmatching condition roster')
    require(len({row['question_id'] for row in clauses}) == 44, 'Question aliases in roster')
    require(source['runtimeMatch'] == 'exact_match' and source['proxyResolution']['isProxy'] is False, 'Unverified oracle implementation')
    identity = {}
    for clause in clauses:
        condition, day = clause['condition_id'], clause['event_date_et']
        row = preparation[condition]
        proof = row['verified_ctf_preparation']
        event = events[day]
        require(clause['status'] == 'exact_rule_fingerprint_match' and clause['question_id_recomputed'] and clause['initializer_suffix_matches_indexed_address'], 'Unauthenticated rule creator')
        require(row['status'] == 'verified_exact_preparation' and proof['ctf_preimage_verified'] and proof['outcome_slot_count'] == 2, 'Unauthenticated CTF condition')
        require(row['event_date_et'] == covered[condition]['event_date_et'] == day and covered[condition]['strike_usdt'] == clause['strike_usdt'] == row['strike_usdt'], 'Changed date or strike identity')
        require(proof['question_id'] == clause['question_id'] and proof['oracle'] == clause['oracle'] == anchor['oracle'], 'Changed oracle/question')
        require(clause['original_rule_creator_address'] == anchor['creator'] and source['address'].lower() == clause['oracle'], 'Unexpected creator/oracle implementation')
        require(proof['transaction_hash'] == clause['transaction_hash'] and proof['block_hash'] == clause['block_hash'] and proof['block_number'] == clause['block_number'], 'Preparation/initialization transaction mismatch')
        require(clause['cutoff_utc'] == event['decision_time_utc'] == f'{day}T11:00:00+00:00' and event['condition_count'] == 11, 'Changed decision clock')
        require(datetime.fromisoformat(clause['canonical_block_posted_utc']) < datetime.fromisoformat(clause['cutoff_utc']), 'Rule not posted before decision')
        identity[condition] = {'condition_id': condition, 'event_date_et': day, 'question_id': clause['question_id'],
                               'oracle': clause['oracle'], 'creator': clause['original_rule_creator_address'], 'cutoff_utc': clause['cutoff_utc']}
    require(dict(Counter(row['event_date_et'] for row in identity.values())) == {day: 11 for day in DAYS}, 'Unequal roster counts')
    match, = [row for row in identity.values() if row['question_id'] == anchor['question_id']]
    require(match['event_date_et'] == '2026-11-24' and anchor['state'] == 'complete_strictly_precutoff_creator_state_read'
            and anchor['historical_runtime_match'] and anchor['boundary_hashes_rechecked'], 'Unverified reuse anchor')
    return bindings, identity, events, anchor, source, match['condition_id']


def call_data(row):
    return '0x555c56fc' + row['question_id'][2:] + '0' * 24 + row['creator'][2:]


def check_outputs(identity, rows, dates, anchor, decoder, boundary):
    index = {row['condition_id']: row for row in rows}
    require(len(rows) == len(index) == 44 and index.keys() == identity.keys(), 'Output roster mismatch')
    date_index = {row['event_date_et']: row for row in dates}
    require(set(date_index) == set(DAYS), 'Missing date-state record')
    successes = 0
    for condition, row in index.items():
        for key, expected in identity[condition].items():
            require(row[key] == expected, 'Changed output identity')
        require(row['calldata'] == call_data(row), 'Getter not bound to exact creator')
        if row['state'] == 'verified_precutoff_creator_state':
            day = date_index[row['event_date_et']]
            cutoff = int(datetime.fromisoformat(row['cutoff_utc']).timestamp())
            before, after = boundary(day['consecutive_headers'], cutoff)
            require(before == day['last_strictly_precutoff_header'] and after == day['first_at_or_after_cutoff_header'], 'Boundary replay mismatch')
            require(row['block_number'] == int(before['number'], 16) and row['block_hash'] == before['hash'], 'Wrong state block')
            require(day['historical_runtime_match'] and day['boundary_hashes_rechecked'], 'Missing runtime/boundary proof')
            updates = decoder(row['raw_update_result'], cutoff, int(before['timestamp'], 16))
            require(row['updates'] == updates and row['update_count'] == len(updates), 'Update replay mismatch')
            if row['source'] == 'reused_109_anchor':
                require(row['question_id'] == anchor['question_id'] and row['raw_update_result'] == anchor['raw_update_result'], 'Wrong reused question')
            successes += 1
        else:
            require(row['state'] == 'unknown' and row['update_count'] is None and row['raw_update_result'] is None, 'Unknown read represented as absence')
    require(sum(row['source'] == 'reused_109_anchor' for row in rows) == 1, 'Anchor not reused exactly once')
    return successes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--capture-once', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    require(args.capture_once != args.verify_existing, 'Choose one mode')
    bindings, identity, events, anchor, source, anchor_condition = read_inputs()
    helper109, helper106, helper103, helper97 = [runpy.run_path(str(path)) for path in [SCRIPT109, SCRIPT106, SCRIPT103, SCRIPT97]]
    boundary = helper109['boundary']
    decode = helper103['decode_updates']
    fixtures = helper109['fixtures']() + helper103['fixtures']()
    runtime = bytes.fromhex(source['runtimeBytecode']['onchainBytecode'][2:])
    require(digest(runtime) == anchor['historical_runtime_sha256'], 'Anchor/source runtime mismatch')
    if args.verify_existing:
        receipt = json.loads((OUT / 'completion.json').read_bytes())
        require(receipt['runner_sha256'] == digest(Path(__file__).read_bytes()) and receipt['input_files_sha256'] == bindings, 'Changed final bindings')
        for name, expected in receipt['files_sha256'].items():
            require(digest((OUT / name).read_bytes()) == expected, 'Changed artifact')
        rows = json.loads((OUT / 'condition_creator_updates.json').read_bytes())
        dates = json.loads((OUT / 'date_boundary_checks.json').read_bytes())
        verified = check_outputs(identity, rows, dates, anchor, decode, boundary)
        require(receipt['verified_conditions'] == verified and receipt['unknown_conditions'] == 44 - verified, 'Summary mismatch')
        print(json.dumps({'verified': True, 'conditions': 44, 'verified_conditions': verified, 'unknown_conditions': 44 - verified}))
        return
    require(not OUT.exists(), 'Do not repeat the four-date query')
    OUT.mkdir()
    rows = {condition: {**row, 'calldata': call_data(row), 'state': 'unknown', 'source': 'not_queried',
                        'update_count': None, 'updates': [], 'raw_update_result': None} for condition, row in identity.items()}
    anchor_header = anchor['last_strictly_precutoff_header']
    rows[anchor_condition].update({'state': 'verified_precutoff_creator_state', 'source': 'reused_109_anchor',
                                  'block_number': int(anchor_header['number'], 16), 'block_hash': anchor_header['hash'],
                                  'raw_update_result': anchor['raw_update_result'], 'updates': anchor['updates'], 'update_count': anchor['update_count']})
    dates = []
    unavailable = False
    for day in DAYS:
        cutoff = int(datetime.fromisoformat(events[day]['decision_time_utc']).timestamp())
        targets = sorted((row for row in rows.values() if row['event_date_et'] == day and row['condition_id'] != anchor_condition), key=lambda row: row['condition_id'])
        report = {'event_date_et': day, 'cutoff_utc': events[day]['decision_time_utc'], 'network_attempts': [],
                  'state': 'unknown', 'historical_runtime_match': False, 'boundary_hashes_rechecked': False,
                  'fresh_getter_calls': 0, 'reused_conditions': int(day == '2026-11-24')}
        dates.append(report)
        if day == '2026-11-24':
            report.update({key: anchor[key] for key in ['consecutive_headers', 'last_strictly_precutoff_header',
                           'first_at_or_after_cutoff_header', 'historical_runtime_match', 'historical_runtime_sha256', 'boundary_hashes_rechecked']})
            report['boundary_source'] = 'reused_109_exact_boundary_and_runtime'
        if unavailable:
            report['stop_reason'] = 'Earlier provider failure; no repeated probing of unavailable source'
            continue
        try:
            if day != '2026-11-24':
                lookup = helper97['request']('https://coins.llama.fi/block/polygon/' + str(cutoff - 1), None, report['network_attempts'])
                require(set(lookup) == {'height', 'timestamp'} and abs(int(lookup['timestamp']) - (cutoff - 1)) <= 2, 'Timestamp lookup outside immediate boundary')
                report['timestamp_lookup'] = lookup
                center = int(lookup['height'])
                numbers = list(range(center - 2, center + 3))
                calls = [{'jsonrpc': '2.0', 'id': 0, 'method': 'eth_chainId', 'params': []}]
                calls += [{'jsonrpc': '2.0', 'id': i + 1, 'method': 'eth_getBlockByNumber', 'params': [hex(number), False]} for i, number in enumerate(numbers)]
                header_result = helper106['request'](calls, report['network_attempts'])
                require(set(header_result) == set(range(6)) and int(header_result[0], 16) == 137, 'Unexpected chain or header IDs')
                headers = [{key: header_result[i][key] for key in ['number', 'hash', 'timestamp', 'parentHash']} for i in range(1, 6)]
                require([int(row['number'], 16) for row in headers] == numbers, 'Wrong immediate header interval')
                require(all(abs(int(row['timestamp'], 16) - cutoff) <= 10 for row in headers), 'Header window exceeds narrow cutoff neighborhood')
                before, after = boundary(headers, cutoff)
                report.update({'consecutive_headers': headers, 'last_strictly_precutoff_header': before,
                               'first_at_or_after_cutoff_header': after, 'boundary_source': 'new_exact_consecutive_header_projection'})
            before, after = report['last_strictly_precutoff_header'], report['first_at_or_after_cutoff_header']
            calls = [{'jsonrpc': '2.0', 'id': 0, 'method': 'eth_getCode', 'params': [targets[0]['oracle'], before['number']]}]
            calls += [{'jsonrpc': '2.0', 'id': i + 1, 'method': 'eth_call', 'params': [{'to': row['oracle'], 'data': row['calldata']}, before['number']]} for i, row in enumerate(targets)]
            calls += [{'jsonrpc': '2.0', 'id': 100, 'method': 'eth_getBlockByNumber', 'params': [before['number'], False]},
                      {'jsonrpc': '2.0', 'id': 101, 'method': 'eth_getBlockByNumber', 'params': [after['number'], False]}]
            report['fresh_getter_calls'] = len(targets)
            response = helper106['request'](calls, report['network_attempts'])
            require(set(response) == {0, 100, 101} | set(range(1, len(targets) + 1)), 'Incomplete exact getter batch')
            returned_runtime = bytes.fromhex(response[0][2:])
            require(returned_runtime == runtime, 'Historical oracle runtime differs from verified source')
            require({key: response[100][key] for key in before} == before and {key: response[101][key] for key in after} == after, 'Boundary hashes changed during exact views')
            decoded = [decode(response[i + 1], cutoff, int(before['timestamp'], 16)) for i in range(len(targets))]
            for i, row in enumerate(targets):
                row.update({'state': 'verified_precutoff_creator_state', 'source': 'fresh_exact_drpc_historical_view',
                            'block_number': int(before['number'], 16), 'block_hash': before['hash'],
                            'raw_update_result': response[i + 1], 'updates': decoded[i], 'update_count': len(decoded[i])})
            report.update({'state': 'complete_precutoff_date_projection', 'historical_runtime_match': True,
                           'historical_runtime_sha256': digest(returned_runtime), 'boundary_hashes_rechecked': True,
                           'fresh_verified_conditions': len(targets), 'updates_found': sum(len(value) for value in decoded)})
        except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            report['state'] = 'unknown_after_bounded_attempt'
            report['stop_reason'] = str(error)
            unavailable = True
        print(json.dumps({'date': day, 'state': report['state'], 'fresh_verified_conditions': report.get('fresh_verified_conditions', 0)}))
    ordered = sorted(rows.values(), key=lambda row: (row['event_date_et'], row['condition_id']))
    verified = check_outputs(identity, ordered, dates, anchor, decode, boundary)
    (OUT / 'condition_creator_updates.json').write_bytes(canonical(ordered) + b'\n')
    (OUT / 'date_boundary_checks.json').write_bytes(canonical(dates) + b'\n')
    receipt = {'state': 'completed' if verified == 44 else 'partial_unknown_retained', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__).read_bytes()),
               'input_files_sha256': bindings,
               'files_sha256': {name: digest((OUT / name).read_bytes()) for name in ['condition_creator_updates.json', 'date_boundary_checks.json']},
               'dates': list(DAYS), 'conditions': 44, 'verified_conditions': verified, 'unknown_conditions': 44 - verified,
               'fresh_getter_calls': sum(row['fresh_getter_calls'] for row in dates), 'reused_exact_condition_reads': 1,
               'verified_empty_conditions': sum(row['state'] == 'verified_precutoff_creator_state' and row['update_count'] == 0 for row in ordered),
               'verified_conditions_with_updates': sum(row['state'] == 'verified_precutoff_creator_state' and row['update_count'] > 0 for row in ordered),
               'artificial_checks': fixtures, 'network_transport_attempts': sum(len(row['network_attempts']) for row in dates),
               'scope': '44 previously authorized development conditions only; exact creator-authored bulletin-board state at each final strictly-precutoff block',
               'limits': ['An empty creator bulletin board does not determine the intended 11:59 versus 12:00 candle key.',
                          'Historical on-chain publication does not prove historical receipt by a strategy.',
                          'The hashes and state checks rely on the responding chain provider; no local state proof was verified.',
                          'No outcome, proposal, candle price, trading action, order, model execution or return was queried.']}
    (OUT / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(json.dumps({'state': receipt['state'], 'verified_conditions': verified, 'unknown_conditions': 44 - verified,
                      'fresh_getter_calls': receipt['fresh_getter_calls'], 'empty_conditions': receipt['verified_empty_conditions']}))


if __name__ == '__main__':
    main()
