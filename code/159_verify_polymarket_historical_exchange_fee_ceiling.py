import argparse
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess
from tempfile import TemporaryDirectory
from time import sleep


HERE = Path(__file__).resolve().parent
CHAIN_SCRIPT = HERE / '97_check_polymarket_condition_preparation_locator.py'
HASH_SCRIPT = HERE / '93_verify_polymarket_settlement_rule_locator.py'
CHAIN = runpy.run_path(str(CHAIN_SCRIPT))
KECCAK = runpy.run_path(str(HASH_SCRIPT))['keccak256']
ROOT = CHAIN['ROOT']
BLOCKS = 'polymarket_nov21_24_redemption_route_metadata_20261126'
OUTPUT = ROOT / 'polymarket_historical_exchange_fee_ceiling_20261126'
RPC = CHAIN['RPC']
EXCHANGE = '0xe111180000d2663c0091e4f400237545b87b996b'
DIVISOR = 10_000
DATES = tuple(f'2026-11-{day}' for day in range(21, 25))


def require(holds, reason):
    if not holds:
        raise ValueError(reason)


def digest(raw):
    return sha256(raw).hexdigest()


def canonical(value):
    return (json.dumps(value, separators=(',', ':'), sort_keys=True, allow_nan=False) + '\n').encode()


def selector(text):
    return '0x' + KECCAK(text.encode())[:4].hex()


def decode_cap(raw):
    require(isinstance(raw, str) and re.fullmatch(r'0x[0-9a-fA-F]{64}', raw), 'Unexpected uint256 fee ceiling encoding')
    observed = int(raw, 16)
    require(observed < DIVISOR, 'Getter result outside the documented fee ceiling domain')
    return observed


def upper_bound(cash_atoms, cap_bps):
    return cash_atoms * cap_bps // DIVISOR if cap_bps else None


def artificial_checks():
    require(selector('getMaxFeeRate()') == '0x4a2a11f5', 'Wrong fee getter selector')
    require(decode_cap(f'0x{500:064x}') == 500 and upper_bound(10003, 500) == 500, 'Fee ceiling or floor is incorrect')
    require(decode_cap(f'0x{0:064x}') == 0 and upper_bound(10003, 0) is None, 'Disabled fee guard misclassified')
    for raw in ('0x01f4', f'0x{10_000:064x}', '0x' + 66 * '0'):
        try:
            decode_cap(raw)
        except ValueError:
            continue
        raise AssertionError('Malformed or unsupported cap was admitted')
    return ['exact_getter_selector', 'nonzero_uint_word_and_integer_bound', 'zero_disables_guard',
            'short_word_rejected', 'overlong_word_rejected', 'value_outside_source_domain_rejected']


def load_scope(root, bindings):
    folder = root / BLOCKS
    completion_path = folder / 'completion.json'
    block_path = folder / 'historical_wrapper_cutoff_metadata.json'
    body, blob = completion_path.read_bytes(), block_path.read_bytes()
    source = json.loads(body)
    require(source['files_sha256'][block_path.name] == digest(blob), 'Pinned cutoff blocks differ from verified receipt')
    bindings.update({str(completion_path): digest(body), str(block_path): digest(blob)})
    blocks = []
    for row in json.loads(blob):
        values = {key: row[key] for key in ('event_date_et', 'block_number', 'block_hash', 'block_time_utc', 'cutoff_utc')}
        cutoff, timestamp = map(datetime.fromisoformat, (values['cutoff_utc'], values['block_time_utc']))
        require(timestamp.utcoffset() == cutoff.utcoffset() == timedelta(0) and timestamp < cutoff
                and re.fullmatch(r'0x[0-9a-f]{64}', values['block_hash']), 'Expected exact pre-cutoff Polygon blocks')
        blocks.append(values)
    require(tuple(row['event_date_et'] for row in blocks) == DATES, 'Do not expand the four original development dates')
    return blocks


def rpc(pairs, attempts):
    allowed = {'eth_chainId', 'eth_getBlockByNumber', 'eth_getCode', 'eth_call'}
    require(1 <= len(pairs) <= 3 and all(method in allowed for method, _ in pairs) and len(attempts) < 9,
            'Call plan exceeds bounded, read-only RPC scope')
    request = [{'jsonrpc': '2.0', 'id': n, 'method': method, 'params': args}
               for n, (method, args) in enumerate(pairs)]
    if attempts:
        sleep(0.35)
    response = CHAIN['request'](RPC, request, attempts)
    require(type(response) is list and len(response) == len(request), 'Incomplete fee metadata reply')
    by_id = {entry['id']: entry for entry in response}
    require(set(by_id) == set(range(len(request))) and all(entry['jsonrpc'] == '2.0' for entry in response), 'RPC batch response does not match its requests')
    return [by_id[n] for n in range(len(request))]


def result(reply):
    require('result' in reply and 'error' not in reply, 'Non-success RPC reply for historical metadata')
    return reply['result']


def verify_headers(blocks, replies):
    for pin, message in zip(blocks, replies, strict=True):
        header = result(message)
        stamp = datetime.fromtimestamp(int(header['timestamp'], 16), UTC).isoformat()
        require(int(header['number'], 16) == pin['block_number'] and header['hash'].lower() == pin['block_hash']
                and stamp == pin['block_time_utc'], 'Canonical Polygon block no longer matches pin')


def header_call(block):
    return 'eth_getBlockByNumber', [hex(block['block_number']), False]


