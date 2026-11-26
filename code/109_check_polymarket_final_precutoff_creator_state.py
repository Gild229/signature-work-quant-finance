import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
PREVIOUS = ROOT / 'polymarket_precutoff_creator_updates_drpc_20261126'
OUT = ROOT / 'polymarket_final_precutoff_creator_state_20261126'
SCRIPT106 = Path('/Users/lyc1z/Desktop/SW/106_check_polymarket_precutoff_updates_drpc.py')
SCRIPT103 = Path('/Users/lyc1z/Desktop/SW/103_check_polymarket_precutoff_creator_updates.py')
PINS = {
    str(PREVIOUS / 'completion.json'): 'a80b20ed3bab614227cc22d99a6e8926d1c179fadacef0202c18bbaef877c39a',
    str(PREVIOUS / 'historical_getter_lookup.json'): 'd5a4f5537aaba4206ded9d09f817c07712d252d2b0ff098a26e4e3e44708a6bc',
    str(SCRIPT106): 'c1964646a03b53c054323578e4cd192970b3455f03a511889f290d57a2b6597e',
    str(SCRIPT103): 'b96ff24a0f099916b4ffd8422d146ac2d643fa4b2316c70ed110c015290ba226',
}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(value):
    return sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def boundary(headers, cutoff):
    for prior, following in zip(headers, headers[1:]):
        require(int(following['number'], 16) == int(prior['number'], 16) + 1, 'Nonconsecutive boundary blocks')
        require(following['parentHash'] == prior['hash'], 'Boundary parent link mismatch')
        require(int(following['timestamp'], 16) >= int(prior['timestamp'], 16), 'Nonmonotone boundary timestamps')
    indices = [index for index, row in enumerate(headers) if int(row['timestamp'], 16) >= cutoff]
    require(indices and indices[0] > 0, 'Bounded headers do not straddle cutoff')
    first = indices[0]
    require(all(int(row['timestamp'], 16) < cutoff for row in headers[:first]), 'Unverified earlier boundary')
    return headers[first - 1], headers[first]


