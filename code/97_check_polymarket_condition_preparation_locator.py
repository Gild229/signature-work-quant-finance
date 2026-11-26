import argparse
from datetime import UTC, datetime
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUT = ROOT / 'polymarket_condition_preparation_locator_20261126'
OLD = ROOT / 'polymarket_later_settlement_rule_locator_20261126'
HELPER = Path('/Users/lyc1z/Desktop/SW/93_verify_polymarket_settlement_rule_locator.py')
PINS = {
    str(OLD / 'completion.json'): 'b462aa3aa5f1653cc192be5157048f10500be183e3e3c606d2aaacc9e8c636e5',
    str(OLD / 'captured_metadata_projection.json'): '320be42df4b8ea0bfbd78bc748a12208249c3b3fe671294d1b0c566d6d774e09',
    str(HELPER): '29d66f5c925a988c04a6c2e3adf4b23b2da0393c51f753d96f4ae1ef19383664',
}
CTF = '0x4d97dcd97ec945f40cf65f87097ace5ea0476045'
RPC = 'https://polygon.drpc.org'
SOURCES = [
    'https://github.com/DefiLlama/api-docs/blob/main/llms-free.txt',
    'https://docs.polymarket.com/resources/contracts#resolution-contracts',
    'https://ct-docs.gnosis.io/conditionaltokens/docs/pmtutorial4',
    'https://drpc.org/docs/polygon-api/blocksinfo/eth_getBlockByNumber',
    'https://drpc.org/docs/polygon-api/eventlogs/eth_getLogs',
    'https://github.com/Polymarket/resolution-subgraph/blob/main/schema.graphql',
    'https://github.com/Polymarket/resolution-subgraph/blob/main/README.md',
]


def require(value, message):
    if not value:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return sha256(value).hexdigest()


def utc():
    return datetime.now(UTC).isoformat()


def request(url, payload, attempts):
    entry = {'url': url, 'started_at_utc': utc(), 'request_json': payload, 'retry_count': 0}
    attempts.append(entry)
    command = ['curl', '--silent', '--show-error', '--max-time', '25', '--max-filesize', '1048576', '--write-out', '\n%{http_code}', url]
    if payload is not None:
        command += ['--header', 'content-type: application/json', '--data-binary', '@-']
    result = subprocess.run(command, input=canonical(payload) if payload is not None else None, capture_output=True, timeout=30)
    entry['finished_at_utc'] = utc()
    entry['curl_exit_code'] = result.returncode
    entry['stderr'] = result.stderr.decode(errors='replace')[:1000]
    body, _, status = result.stdout.rpartition(b'\n')
    entry['http_status'] = status.decode(errors='replace')
    entry['response_bytes'] = len(body)
    entry['response_sha256'] = digest(body)
    require(result.returncode == 0 and status == b'200', 'Bounded request unavailable; no retry: ' + entry['http_status'])
    parsed = json.loads(body)
    if isinstance(parsed, dict) and 'error' in parsed:
        entry['rpc_error'] = parsed['error']
        raise ValueError('RPC returned error; no retry')
    return parsed


