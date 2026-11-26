import argparse
from datetime import UTC, datetime
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
PREVIOUS = ROOT / 'polymarket_condition_preparation_locator_20261126'
OUT = ROOT / 'polymarket_condition_preparation_alternative_20261126'
HELPER = Path('/Users/lyc1z/Desktop/SW/97_check_polymarket_condition_preparation_locator.py')
RPC = 'https://polygon.publicnode.com'
PINS = {
    str(PREVIOUS / 'completion.json'): '131532ed1ea1e41d8371e759010b832a58a780e4b706bf739c6013fa31084b46',
    str(PREVIOUS / 'bounded_lookup.json'): 'c07d6a2ea35fd8ed94bc5388de0b1a4746d737de6652007430dca94434b9fad8',
    str(HELPER): 'd478f91ccab1dfd067eaede5c235803216c6973baebfd032bc4bc382ad990d2d',
}


def require(value, message):
    if not value:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return sha256(value).hexdigest()


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def request(payload, attempts):
    entry = {'url': RPC, 'request_json': payload, 'started_at_utc': datetime.now(UTC).isoformat(), 'retry_count': 0}
    attempts.append(entry)
    command = ['curl', '--silent', '--show-error', '--max-time', '25', '--max-filesize', '1048576',
               '--write-out', '\n%{http_code}', '--header', 'content-type: application/json', '--data-binary', '@-', RPC]
    response = subprocess.run(command, input=canonical(payload), capture_output=True, timeout=30)
    body, _, status = response.stdout.rpartition(b'\n')
    entry.update({'finished_at_utc': datetime.now(UTC).isoformat(), 'curl_exit_code': response.returncode,
                  'http_status': status.decode(errors='replace'), 'response_bytes': len(body),
                  'response_sha256': digest(body), 'stderr': response.stderr.decode(errors='replace')[:1000]})
    if response.returncode != 0 or status != b'200':
        try:
            error = json.loads(body)
            if isinstance(error, dict) and 'error' in error:
                entry['rpc_error'] = error['error']
        except (ValueError, TypeError):
            pass
        raise ValueError('Alternative source unavailable: HTTP ' + entry['http_status'])
    values = json.loads(body)
    if isinstance(values, dict):
        values = [values]
    require(isinstance(values, list), 'Unexpected RPC response')
    for value in values:
        if 'error' in value:
            entry['rpc_error'] = value['error']
            raise ValueError('Alternative source RPC error; no retry')
    require(len({x['id'] for x in values}) == len(values), 'Duplicate RPC response ID')
    return {value['id']: value['result'] for value in values}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--capture-once', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    require(args.capture_once != args.verify_existing, 'Choose exactly one mode')
    for path, expected in PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Input hash mismatch: ' + path)
    helper = load_module(HELPER, 'helper97')
    for path, expected in helper.PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Upstream input hash mismatch')
    crypto = load_module(helper.HELPER, 'helper93')
    checks = crypto.fixture_checks()
    previous = json.loads((PREVIOUS / 'bounded_lookup.json').read_bytes())
    condition, question, topic = [previous[key] for key in ['condition_id', 'question_id', 'condition_preparation_topic']]
    require(topic == '0x' + crypto.keccak256(b'ConditionPreparation(bytes32,address,bytes32,uint256)').hex(), 'Changed signature')
    exact_filter = previous['network_attempts'][-1]['request_json']['params'][0]
    require(exact_filter['address'] == helper.CTF and exact_filter['topics'] == [topic, condition], 'Unexpected prior filter')
    require(previous['block_range'] == [97486024, 97486424], 'Unexpected prior window')
    if args.verify_existing:
        receipt = json.loads((OUT / 'completion.json').read_bytes())
        require(receipt['runner_sha256'] == digest(Path(__file__).read_bytes()) and receipt['input_files_sha256'] == PINS, 'Changed bindings')
        for name, expected in receipt['files_sha256'].items():
            require(digest((OUT / name).read_bytes()) == expected, 'Changed artifact')
        report = json.loads((OUT / 'alternative_lookup.json').read_bytes())
        require(report['exact_filter'] == exact_filter, 'Changed filter')
        require(all(row['url'] == RPC and row['retry_count'] == 0 for row in report['network_attempts']), 'Unexpected source or retry')
        require(len(report['network_attempts']) <= 2, 'Exceeded bounded source requests')
        for raw, decoded in zip(report['preparation_logs'], report['decoded_preparations'], strict=True):
            require(helper.decode_log(raw, condition, question, topic, crypto.keccak256) == decoded, 'Changed decoding')
        print(json.dumps({'verified': True, 'state': report['state'], 'matches': len(report['decoded_preparations'])}))
        return
    require(not OUT.exists(), 'Do not repeat alternative capture')
    OUT.mkdir()
    report = {'state': 'started', 'condition_id': condition, 'question_id': question, 'exact_filter': exact_filter,
              'network_attempts': [], 'preparation_logs': [], 'decoded_preparations': [], 'header_projection': [],
              'initialization_metadata': [], 'primary_sources': [
                  'https://docs.polygon.technology/pos/reference/rpc-endpoints/',
                  'https://ct-docs.gnosis.io/conditionaltokens/docs/pmtutorial4',
                  'https://github.com/Polymarket/uma-ctf-adapter/blob/main/src/interfaces/IUmaCtfAdapter.sol'],
              'source_selection': 'Polygon official public-RPC table lists Allnodes polygon.publicnode.com as free. polygon-rpc.com documentation says keyless access is deprecated; no request was sent to it.',
              'limits': ['Finite-window absence would not establish global absence.',
                         'No resolution topics, answers, payout, prices, orders or model executions requested.',
                         'An independently matched preparation does not itself select the operational candle.']}
    batch = [{'jsonrpc': '2.0', 'id': 1, 'method': 'eth_chainId', 'params': []}]
    batch += [{'jsonrpc': '2.0', 'id': index + 2, 'method': 'eth_getBlockByNumber', 'params': [row['number'], False]} for index, row in enumerate(previous['header_projection'])]
    batch.append({'jsonrpc': '2.0', 'id': 5, 'method': 'eth_getLogs', 'params': [exact_filter]})
    try:
        replies = request(batch, report['network_attempts'])
        require(set(replies) == set(range(1, 6)) and int(replies[1], 16) == 137, 'Unexpected batch/chain')
        for index, old in enumerate(previous['header_projection']):
            new = {key: replies[index + 2][key] for key in ['number', 'hash', 'timestamp']}
            require(new == old, 'Alternative header differs from authenticated prior window')
            report['header_projection'].append(new)
        rows = replies[5]
        require(isinstance(rows, list) and len(rows) <= 1, 'Unexpected exact event count')
        for raw in rows:
            decoded = helper.decode_log(raw, condition, question, topic, crypto.keccak256)
            require(97486024 <= decoded['block_number'] <= 97486424, 'Event outside fixed window')
            report['preparation_logs'].append(raw)
            report['decoded_preparations'].append(decoded)
        report['state'] = 'no_exact_preparation_in_fixed_window' if not rows else 'preparation_candidate_found_verification_pending'
        if rows:
            decoded = report['decoded_preparations'][0]
            init_topic = '0x' + crypto.keccak256(b'QuestionInitialized(bytes32,uint256,address,bytes,address,uint256,uint256)').hex()
            init_filter = {'address': decoded['oracle'], 'fromBlock': hex(decoded['block_number']), 'toBlock': hex(decoded['block_number']),
                           'topics': [init_topic, decoded['question_id']]}
            followup = [{'jsonrpc': '2.0', 'id': 6, 'method': 'eth_getBlockByNumber', 'params': [hex(decoded['block_number']), False]},
                        {'jsonrpc': '2.0', 'id': 7, 'method': 'eth_getLogs', 'params': [init_filter]}]
            second = request(followup, report['network_attempts'])
            header = {key: second[6][key] for key in ['number', 'hash', 'timestamp']}
            require(header['hash'] == decoded['block_hash'] and int(header['number'], 16) == decoded['block_number'], 'Preparation block identity mismatch')
            report['preparation_block_header'] = header
            for row in second[7]:
                require(row['address'].lower() == decoded['oracle'] and row.get('removed') is False, 'Invalid initialization emitter/removal')
                require(row['transactionHash'] == decoded['transaction_hash'] and row['blockHash'] == decoded['block_hash'], 'Initialization not in exact authenticated transaction')
                require(len(row['topics']) == 4 and row['topics'][:2] == [init_topic, decoded['question_id']], 'Invalid initialization topics')
                payload = bytes.fromhex(row['data'][2:])
                offset = int.from_bytes(payload[:32], 'big')
                require(offset == 128 and len(payload) >= 160, 'Invalid dynamic ancillary ABI offset')
                length = int.from_bytes(payload[offset:offset + 32], 'big')
                ancillary = payload[offset + 32:offset + 32 + length]
                require(len(ancillary) == length and '0x' + crypto.keccak256(ancillary).hex() == decoded['question_id'], 'Ancillary question hash mismatch')
                report['initialization_metadata'].append({'question_id': decoded['question_id'], 'oracle': decoded['oracle'],
                    'transaction_hash': decoded['transaction_hash'], 'block_hash': decoded['block_hash'],
                    'log_index': int(row['logIndex'], 16), 'block_timestamp': int(header['timestamp'], 16),
                    'request_timestamp': int(row['topics'][2], 16), 'creator': '0x' + row['topics'][3][-40:],
                    'ancillary_data_hex': '0x' + ancillary.hex(), 'ancillary_text': ancillary.decode('utf-8'),
                    'question_hash_verified': True})
            report['state'] = 'exact_preparation_block_verified'
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        report['state'] = 'alternative_lookup_stopped'
        report['stop_reason'] = str(error)
    report['finished_at_utc'] = datetime.now(UTC).isoformat()
    (OUT / 'alternative_lookup.json').write_bytes(canonical(report) + b'\n')
    receipt = {'state': report['state'], 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__).read_bytes()),
               'input_files_sha256': PINS, 'files_sha256': {'alternative_lookup.json': digest((OUT / 'alternative_lookup.json').read_bytes())},
               'known_answer_checks': checks, 'network_transport_attempts': len(report['network_attempts']),
               'matching_preparations': len(report['decoded_preparations']), 'initialization_metadata_rows': len(report['initialization_metadata']),
               'scope': 'single alternative free provider; exact existing 401 blocks and condition; no outcomes, orders, model runs or PnL'}
    (OUT / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(json.dumps({'state': report['state'], 'matches': len(report['decoded_preparations']), 'attempts': len(report['network_attempts']), 'stop_reason': report.get('stop_reason')}))


if __name__ == '__main__':
    main()