def fixtures():
    rows = [{'number': hex(i), 'hash': str(i), 'parentHash': str(i - 1), 'timestamp': hex(t)} for i, t in enumerate([98, 99, 100, 101])]
    before, after = boundary(rows, 100)
    require(int(before['timestamp'], 16) == 99 and int(after['timestamp'], 16) == 100, 'Cutoff equality accepted')
    duplicated = [{**row, 'timestamp': hex(t)} for row, t in zip(rows, [98, 99, 99, 101])]
    require(boundary(duplicated, 100)[0]['number'] == '0x2', 'Repeated timestamp mishandled')
    malformed = [{**row} for row in rows]
    malformed[2]['parentHash'] = 'bad'
    for value in [rows[:2], malformed, [{**row, 'timestamp': hex(t)} for row, t in zip(rows, [98, 99, 97, 101])]]:
        try:
            boundary(value, 100)
        except ValueError:
            continue
        raise ValueError('Invalid boundary accepted')
    return ['cutoff_equality_excluded', 'same_second_successors', 'unbracketed_rejected', 'parent_mismatch_rejected', 'nonmonotone_time_rejected']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--capture-once', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    require(args.capture_once != args.verify_existing, 'Choose exactly one mode')
    for path, expected in PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed bound input')
    prior = json.loads((PREVIOUS / 'historical_getter_lookup.json').read_bytes())
    helper = runpy.run_path(str(SCRIPT106))
    decoder = runpy.run_path(str(SCRIPT103))
    for path, expected in helper['PINS'].items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed upstream source')
    tests = fixtures() + decoder['fixtures']()
    oracle, question, creator, calldata, cutoff = [prior[key] for key in ['oracle', 'question_id', 'creator', 'calldata', 'cutoff_unix']]
    require(prior['historical_runtime_match'] and prior['state_block_hash_rechecked'], 'Prior runtime/state not verified')
    require(int(prior['state_block_header']['number'], 16) == 97875019 and int(prior['next_block_header']['number'], 16) == 97875020, 'Unexpected immediate boundary')
    require(int(prior['next_block_header']['timestamp'], 16) == cutoff - 1, 'Expected final-second gap')
    if args.verify_existing:
        receipt = json.loads((OUT / 'completion.json').read_bytes())
        require(receipt['runner_sha256'] == digest(Path(__file__).read_bytes()) and receipt['input_files_sha256'] == PINS, 'Changed receipt bindings')
        for name, expected in receipt['files_sha256'].items():
            require(digest((OUT / name).read_bytes()) == expected, 'Changed artifact')
        report = json.loads((OUT / 'final_boundary_lookup.json').read_bytes())
        require(report['calldata'] == calldata and report['cutoff_unix'] == cutoff, 'Changed exact question read')
        require(len(report['network_attempts']) <= 2 and all(x['retry_count'] == 0 for x in report['network_attempts']), 'Unexpected request budget')
        if report['raw_update_result'] is not None:
            before, after = boundary(report['consecutive_headers'], cutoff)
            require(before == report['last_strictly_precutoff_header'] and after == report['first_at_or_after_cutoff_header'], 'Boundary replay changed')
            require(decoder['decode_updates'](report['raw_update_result'], cutoff, int(before['timestamp'], 16)) == report['updates'], 'Decoded updates changed')
        print(json.dumps({'verified': True, 'state': report['state'], 'update_count': report['update_count'], 'artificial_checks': len(tests)}))
        return
    require(not OUT.exists(), 'Never repeat final-boundary capture')
    OUT.mkdir()
    report = {'state': 'started', 'oracle': oracle, 'question_id': question, 'creator': creator, 'calldata': calldata,
              'cutoff_unix': cutoff, 'network_attempts': [], 'consecutive_headers': [], 'raw_update_result': None,
              'update_count': None, 'updates': [], 'historical_runtime_match': False,
              'limits': ['This closes only the final-second gap for one exact authenticated question/creator pair.',
                         'The call is pinned by block number with canonical-header hash rechecks; no local state proof was verified.',
                         'Empty creator updates do not select an operational candle or prove absence of clarifications through other authorized mechanisms.',
                         'No outcome, proposal, price, trade, latest-state call, model run or order was queried.']}
    batch = [{'jsonrpc': '2.0', 'id': i + 1, 'method': 'eth_getBlockByNumber', 'params': [hex(number), False]} for i, number in enumerate(range(97875020, 97875023))]
    try:
        results = helper['request'](batch, report['network_attempts'])
        require(set(results) == {1, 2, 3}, 'Incomplete immediate boundary headers')
        headers = [{key: results[i][key] for key in ['number', 'hash', 'timestamp', 'parentHash']} for i in [1, 2, 3]]
        require(headers[0] == prior['next_block_header'], 'Immediate successor changed')
        report['consecutive_headers'] = [prior['state_block_header']] + headers
        before, after = boundary(report['consecutive_headers'], cutoff)
        require(97875020 <= int(before['number'], 16) <= 97875021, 'Candidate outside immediate final-second window')
        report.update({'last_strictly_precutoff_header': before, 'first_at_or_after_cutoff_header': after})
        second = [{'jsonrpc': '2.0', 'id': 4, 'method': 'eth_getCode', 'params': [oracle, before['number']]},
                  {'jsonrpc': '2.0', 'id': 5, 'method': 'eth_call', 'params': [{'to': oracle, 'data': calldata}, before['number']]},
                  {'jsonrpc': '2.0', 'id': 6, 'method': 'eth_getBlockByNumber', 'params': [before['number'], False]},
                  {'jsonrpc': '2.0', 'id': 7, 'method': 'eth_getBlockByNumber', 'params': [after['number'], False]}]
        response = helper['request'](second, report['network_attempts'])
        require(set(response) == {4, 5, 6, 7}, 'Incomplete final-state proof batch')
        runtime = bytes.fromhex(response[4][2:])
        require(digest(runtime) == prior['historical_runtime_sha256'] and len(runtime) == prior['historical_runtime_bytes'], 'Final-state runtime changed')
        require({key: response[6][key] for key in before} == before and {key: response[7][key] for key in after} == after, 'Boundary hashes changed during read')
        updates = decoder['decode_updates'](response[5], cutoff, int(before['timestamp'], 16))
        report.update({'state': 'complete_strictly_precutoff_creator_state_read', 'historical_runtime_match': True,
                       'historical_runtime_sha256': digest(runtime), 'boundary_hashes_rechecked': True,
                       'raw_update_result': response[5], 'update_count': len(updates), 'updates': updates})
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        report['state'] = 'final_precutoff_creator_state_unknown'
        report['stop_reason'] = str(error)
    report['finished_at_utc'] = datetime.now(UTC).isoformat()
    (OUT / 'final_boundary_lookup.json').write_bytes(canonical(report) + b'\n')
    receipt = {'state': report['state'], 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__).read_bytes()),
               'input_files_sha256': PINS, 'files_sha256': {'final_boundary_lookup.json': digest((OUT / 'final_boundary_lookup.json').read_bytes())},
               'artificial_checks': tests, 'update_count': report['update_count'], 'transport_attempts': len(report['network_attempts']),
               'scope': 'the exact final strictly-precutoff creator update state after the 106 final-second gap'}
    (OUT / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(json.dumps({'state': report['state'], 'update_count': report['update_count'], 'stop_reason': report.get('stop_reason')}))


if __name__ == '__main__':
    main()
