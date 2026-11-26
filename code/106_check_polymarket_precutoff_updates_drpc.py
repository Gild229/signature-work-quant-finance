import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
PRIOR = ROOT / 'polymarket_precutoff_creator_updates_20261126'
OUT = ROOT / 'polymarket_precutoff_creator_updates_drpc_20261126'
HELPER = Path('/Users/lyc1z/Desktop/SW/103_check_polymarket_precutoff_creator_updates.py')
RPC = 'https://polygon.drpc.org'
BLOCK = 97875019
RUNTIME_SHA = '65177ef64abc76bc22efd9e75369210673c181635bb9ddb906796481cd17257b'
PINS = {
    str(PRIOR / 'completion.json'): '9b793a97c75ac3622fdfe32debaff0d9ffde30830b5df4d1e8bf53134aa21b05',
    str(PRIOR / 'creator_update_lookup.json'): 'df7381d36dd616c94c46f012f212c418669488b1eb5ecafb02062f71d4336ed9',
    str(PRIOR / 'verified_contract_source.json'): '040e1f79926dc8a85dddd7d3ebf8b4bc1779d7cc056518519c53f2f5c63de1fa',
    str(HELPER): 'b96ff24a0f099916b4ffd8422d146ac2d643fa4b2316c70ed110c015290ba226',
}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(value):
    return sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def request(payload, attempts):
    entry = {'url': RPC, 'request_json': payload, 'started_at_utc': datetime.now(UTC).isoformat(), 'retry_count': 0}
    attempts.append(entry)
    result = subprocess.run(['curl', '--silent', '--show-error', '--max-time', '25', '--max-filesize', '1048576',
                             '--write-out', '\n%{http_code}', '--header', 'content-type: application/json', '--data-binary', '@-', RPC],
                            input=canonical(payload), capture_output=True, timeout=30)
    body, _, status = result.stdout.rpartition(b'\n')
    entry.update({'finished_at_utc': datetime.now(UTC).isoformat(), 'curl_exit_code': result.returncode,
                  'http_status': status.decode(errors='replace'), 'response_bytes': len(body), 'response_sha256': digest(body),
                  'stderr': result.stderr.decode(errors='replace')[:1000]})
    require(result.returncode == 0 and status == b'200', 'HTTP transport failed; no retry')
    values = json.loads(body)
    require(isinstance(values, list), 'Unexpected batch response')
    errors = [{'id': item.get('id'), 'error': item['error']} for item in values if 'error' in item]
    if errors:
        entry['rpc_errors'] = errors
        raise ValueError('Historical RPC method unavailable; no retry')
    require(len(values) == len(payload) and len({item['id'] for item in values}) == len(values), 'Incomplete or duplicate batch')
    return {item['id']: item['result'] for item in values}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--capture-once', action='store_true')
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    require(args.capture_once != args.verify_existing, 'Choose one mode')
    for path, expected in PINS.items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed input: ' + path)
    helper = runpy.run_path(str(HELPER))
    for path, expected in helper['PINS'].items():
        require(digest(Path(path).read_bytes()) == expected, 'Changed upstream identity or source')
    tests = helper['fixtures']()
    prior = json.loads((PRIOR / 'creator_update_lookup.json').read_bytes())
    source = json.loads((PRIOR / 'verified_contract_source.json').read_bytes())
    oracle, question, creator, calldata, cutoff = [prior[key] for key in ['oracle', 'question_id', 'creator', 'calldata', 'cutoff_unix']]
    require(prior['timestamp_lookup']['height'] == BLOCK and prior['timestamp_lookup']['timestamp'] < cutoff, 'Wrong candidate block')
    require(source['address'].lower() == oracle and source['runtimeMatch'] == 'exact_match' and source['proxyResolution']['isProxy'] is False, 'Source identity/runtime mismatch')
    runtime = bytes.fromhex(source['runtimeBytecode']['onchainBytecode'][2:])
    require(digest(runtime) == RUNTIME_SHA and calldata == '0x555c56fc' + question[2:] + '0' * 24 + creator[2:], 'Changed exact getter/runtime')
    if args.verify_existing:
        receipt = json.loads((OUT / 'completion.json').read_bytes())
        require(receipt['runner_sha256'] == digest(Path(__file__).read_bytes()) and receipt['input_files_sha256'] == PINS, 'Changed receipt bindings')
        for name, expected in receipt['files_sha256'].items():
            require(digest((OUT / name).read_bytes()) == expected, 'Changed saved artifact')
        report = json.loads((OUT / 'historical_getter_lookup.json').read_bytes())
        require(report['calldata'] == calldata and report['block_number'] == BLOCK and report['cutoff_unix'] == cutoff, 'Changed state identity')
        require(len(report['network_attempts']) <= 2 and all(x['url'] == RPC and x['retry_count'] == 0 for x in report['network_attempts']), 'Unexpected provider/retry')
        if report['raw_update_result'] is not None:
            require(helper['decode_updates'](report['raw_update_result'], cutoff, report['state_timestamp']) == report['updates'], 'Update replay mismatch')
        print(json.dumps({'verified': True, 'state': report['state'], 'update_count': report['update_count']}))
        return
    require(not OUT.exists(), 'Do not repeat dRPC historical recovery')
    OUT.mkdir()
    report = {'state': 'started', 'oracle': oracle, 'question_id': question, 'creator': creator, 'calldata': calldata,
              'block_number': BLOCK, 'cutoff_unix': cutoff, 'network_attempts': [], 'update_count': None,
              'updates': [], 'raw_update_result': None, 'historical_runtime_match': False,
              'primary_sources': [
                  'https://drpc.org/docs/polygon-api/accountinfo/eth_getCode',
                  'https://drpc.org/docs/polygon-api/executingtransactions/eth_call',
                  'https://docs.polygon.technology/pos/reference/rpc-endpoints/',
                  'https://eips.ethereum.org/EIPS/eip-1898'],
              'documentation_caveat': 'dRPC documents a block parameter but the getCode page also lists a latest-state limitation; actual historical runtime is therefore verified, never presumed.',
              'limits': ['The same pre-cutoff block number is used for code and getter calls and its hash is rechecked; this is provider-backed chain evidence, not a locally verified state proof.',
                         'Zero updates would apply only through the queried block and this exact question/creator key.',
                         'No getLogs, latest-state fallback, Allnodes retry, outcomes, prices, orders or model executions are permitted.']}
    batch = [{'jsonrpc': '2.0', 'id': 1, 'method': 'eth_chainId', 'params': []},
             {'jsonrpc': '2.0', 'id': 2, 'method': 'eth_getBlockByNumber', 'params': [hex(BLOCK), False]},
             {'jsonrpc': '2.0', 'id': 3, 'method': 'eth_getBlockByNumber', 'params': [hex(BLOCK + 1), False]},
             {'jsonrpc': '2.0', 'id': 4, 'method': 'eth_getCode', 'params': [oracle, hex(BLOCK)]}]
    try:
        results = request(batch, report['network_attempts'])
        require(set(results) == {1, 2, 3, 4} and int(results[1], 16) == 137, 'Unexpected chain/result IDs')
        header = {key: results[2][key] for key in ['number', 'hash', 'timestamp', 'parentHash']}
        next_header = {key: results[3][key] for key in ['number', 'hash', 'timestamp', 'parentHash']}
        timestamp = int(header['timestamp'], 16)
        require(int(header['number'], 16) == BLOCK and 0 < cutoff - timestamp <= 10, 'State not strictly near and before cutoff')
        require(int(next_header['number'], 16) == BLOCK + 1 and next_header['parentHash'] == header['hash'], 'Header continuity failed')
        require(int(next_header['timestamp'], 16) >= timestamp, 'Nonmonotone block times')
        report.update({'state_block_header': header, 'next_block_header': next_header, 'state_timestamp': timestamp,
                       'seconds_before_cutoff': cutoff - timestamp,
                       'state_is_latest_block_strictly_before_cutoff': int(next_header['timestamp'], 16) >= cutoff})
        actual_runtime = bytes.fromhex(results[4][2:])
        require(actual_runtime == runtime and digest(actual_runtime) == RUNTIME_SHA, 'Historical runtime does not match verified non-proxy source')
        report.update({'historical_runtime_match': True, 'historical_runtime_sha256': digest(actual_runtime), 'historical_runtime_bytes': len(actual_runtime)})
        second = [{'jsonrpc': '2.0', 'id': 5, 'method': 'eth_call', 'params': [{'to': oracle, 'data': calldata}, hex(BLOCK)]},
                  {'jsonrpc': '2.0', 'id': 6, 'method': 'eth_getBlockByNumber', 'params': [hex(BLOCK), False]}]
        response = request(second, report['network_attempts'])
        repeated_header = {key: response[6][key] for key in ['number', 'hash', 'timestamp', 'parentHash']}
        require(repeated_header == header, 'State block changed during getter read')
        updates = helper['decode_updates'](response[5], cutoff, timestamp)
        report.update({'state': 'precutoff_creator_update_read_completed', 'raw_update_result': response[5],
                       'update_count': len(updates), 'updates': updates, 'state_block_hash_rechecked': True})
    except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        report['state'] = 'precutoff_creator_update_read_unknown'
        report['stop_reason'] = str(error)
    report['finished_at_utc'] = datetime.now(UTC).isoformat()
    (OUT / 'historical_getter_lookup.json').write_bytes(canonical(report) + b'\n')
    receipt = {'state': report['state'], 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__).read_bytes()),
               'input_files_sha256': PINS, 'files_sha256': {'historical_getter_lookup.json': digest((OUT / 'historical_getter_lookup.json').read_bytes())},
               'artificial_checks': tests, 'update_count': report['update_count'],
               'historical_runtime_match': report['historical_runtime_match'], 'transport_attempts': len(report['network_attempts']),
               'scope': 'one exact dRPC historical creator getter at fixed pre-cutoff state; no price or outcome data'}
    (OUT / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(json.dumps({'state': report['state'], 'update_count': report['update_count'], 'runtime_match': report['historical_runtime_match'], 'stop_reason': report.get('stop_reason')}))


if __name__ == '__main__':
    main()
