import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
PRIOR = ROOT / 'polymarket_condition_preparation_alternative_20261126'
OUT = ROOT / 'polymarket_precutoff_creator_updates_20261126'
SCRIPT98 = Path('/Users/lyc1z/Desktop/SW/98_check_polymarket_condition_preparation_alternative.py')
SCRIPT97 = Path('/Users/lyc1z/Desktop/SW/97_check_polymarket_condition_preparation_locator.py')
CUTOFF = int(datetime(2026, 11, 24, 11, tzinfo=UTC).timestamp())
MECHANISM = '0xa14f01b115c4913624fc3f508f960f4dea252758e73c28f5f07f8e19d7bca066'
PINS = {
    str(PRIOR / 'completion.json'): '4a08d6f5bd06e4f0068f0e786523cff3f5aeee9dab2dc2e9285f6e673cc764b6',
    str(PRIOR / 'alternative_lookup.json'): '62b3e20e2f034002e4235dae78875abc2b6a34abf576b92509f63a0dd4ab7c90',
    str(SCRIPT98): 'd2c33c18688afe0eac4902e840f2bceb0a26d1050f49ee7a600af19efc102be8',
    str(SCRIPT97): 'd478f91ccab1dfd067eaede5c235803216c6973baebfd032bc4bc382ad990d2d',
    str(OUT / 'source_lookup_receipt.json'): '6139fc014bfae92acc83d4ea3c389c505e27a295bf64414e3454cc131ec28ed6',
    str(OUT / 'verified_contract_source.json'): '040e1f79926dc8a85dddd7d3ebf8b4bc1779d7cc056518519c53f2f5c63de1fa',
}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def decode_updates(value, cutoff, state_time):
    payload = bytes.fromhex(value.removeprefix('0x'))
    def word(offset):
        require(offset >= 0 and offset % 32 == 0 and offset + 32 <= len(payload), 'Invalid ABI word')
        return int.from_bytes(payload[offset:offset + 32], 'big')
    require(len(payload) >= 64 and len(payload) % 32 == 0 and word(0) == 32, 'Invalid ABI array')
    count = word(32)
    require(count <= 100 and 64 + count * 32 <= len(payload), 'Unbounded or truncated update array')
    rows = []
    for index in range(count):
        offset = word(64 + index * 32)
        require(offset >= count * 32, 'Tuple offset overlaps array heads')
        start = 64 + offset
        timestamp = word(start)
        require(0 < timestamp <= state_time < cutoff, 'Update timestamp is not strictly pre-cutoff')
        require(word(start + 32) == 64, 'Unexpected tuple layout')
        length = word(start + 64)
        require(length <= 65536 and start + 96 + length <= len(payload), 'Unbounded or truncated update bytes')
        content = payload[start + 96:start + 96 + length]
        rows.append({'posting_timestamp': timestamp, 'posting_time_utc': datetime.fromtimestamp(timestamp, UTC).isoformat(),
                     'content_sha256': digest(content), 'content_bytes': length, 'text': content.decode('utf-8')})
    require([row['posting_timestamp'] for row in rows] == sorted(row['posting_timestamp'] for row in rows), 'Nonchronological updates')
    return rows


