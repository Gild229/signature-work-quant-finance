import argparse
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import time


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
PREVIOUS = ROOT / 'polymarket_nov21_24_precutoff_creator_updates_20261126'
OUT = ROOT / 'polymarket_nov21_24_precutoff_creator_updates_recovery_20261126'
SCRIPT110 = Path('/Users/lyc1z/Desktop/SW/110_check_polymarket_four_date_creator_updates.py')
SCRIPT109 = Path('/Users/lyc1z/Desktop/SW/109_check_polymarket_final_precutoff_creator_state.py')
SCRIPT103 = Path('/Users/lyc1z/Desktop/SW/103_check_polymarket_precutoff_creator_updates.py')
SCRIPT97 = Path('/Users/lyc1z/Desktop/SW/97_check_polymarket_condition_preparation_locator.py')
RPC = 'https://polygon.drpc.org'
PINS = {
    str(PREVIOUS / 'completion.json'): '7a5439cd55a281e146ae9fb7fc8e51ef488660dd153604e26cd058fe61548eae',
    str(PREVIOUS / 'condition_creator_updates.json'): 'e72aeee98b5f3d9e69c49418f83492cc465b274a0071d6a03f8e0a80718dafa1',
    str(PREVIOUS / 'date_boundary_checks.json'): '11cf92767846f9a107f702eb3183584e3ca465b7327c9ef35b1c81e76acbdca2',
    str(SCRIPT110): 'b82ef9cfafdbe674821e15fe83247dfc9367d7b2bd020438d8c5b5e66963fdaa',
}
LAST_FINISH = 0.0


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(value):
    return sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def request(payload, attempts):
    global LAST_FINISH
    require(isinstance(payload, list) and 1 <= len(payload) <= 3, 'Public RPC batches must contain at most three items')
    require(len({item['id'] for item in payload}) == len(payload), 'Duplicate request IDs')
    require(all(item['method'] in {'eth_chainId', 'eth_getBlockByNumber', 'eth_getCode', 'eth_call'} for item in payload), 'Unexpected RPC method')
    time.sleep(max(0, 0.25 - (time.monotonic() - LAST_FINISH)))
    entry = {'url': RPC, 'request_json': payload, 'started_at_utc': datetime.now(UTC).isoformat(),
             'retry_count': 0, 'individual_requests': len(payload), 'minimum_delay_after_previous_rpc_seconds': 0.25}
    attempts.append(entry)
    try:
        result = subprocess.run(['curl', '--silent', '--show-error', '--max-time', '25', '--max-filesize', '1048576',
                                 '--write-out', '\n%{http_code}', '--header', 'content-type: application/json', '--data-binary', '@-', RPC],
                                input=canonical(payload), capture_output=True, timeout=30)
    finally:
        LAST_FINISH = time.monotonic()
    body, _, status = result.stdout.rpartition(b'\n')
    entry.update({'finished_at_utc': datetime.now(UTC).isoformat(), 'curl_exit_code': result.returncode,
                  'http_status': status.decode(errors='replace'), 'response_bytes': len(body), 'response_sha256': digest(body),
                  'stderr': result.stderr.decode(errors='replace')[:1000]})
    try:
        values = json.loads(body)
    except ValueError:
        entry['non_json_error_excerpt'] = body.decode(errors='replace')[:500]
        raise ValueError('Provider returned non-JSON; stop without retry')
    entries = values if isinstance(values, list) else [values]
    errors = [{'id': item.get('id'), 'error': item['error']} for item in entries if isinstance(item, dict) and 'error' in item]
    if errors:
        entry['structured_rpc_errors'] = errors
    require(result.returncode == 0 and status == b'200', 'Shape-corrected HTTP request unavailable; stop without retry')
    require(not errors, 'Shape-corrected historical RPC unavailable; stop without retry')
    require(isinstance(values, list) and len(values) == len(payload), 'Incomplete bounded response')
    require({item['id'] for item in values} == {item['id'] for item in payload}, 'Unexpected response IDs')
    return {item['id']: item['result'] for item in values}