def getter(block, data):
    return 'eth_call', [{'to': EXCHANGE, 'data': data}, hex(block['block_number'])]


def fetch(blocks, attempts, rows):
    chain, *first = rpc([('eth_chainId', []), *(header_call(item) for item in blocks[:2])], attempts)
    require(int(result(chain), 16) == 137, 'Fee state is not on Polygon mainnet')
    verify_headers(blocks[:2], first)
    verify_headers(blocks[2:], rpc([header_call(item) for item in blocks[2:]], attempts))
    for block in blocks:
        cap_reply, code_reply = rpc([getter(block, selector('getMaxFeeRate()')),
                                     ('eth_getCode', [EXCHANGE, hex(block['block_number'])])], attempts)
        raw_cap = result(cap_reply)
        cap = decode_cap(raw_cap)
        code_hex = result(code_reply)
        require(isinstance(code_hex, str) and code_hex.startswith('0x'), 'Missing deployed exchange code')
        code = bytes.fromhex(code_hex[2:])
        require(len(code) > 256 and bytes.fromhex(selector('getMaxFeeRate()')[2:]) in code, 'Exchange runtime identity could not be linked to its getter')
        rows.append({**block, 'exchange_runtime_sha256': digest(code), 'runtime_byte_count': len(code), 'getter_return': raw_cap,
                     'fee_guard_cap_basis_points': cap, 'guard_enabled': cap > 0, 'canonical_headers_bracketed': False})
    final = rows[-1]
    boundary = None
    if final['guard_enabled']:
        cash = 10003
        cap = upper_bound(cash, final['fee_guard_cap_basis_points'])
        call_data = selector('validateFee(uint256,uint256)')
        check = rpc([getter(blocks[-1], f'{call_data}{fee:064x}{cash:064x}') for fee in (cap, cap + 1)], attempts)
        error = check[1].get('error', {})
        boundary = {'artificial_trade_cash_atoms': cash, 'admissible_fee_atoms': cap, 'over_cap_fee_atoms': cap + 1,
                    'at_cap_passed': check[0].get('result') == '0x' and 'error' not in check[0],
                    'observed_over_cap_error_selector': error.get('data'),
                    'above_cap_reverted_with_expected_selector': error.get('data') == selector('FeeExceedsMaxRate()')}
    for pair in (blocks[:2], blocks[2:]):
        verify_headers(pair, rpc([header_call(item) for item in pair], attempts))
    for row in rows:
        row['canonical_headers_bracketed'] = True
    return boundary


def run(root, output):
    require(not output.exists(), 'Refusing to repeat a recorded historical request')
    checks = artificial_checks()
    bindings = {str(path): digest(path.read_bytes()) for path in (CHAIN_SCRIPT, HASH_SCRIPT)}
    blocks = load_scope(root, bindings)
    attempts, rows = [], []
    boundary, failure = None, None
    try:
        boundary = fetch(blocks, attempts, rows)
    except (ValueError, TypeError, KeyError, OverflowError, subprocess.TimeoutExpired) as error:
        failure = str(error)
    with TemporaryDirectory(prefix='sw-fee-ceiling-', dir=output.parent) as scratch:
        staging = Path(scratch) / output.name
        staging.mkdir()
        outputs = {'bounds_by_block.json': rows, 'bounded_rpc_attempts.json': attempts}
        files = {}
        for name, content in outputs.items():
            value = canonical(content)
            (staging / name).write_bytes(value)
            files[name] = digest(value)
        receipt = {'state': 'historic_exchange_guard_verified_at_four_blocks' if failure is None else 'historical_exchange_guard_unverified',
                   'recorded_at_utc': datetime.now(UTC).isoformat(), 'scope': 'four previously inspected development block states only',
                   'exchange': EXCHANGE, 'source_contract': 'https://docs.polymarket.com/resources/contracts',
                   'source_fee_guard': 'https://github.com/Polymarket/ctf-exchange-v2/blob/ccc0596074f4dfd62c944fbca4de252893b82b4b/src/exchange/mixins/Fees.sol',
                   'read_basis': 'Polygon number-based historical replies, checked against exact block hashes before and after',
                   'canonical_state_blocks_verified': sum(row['canonical_headers_bracketed'] for row in rows),
                   'onchain_guard_test_with_artificial_cash': boundary, 'unique_runtime_digests_observed': len({row['exchange_runtime_sha256'] for row in rows}),
                   'transport_requests': len(attempts), 'retries': 0, 'failure': failure, 'artificial_checks': checks,
                   'files_sha256': files, 'source_files_sha256': bindings, 'runner_sha256': digest(Path(__file__).read_bytes()),
                   'market_fee_schedule_authenticated': False, 'settlement_outcomes_read': False, 'formal_protocol_frozen': False,
                   'orders_sent': 0, 'paid_api_calls': 0, 'strategy_returns_calculated': 0,
                   'limits': 'The fee guard applies at inspected block states to the standard CTF Exchange V2. It does not identify per-market fees, rounding policies, interval continuity, fill eligibility, or execution costs in the proposed comparison.'}
        (staging / 'completion.json').write_bytes(canonical(receipt))
        require(not output.exists(), 'Output appeared during fee state query')
        staging.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    if args.run:
        receipt = run(args.root, args.output)
        print(receipt['state'], receipt['canonical_state_blocks_verified'], receipt['failure'])
    else:
        print(json.dumps({'artificial_checks': artificial_checks(), 'network_requests': 0}))


if __name__ == '__main__':
    main()