def fixtures():
    def word(value):
        return value.to_bytes(32, 'big')
    empty = '0x' + (word(32) + word(0)).hex()
    one = '0x' + (word(32) + word(1) + word(32) + word(10) + word(64) + word(3) + b'abc' + bytes(29)).hex()
    require(decode_updates(empty, 20, 19) == [], 'Empty update decoding failed')
    result = decode_updates(one, 20, 19)
    require(len(result) == 1 and result[0]['text'] == 'abc' and result[0]['posting_timestamp'] == 10, 'Tuple decoding failed')
    for value, cutoff, state in [(one, 10, 9), (one, 20, 8), ('0x' + word(32).hex(), 20, 19)]:
        try:
            decode_updates(value, cutoff, state)
        except ValueError:
            continue
        raise ValueError('Malformed or future update accepted')
    return ['empty_array', 'single_dynamic_tuple', 'cutoff_equality_rejected', 'future_to_state_rejected', 'truncated_array_rejected']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--capture-once', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    require(args.capture_once != args.verify_existing, 'Choose exactly one mode')
    for path, expected in PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed bound input: ' + path)
    helper98 = runpy.run_path(str(SCRIPT98))
    helper97 = runpy.run_path(str(SCRIPT97))
    crypto = runpy.run_path(str(helper97['HELPER']))
    tests = fixtures() + crypto['fixture_checks']()
    source = json.loads((OUT / 'verified_contract_source.json').read_bytes())
    prior = json.loads((PRIOR / 'alternative_lookup.json').read_bytes())
    identity, = prior['initialization_metadata']
    oracle, question, owner = [identity[key] for key in ['oracle', 'question_id', 'creator']]
    require(source['address'].lower() == oracle and str(source['chainId']) == '137', 'Source identity mismatch')
    require(source['runtimeMatch'] == 'exact_match' and source['match'] == 'exact_match' and source['proxyResolution']['isProxy'] is False, 'Source runtime not exactly matched or is proxy')
    method, = [row for row in source['abi'] if row.get('name') == 'getUpdates']
    require(method['stateMutability'] == 'view' and [x['type'] for x in method['inputs']] == ['bytes32', 'address'], 'Unexpected getUpdates ABI')
    require(method['outputs'][0]['type'] == 'tuple[]' and [x['type'] for x in method['outputs'][0]['components']] == ['uint256', 'bytes'], 'Unexpected getUpdates output')
    bulletin = source['sources']['src/mixins/BulletinBoard.sol']['content']
    require('keccak256(abi.encode(questionID, owner))' in bulletin and 'timestamp: block.timestamp' in bulletin, 'Unexpected board key/clock semantics')
    selector = crypto['keccak256'](b'getUpdates(bytes32,address)')[:4].hex()
    calldata = '0x' + selector + question[2:] + '0' * 24 + owner[2:]
    require(selector == '555c56fc' and MECHANISM in identity['ancillary_text'], 'Mechanism link/selector mismatch')
    if args.verify_existing:
        receipt = json.loads((OUT / 'completion.json').read_bytes())
        require(receipt['runner_sha256'] == digest(Path(__file__).read_bytes()) and receipt['input_files_sha256'] == PINS, 'Changed runner/input binding')
        for name, expected in receipt['files_sha256'].items():
            require(digest((OUT / name).read_bytes()) == expected, 'Changed artifact')
        report = json.loads((OUT / 'creator_update_lookup.json').read_bytes())
        require(report['calldata'] == calldata and report['cutoff_unix'] == CUTOFF, 'Changed exact read')
        require(all(x['retry_count'] == 0 for x in report['network_attempts']), 'Unexpected retry')
        require(len(report['network_attempts']) <= 3, 'Exceeded request budget')
        if report['raw_update_result'] is not None:
            expected = decode_updates(report['raw_update_result'], CUTOFF, report['state_timestamp'])
            require(expected == report['updates'], 'Decoded update replay differs')
        print(json.dumps({'verified': True, 'state': report['state'], 'update_count': report['update_count'], 'artificial_checks': len(tests)}))
        return
    require(not (OUT / 'completion.json').exists() and not (OUT / 'creator_update_lookup.json').exists(), 'Never repeat historical creator lookup')
    report = {'state': 'started', 'oracle': oracle, 'question_id': question, 'creator': owner, 'calldata': calldata,
              'cutoff_unix': CUTOFF, 'cutoff_utc': datetime.fromtimestamp(CUTOFF, UTC).isoformat(),
              'network_attempts': [], 'raw_update_result': None, 'update_count': None, 'updates': [],
              'runtime_matched_at_requested_state': False, 'primary_sources': [
                  'https://docs.sourcify.dev/docs/api/',
                  'https://github.com/Polymarket/uma-ctf-adapter/blob/8b76cc9e0d46c6f7450a0adb0ddc0f5b0568c9cc/src/mixins/BulletinBoard.sol',
                  'https://github.com/Polymarket/uma-ctf-adapter/blob/8b76cc9e0d46c6f7450a0adb0ddc0f5b0568c9cc/src/interfaces/IBulletinBoard.sol',
                  'https://docs.polygon.technology/pos/reference/rpc-endpoints/',
                  'https://github.com/DefiLlama/api-docs/blob/main/llms-free.txt',
                  'https://eips.ethereum.org/EIPS/eip-1898'],
              'limits': ['Only this exact authenticated question and creator are queried.',
                         'The read state is strictly before the decision cutoff; no latest-state query or post-cutoff update is used.',
                         'Empty updates would not resolve an ambiguity already present in the original wording.',
                         'Publication on-chain does not establish when the historical strategy received the information.']}
    try:
        lookup = helper97['request']('https://coins.llama.fi/block/polygon/' + str(CUTOFF - 2), None, report['network_attempts'])
        require(set(lookup) == {'height', 'timestamp'} and abs(int(lookup['timestamp']) - (CUTOFF - 2)) <= 5, 'Timestamp lookup not near requested boundary')
        report['timestamp_lookup'] = lookup
        number = int(lookup['height'])
        batch = [{'jsonrpc': '2.0', 'id': 1, 'method': 'eth_chainId', 'params': []},
                 {'jsonrpc': '2.0', 'id': 2, 'method': 'eth_getBlockByNumber', 'params': [hex(number), False]},
                 {'jsonrpc': '2.0', 'id': 3, 'method': 'eth_getBlockByNumber', 'params': [hex(number + 1), False]},
                 {'jsonrpc': '2.0', 'id': 4, 'method': 'eth_getCode', 'params': [oracle, hex(number)]},
                 {'jsonrpc': '2.0', 'id': 5, 'method': 'eth_getTransactionByHash', 'params': [MECHANISM]}]
        result = helper98['request'](batch, report['network_attempts'])
        require(set(result) == set(range(1, 6)) and int(result[1], 16) == 137, 'Wrong chain or incomplete batch')
        header = {key: result[2][key] for key in ['number', 'hash', 'timestamp', 'parentHash']}
        next_header = {key: result[3][key] for key in ['number', 'hash', 'timestamp', 'parentHash']}
        timestamp = int(header['timestamp'], 16)
        require(int(header['number'], 16) == number and 0 < CUTOFF - timestamp <= 10, 'Chosen state is not strictly before cutoff')
        require(int(next_header['number'], 16) == number + 1 and next_header['parentHash'] == header['hash'], 'Boundary header continuity failed')
        require(int(next_header['timestamp'], 16) >= timestamp, 'Nonmonotone boundary time')
        report.update({'state_block_header': header, 'next_block_header': next_header, 'state_timestamp': timestamp,
                       'state_is_latest_block_strictly_before_cutoff': int(next_header['timestamp'], 16) >= CUTOFF,
                       'seconds_before_cutoff': CUTOFF - timestamp})
        expected_runtime = source['runtimeBytecode']['onchainBytecode'].lower()
        require(result[4].lower() == expected_runtime and len(expected_runtime) > 2, 'Historical runtime differs from verified source')
        report.update({'runtime_matched_at_requested_state': True, 'historical_runtime_sha256': digest(bytes.fromhex(result[4][2:]))})
        tx = result[5]
        require(tx is not None and tx['hash'].lower() == MECHANISM and int(tx['blockNumber'], 16) < prior['decoded_preparations'][0]['block_number'], 'Mechanism transaction identity missing')
        mechanism_input = bytes.fromhex(tx['input'][2:])
        require(len(mechanism_input) <= 65536, 'Unexpected mechanism message size')
        report['mechanism_transaction_projection'] = {key: tx[key] for key in ['hash', 'blockNumber', 'blockHash', 'from', 'to']}
        report['mechanism_transaction_projection'].update({'input_sha256': digest(mechanism_input), 'input_text': mechanism_input.decode('utf-8')})
        historical_block = {'blockHash': header['hash'], 'requireCanonical': True}
        request = [{'jsonrpc': '2.0', 'id': 6, 'method': 'eth_call', 'params': [{'to': oracle, 'data': calldata}, historical_block]},
                   {'jsonrpc': '2.0', 'id': 7, 'method': 'eth_getBlockByNumber', 'params': [tx['blockNumber'], False]}]
        update_result = helper98['request'](request, report['network_attempts'])
        mechanism_header = {key: update_result[7][key] for key in ['number', 'hash', 'timestamp']}
        require(mechanism_header['hash'] == tx['blockHash'] and int(mechanism_header['timestamp'], 16) < identity['request_timestamp'], 'Mechanism transaction block not bound or not prior')
        report['mechanism_transaction_block_header'] = mechanism_header
        rows = decode_updates(update_result[6], CUTOFF, timestamp)
        report.update({'raw_update_result': update_result[6], 'update_count': len(rows), 'updates': rows,
                       'state': 'precutoff_creator_update_read_completed'})
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        report['state'] = 'precutoff_creator_update_read_unknown'
        report['stop_reason'] = str(error)
    report['finished_at_utc'] = datetime.now(UTC).isoformat()
    (OUT / 'creator_update_lookup.json').write_bytes(canonical(report) + b'\n')
    receipt = {'state': report['state'], 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__).read_bytes()),
               'input_files_sha256': PINS, 'files_sha256': {name: digest((OUT / name).read_bytes()) for name in ['source_lookup_receipt.json', 'verified_contract_source.json', 'creator_update_lookup.json']},
               'artificial_checks': tests, 'update_count': report['update_count'],
               'runtime_matched_at_requested_state': report['runtime_matched_at_requested_state'],
               'source_lookup_attempts': 1, 'subsequent_transport_attempts': len(report['network_attempts']),
               'scope': 'exact pre-cutoff creator-authored clarification state; no outcome, price, trading or model data'}
    (OUT / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(json.dumps({'state': report['state'], 'update_count': report['update_count'], 'stop_reason': report.get('stop_reason'), 'attempts': len(report['network_attempts'])}))


if __name__ == '__main__':
    main()