def header_call(number, index):
    return {'jsonrpc': '2.0', 'id': index, 'method': 'eth_getBlockByNumber', 'params': [hex(number), False]}


def project_header(value):
    require(isinstance(value, dict), 'Historical header unavailable')
    return {key: value[key] for key in ['number', 'hash', 'timestamp', 'parentHash']}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--capture-once', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    require(args.capture_once != args.verify_existing, 'Choose one mode')
    for path, expected in PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed recovery input')
    helper110 = runpy.run_path(str(SCRIPT110))
    bindings, identity, events, anchor, source, anchor_condition = helper110['read_inputs']()
    bindings.update(PINS)
    helper109, helper103, helper97 = [runpy.run_path(str(path)) for path in [SCRIPT109, SCRIPT103, SCRIPT97]]
    boundary = helper109['boundary']
    decode = helper103['decode_updates']
    tests = helper109['fixtures']() + helper103['fixtures']()
    previous_rows = json.loads((PREVIOUS / 'condition_creator_updates.json').read_bytes())
    previous_dates = json.loads((PREVIOUS / 'date_boundary_checks.json').read_bytes())
    helper110['check_outputs'](identity, previous_rows, previous_dates, anchor, decode, boundary)
    previous_verified = {row['condition_id'] for row in previous_rows if row['state'] == 'verified_precutoff_creator_state'}
    require(previous_verified == {anchor_condition} and len(previous_rows) == 44, 'Recovery must preserve the one already verified condition')
    runtime = bytes.fromhex(source['runtimeBytecode']['onchainBytecode'][2:])
    require(digest(runtime) == anchor['historical_runtime_sha256'], 'Unexpected verified implementation')
    if args.verify_existing:
        receipt = json.loads((OUT / 'completion.json').read_bytes())
        require(receipt['runner_sha256'] == digest(Path(__file__).read_bytes()) and receipt['input_files_sha256'] == bindings, 'Changed receipt/source bindings')
        for name, expected in receipt['files_sha256'].items():
            require(digest((OUT / name).read_bytes()) == expected, 'Changed recovery artifact')
        rows = json.loads((OUT / 'condition_creator_updates.json').read_bytes())
        dates = json.loads((OUT / 'date_boundary_checks.json').read_bytes())
        count = helper110['check_outputs'](identity, rows, dates, anchor, decode, boundary)
        call_keys = []
        for day in dates:
            for attempt in day['network_attempts']:
                payload = attempt['request_json']
                if payload is None:
                    continue
                require(attempt['url'] == RPC and isinstance(payload, list) and 1 <= len(payload) <= 3 and attempt['retry_count'] == 0, 'Unsupported batch/retry in receipt')
                for item in payload:
                    if item['method'] == 'eth_call':
                        call_keys.append(item['params'][0]['data'])
        require(len(call_keys) == len(set(call_keys)) and anchor['calldata'] not in call_keys, 'Repeated exact getter or reused anchor queried')
        require(receipt['verified_conditions'] == count and receipt['fresh_getter_calls'] == len(call_keys), 'Recovery summary mismatch')
        print(json.dumps({'verified': True, 'verified_conditions': count, 'unknown_conditions': 44 - count, 'fresh_getter_calls': len(call_keys)}))
        return
    require(not OUT.exists(), 'Do not repeat shape-corrected recovery')
    OUT.mkdir()
    rows = {row['condition_id']: row for row in previous_rows}
    dates = []
    sent_getters = set()
    unavailable = False
    prior_date_index = {row['event_date_et']: row for row in previous_dates}
    for day in helper110['DAYS']:
        prior_date = prior_date_index[day]
        cutoff = int(datetime.fromisoformat(events[day]['decision_time_utc']).timestamp())
        report = {'event_date_et': day, 'cutoff_utc': events[day]['decision_time_utc'], 'network_attempts': [],
                  'state': 'unknown', 'historical_runtime_match': False, 'boundary_hashes_rechecked': False,
                  'shape_corrected_getter_calls': 0, 'fresh_verified_conditions': 0,
                  'prior_date_record_sha256': digest(canonical(prior_date))}
        dates.append(report)
        if 'consecutive_headers' in prior_date:
            before, after = boundary(prior_date['consecutive_headers'], cutoff)
            require(before == prior_date['last_strictly_precutoff_header'] and after == prior_date['first_at_or_after_cutoff_header'], 'Inherited boundary invalid')
            report.update({'consecutive_headers': prior_date['consecutive_headers'], 'last_strictly_precutoff_header': before,
                           'first_at_or_after_cutoff_header': after, 'boundary_source': 'reused_bound_110_or_109_headers'})
            if day == '2026-11-24':
                report.update({'historical_runtime_match': True, 'historical_runtime_sha256': anchor['historical_runtime_sha256'], 'boundary_hashes_rechecked': True})
        if unavailable:
            report['stop_reason'] = 'Earlier shape-corrected provider failure; no further requests'
            continue
        try:
            if 'consecutive_headers' not in report:
                require(day in {'2026-11-22', '2026-11-23'}, 'Only the two previously unqueried boundaries may be initialized')
                lookup = helper97['request']('https://coins.llama.fi/block/polygon/' + str(cutoff - 1), None, report['network_attempts'])
                require(set(lookup) == {'height', 'timestamp'} and abs(int(lookup['timestamp']) - (cutoff - 1)) <= 2, 'Timestamp outside narrow boundary')
                report['timestamp_lookup'] = lookup
                center = int(lookup['height'])
                numbers = list(range(center - 2, center + 3))
                headers = []
                for offset in range(0, len(numbers), 3):
                    group = numbers[offset:offset + 3]
                    response = request([header_call(number, i + 1) for i, number in enumerate(group)], report['network_attempts'])
                    headers += [project_header(response[i + 1]) for i in range(len(group))]
                require([int(row['number'], 16) for row in headers] == numbers and all(abs(int(row['timestamp'], 16) - cutoff) <= 10 for row in headers), 'Invalid bounded header interval')
                before, after = boundary(headers, cutoff)
                report.update({'consecutive_headers': headers, 'last_strictly_precutoff_header': before,
                               'first_at_or_after_cutoff_header': after, 'boundary_source': 'new_previously_unqueried_date_boundary'})
            before, after = report['last_strictly_precutoff_header'], report['first_at_or_after_cutoff_header']
            response = request([{'jsonrpc': '2.0', 'id': 1, 'method': 'eth_chainId', 'params': []},
                                header_call(int(before['number'], 16), 2), header_call(int(after['number'], 16), 3)], report['network_attempts'])
            require(int(response[1], 16) == 137 and project_header(response[2]) == before and project_header(response[3]) == after, 'Canonical boundary changed')
            code_reply = request([{'jsonrpc': '2.0', 'id': 1, 'method': 'eth_getCode', 'params': [anchor['oracle'], before['number']]}], report['network_attempts'])
            actual_runtime = bytes.fromhex(code_reply[1][2:])
            require(actual_runtime == runtime, 'Historical runtime differs from exact source')
            report.update({'historical_runtime_match': True, 'historical_runtime_sha256': digest(actual_runtime), 'boundary_hashes_rechecked': True})
            targets = sorted((row for row in rows.values() if row['event_date_et'] == day and row['state'] == 'unknown'), key=lambda row: row['condition_id'])
            for offset in range(0, len(targets), 3):
                group = targets[offset:offset + 3]
                calls = []
                for i, row in enumerate(group):
                    require(row['calldata'] not in sent_getters and row['condition_id'] not in previous_verified, 'Exact getter already verified or attempted')
                    sent_getters.add(row['calldata'])
                    calls.append({'jsonrpc': '2.0', 'id': i + 1, 'method': 'eth_call',
                                  'params': [{'to': row['oracle'], 'data': row['calldata']}, before['number']]})
                report['shape_corrected_getter_calls'] += len(group)
                values = request(calls, report['network_attempts'])
                decoded = [decode(values[i + 1], cutoff, int(before['timestamp'], 16)) for i in range(len(group))]
                checked = request([header_call(int(before['number'], 16), 1), header_call(int(after['number'], 16), 2)], report['network_attempts'])
                require(project_header(checked[1]) == before and project_header(checked[2]) == after, 'Boundary changed while reading exact creator state')
                for i, row in enumerate(group):
                    row.update({'state': 'verified_precutoff_creator_state', 'source': 'shape_corrected_exact_drpc_historical_view',
                                'block_number': int(before['number'], 16), 'block_hash': before['hash'],
                                'raw_update_result': values[i + 1], 'updates': decoded[i], 'update_count': len(decoded[i])})
                report['fresh_verified_conditions'] += len(group)
            report['state'] = 'complete_precutoff_date_projection'
        except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            report['state'] = 'partial_or_unknown_after_shape_corrected_attempt'
            report['stop_reason'] = str(error)
            unavailable = True
        print(json.dumps({'date': day, 'state': report['state'], 'fresh_verified_conditions': report['fresh_verified_conditions']}))
    ordered = sorted(rows.values(), key=lambda row: (row['event_date_et'], row['condition_id']))
    verified = helper110['check_outputs'](identity, ordered, dates, anchor, decode, boundary)
    (OUT / 'condition_creator_updates.json').write_bytes(canonical(ordered) + b'\n')
    (OUT / 'date_boundary_checks.json').write_bytes(canonical(dates) + b'\n')
    per_date = {day: dict(Counter(row['state'] for row in ordered if row['event_date_et'] == day)) for day in helper110['DAYS']}
    receipt = {'state': 'completed' if verified == 44 else 'partial_unknown_retained', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__).read_bytes()),
               'input_files_sha256': bindings,
               'files_sha256': {name: digest((OUT / name).read_bytes()) for name in ['condition_creator_updates.json', 'date_boundary_checks.json']},
               'conditions': 44, 'verified_conditions': verified, 'unknown_conditions': 44 - verified,
               'fresh_getter_calls': len(sent_getters), 'reused_exact_condition_reads': 1, 'per_date_states': per_date,
               'verified_empty_conditions': sum(row['state'] == 'verified_precutoff_creator_state' and row['update_count'] == 0 for row in ordered),
               'verified_conditions_with_updates': sum(row['state'] == 'verified_precutoff_creator_state' and row['update_count'] > 0 for row in ordered),
               'network_transport_attempts': sum(len(day['network_attempts']) for day in dates),
               'max_rpc_batch_items': 3, 'minimum_delay_after_previous_rpc_seconds': 0.25,
               'documented_rate_limit_source': 'https://drpc.org/docs/howitworks/ratelimiting',
               'artificial_checks': tests,
               'limits': ['Only the exact known 44 development conditions and their original creator keys are covered.',
                          'Shape correction is distinct from retrying a valid unavailable request; no corrected getter is repeated.',
                          'Unknown views remain unknown; empty author boards do not select the settlement candle.',
                          'Provider header/runtime checks do not constitute local cryptographic state verification.',
                          'No outcomes, later creator state, candle prices, orders, strategies, models or returns are queried.']}
    (OUT / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(json.dumps({'state': receipt['state'], 'verified_conditions': verified, 'unknown_conditions': 44 - verified,
                      'fresh_getter_calls': len(sent_getters), 'empty_conditions': receipt['verified_empty_conditions']}))


if __name__ == '__main__':
    main()