def decode_log(row, condition, question, topic, keccak):
    require(row['address'].lower() == CTF, 'Unexpected log emitter')
    require(row.get('removed') is False, 'Removed or unclassified log')
    topics = row['topics']
    require(len(topics) == 4 and topics[0].lower() == topic and topics[1].lower() == condition, 'Unexpected event/condition')
    require(len(topics[2]) == 66 and topics[2][2:26] == '0' * 24, 'Invalid oracle ABI padding')
    oracle = '0x' + topics[2][-40:].lower()
    actual_question = topics[3].lower()
    require(len(actual_question) == 66 and len(row['data']) == 66, 'Invalid event ABI width')
    slots = int(row['data'], 16)
    require(1 < slots <= 256, 'Invalid outcome-slot count')
    computed = '0x' + keccak(bytes.fromhex(oracle[2:]) + bytes.fromhex(actual_question[2:]) + slots.to_bytes(32, 'big')).hex()
    require(computed == condition, 'ConditionPreparation preimage does not reproduce target')
    return {'condition_id': condition, 'oracle': oracle, 'question_id': actual_question,
            'matches_gamma_question_id': actual_question == question, 'outcome_slot_count': slots,
            'block_number': int(row['blockNumber'], 16), 'block_hash': row['blockHash'],
            'transaction_hash': row['transactionHash'], 'log_index': int(row['logIndex'], 16),
            'ctf_preimage_verified': True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--capture-once', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    require(args.capture_once != args.verify_existing, 'Choose capture-once or verify-existing')
    for path, expected in PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed input: ' + path)
    spec = importlib.util.spec_from_file_location('bound93', HELPER)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    checks = helper.fixture_checks()
    projection = json.loads((OLD / 'captured_metadata_projection.json').read_bytes())
    condition = projection['conditionId'].lower()
    question = projection['questionID'].lower()
    anchor = int(datetime.fromisoformat(projection['createdAt'].replace('Z', '+00:00')).timestamp())
    topic = '0x' + helper.keccak256(b'ConditionPreparation(bytes32,address,bytes32,uint256)').hex()
    if args.verify_existing:
        completion = json.loads((OUT / 'completion.json').read_bytes())
        require(completion['runner_sha256'] == digest(Path(__file__).read_bytes()), 'Changed runner')
        require(completion['input_files_sha256'] == PINS, 'Changed input manifest')
        for path, expected in completion['files_sha256'].items():
            require(digest((OUT / path).read_bytes()) == expected, 'Changed artifact')
        report = json.loads((OUT / 'bounded_lookup.json').read_bytes())
        require(report['condition_id'] == condition and report['question_id'] == question, 'Changed target')
        require(report['metadata_anchor_unix'] == anchor and report['condition_preparation_topic'] == topic, 'Changed lookup binding')
        attempts = report['network_attempts']
        require(len(attempts) <= 3 and all(x['retry_count'] == 0 for x in attempts), 'Request budget exceeded')
        if report['exact_filter_attempted']:
            expected_filter = {'address': CTF, 'fromBlock': hex(report['block_range'][0]), 'toBlock': hex(report['block_range'][1]), 'topics': [topic, condition]}
            require(attempts[-1]['request_json']['params'] == [expected_filter], 'Log filter changed')
            require(report['block_range'][1] - report['block_range'][0] + 1 == 401, 'Range exceeded')
        for raw, decoded in zip(report['matching_logs_raw'], report['decoded_preparations'], strict=True):
            require(decode_log(raw, condition, question, topic, helper.keccak256) == decoded, 'Decoded event changed')
        print(json.dumps({'verified': True, 'state': report['state'], 'matches': len(report['decoded_preparations'])}))
        return
    require(not OUT.exists(), 'Evidence directory already exists; never repeat capture')
    OUT.mkdir()
    report = {'state': 'started', 'market_id': projection['id'], 'condition_id': condition,
              'question_id': question, 'metadata_created_at': projection['createdAt'], 'metadata_anchor_unix': anchor,
              'metadata_anchor_is_authenticated_request_time': False,
              'condition_preparation_topic': topic, 'ctf_address': CTF,
              'primary_sources': SOURCES, 'network_attempts': [], 'matching_logs_raw': [],
              'decoded_preparations': [], 'exact_filter_attempted': False, 'header_projection': [],
              'subgraph_route': 'Official repository has exact-ID ancillary schema but no verified hosted resolution endpoint was discovered; no endpoint was guessed or queried.',
              'limits': ['Only this finite metadata-anchored window is inspected; no match does not establish absence of the condition.',
                         'DefiLlama is a timestamp indexer; block header timestamps are checked independently through Polygon RPC.',
                         'No price, settlement result, payout, proposed answer, trade, or current Gamma request is requested.',
                         'A matching preparation event alone does not choose the venue settlement candle.']}
    try:
        lookup = request('https://coins.llama.fi/block/polygon/' + str(anchor), None, report['network_attempts'])
        require(isinstance(lookup, dict) and set(lookup) == {'height', 'timestamp'}, 'Unexpected timestamp lookup schema')
        report['timestamp_block_lookup'] = lookup
        center = int(lookup['height'])
        require(abs(int(lookup['timestamp']) - anchor) <= 60 and center > 200, 'Timestamp lookup outside bound')
        numbers = [center - 200, center, center + 200]
        report['block_range'] = [numbers[0], numbers[-1]]
        batch = [{'jsonrpc': '2.0', 'id': 1, 'method': 'eth_chainId', 'params': []}]
        batch += [{'jsonrpc': '2.0', 'id': index + 2, 'method': 'eth_getBlockByNumber', 'params': [hex(number), False]} for index, number in enumerate(numbers)]
        replies = request(RPC, batch, report['network_attempts'])
        require(isinstance(replies, list) and len(replies) == 4, 'Incomplete header batch')
        replies = {item['id']: item for item in replies}
        for item in replies.values():
            if 'error' in item:
                report['rpc_error'] = item['error']
                raise ValueError('Header RPC error; no retry')
        require(int(replies[1]['result'], 16) == 137, 'Unexpected chain')
        for index, number in enumerate(numbers):
            value = replies[index + 2]['result']
            require(isinstance(value, dict), 'Unavailable historical header')
            row = {key: value[key] for key in ['number', 'hash', 'timestamp']}
            require(int(row['number'], 16) == number and abs(int(row['timestamp'], 16) - anchor) <= 900, 'Header outside narrow time bound')
            report['header_projection'].append(row)
        require(abs(int(report['header_projection'][1]['timestamp'], 16) - anchor) <= 60, 'Independent center timestamp mismatch')
        timestamps = [int(row['timestamp'], 16) for row in report['header_projection']]
        require(timestamps == sorted(timestamps) and timestamps[0] <= anchor <= timestamps[-1], 'Nonbracketing headers')
        rpc_filter = {'address': CTF, 'fromBlock': hex(numbers[0]), 'toBlock': hex(numbers[-1]), 'topics': [topic, condition]}
        report['exact_filter_attempted'] = True
        response = request(RPC, {'jsonrpc': '2.0', 'id': 5, 'method': 'eth_getLogs', 'params': [rpc_filter]}, report['network_attempts'])
        rows = response['result']
        require(isinstance(rows, list) and len(rows) <= 1, 'Unexpected exact-condition event count')
        for row in rows:
            require(numbers[0] <= int(row['blockNumber'], 16) <= numbers[-1], 'Event outside finite range')
            decoded = decode_log(row, condition, question, topic, helper.keccak256)
            report['matching_logs_raw'].append(row)
            report['decoded_preparations'].append(decoded)
        report['state'] = 'exact_preparation_found' if rows else 'no_exact_preparation_in_bounded_window'
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        report['state'] = 'bounded_lookup_stopped'
        report['stop_reason'] = str(error)
    report['finished_at_utc'] = utc()
    (OUT / 'bounded_lookup.json').write_bytes(canonical(report) + b'\n')
    completion = {'state': report['state'], 'recorded_at_utc': utc(), 'runner': str(Path(__file__).resolve()),
                  'runner_sha256': digest(Path(__file__).read_bytes()), 'input_files_sha256': PINS,
                  'files_sha256': {'bounded_lookup.json': digest((OUT / 'bounded_lookup.json').read_bytes())},
                  'known_answer_checks': checks, 'network_transport_attempts': len(report['network_attempts']),
                  'exact_filter_attempted': report['exact_filter_attempted'], 'matching_preparations': len(report['decoded_preparations']),
                  'scope': 'one exact condition, metadata-only bounded locator check, zero model executions, outcomes, orders or PnL'}
    (OUT / 'completion.json').write_bytes(canonical(completion) + b'\n')
    print(json.dumps({'state': report['state'], 'matches': len(report['decoded_preparations']), 'attempts': len(report['network_attempts']), 'stop_reason': report.get('stop_reason')}))


if __name__ == '__main__':
    main()
