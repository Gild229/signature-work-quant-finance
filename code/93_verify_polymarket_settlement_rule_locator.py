import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import re


ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUTPUT = ROOT / 'polymarket_later_settlement_rule_locator_20261126'
ROSTER = ROOT / 'polymarket_post_fee_threshold_identity_20261126'
RULE = '377a7fcdbfbde7f03601631b19ae532d9bc8c438876202a478458dd944fc6db5'
PINS = {
    str(OUTPUT / 'captured_metadata_projection.json'): '320be42df4b8ea0bfbd78bc748a12208249c3b3fe671294d1b0c566d6d774e09',
    str(OUTPUT / 'capture_receipt.json'): 'f6b234839f7d05fc563095c82cde99dff56d2cffc380733b6e299f1d88deb6ac',
    str(ROSTER / 'completion.json'): 'f3e3f69d3e6b3c175cfea86b5400cd60c97fb60018ff1eb8e20c796ec055b70f',
    str(ROSTER / 'event_rosters.json'): 'dc7d1fd4bbaacff6458b1d44bbe99656d6264c350b2913fad10dda115298632e',
}
RC = (0x1, 0x8082, 0x800000000000808a, 0x8000000080008000, 0x808b,
      0x80000001, 0x8000000080008081, 0x8000000000008009, 0x8a, 0x88,
      0x80008009, 0x8000000a, 0x8000808b, 0x800000000000008b,
      0x8000000000008089, 0x8000000000008003, 0x8000000000008002,
      0x8000000000000080, 0x800a, 0x800000008000000a, 0x8000000080008081,
      0x8000000000008080, 0x80000001, 0x8000000080008008)
ROTATION = (0, 1, 62, 28, 27, 36, 44, 6, 55, 20, 3, 10, 43, 25, 39,
            41, 45, 15, 21, 8, 18, 2, 61, 56, 14)
MASK = (1 << 64) - 1
ADAPTERS = {
    'UmaCtfAdapter v1.0.0': '0xCB1822859cEF82Cd2Eb4E6276C7916e692995130',
    'UmaCtfAdapter v2.0.0': '0x6A9D222616C90FcA5754cd1333cFD9b7fb6a4F74',
    'UmaCtfAdapter v3.1.0': '0x157Ce2d672854c848c9b79C49a8Cc6cc89176a49',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(payload):
    return sha256(payload).hexdigest()


def rotate(value, amount):
    return ((value << amount) | (value >> (64 - amount if amount else 64))) & MASK


def keccak256(payload):
    padding = 136 - len(payload) % 136
    payload += b'\x81' if padding == 1 else b'\x01' + bytes(padding - 2) + b'\x80'
    state = [0] * 25
    for position in range(0, len(payload), 136):
        for index in range(17):
            state[index] ^= int.from_bytes(payload[position + index * 8:position + index * 8 + 8], 'little')
        for constant in RC:
            column = [state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20] for x in range(5)]
            delta = [column[(x - 1) % 5] ^ rotate(column[(x + 1) % 5], 1) for x in range(5)]
            for x in range(5):
                for y in range(5):
                    state[x + 5 * y] ^= delta[x]
            moved = [0] * 25
            for x in range(5):
                for y in range(5):
                    moved[y + 5 * ((2 * x + 3 * y) % 5)] = rotate(state[x + 5 * y], ROTATION[x + 5 * y])
            for x in range(5):
                for y in range(5):
                    state[x + 5 * y] = moved[x + 5 * y] ^ ((~moved[(x + 1) % 5 + 5 * y]) & moved[(x + 2) % 5 + 5 * y])
            state[0] ^= constant
    return b''.join(value.to_bytes(8, 'little') for value in state)[:32]


def fixture_checks():
    vectors = [
        (b'', 'c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470'),
        (b'abc', '4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45'),
    ]
    for value, expected in vectors:
        require(keccak256(value).hex() == expected, 'Keccak known-answer vector failed')
    require(keccak256(b'transfer(address,uint256)')[:4].hex() == 'a9059cbb', 'Known ERC20 selector failed')
    return ['keccak_empty_vector', 'keccak_abc_vector', 'erc20_transfer_selector']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--verify-existing', action='store_true')
    args = parser.parse_args()
    tests = fixture_checks()
    values = {}
    for name, expected in PINS.items():
        payload = Path(name).read_bytes()
        require(digest(payload) == expected, 'Bound input changed: ' + name)
        values[name] = json.loads(payload)
    projection = values[str(OUTPUT / 'captured_metadata_projection.json')]
    capture = values[str(OUTPUT / 'capture_receipt.json')]
    require(digest(canonical(projection)) == capture['canonical_projection_sha256'], 'Projection no longer matches the successful capture')
    event, = [row for row in values[str(ROSTER / 'event_rosters.json')] if row['event_date_et'] == '2026-11-24']
    contract, = [row for row in event['contracts'] if row['market_id'] == projection['id']]
    require(projection['conditionId'] == contract['condition_id'] and projection['slug'] == contract['market_slug'], 'Exact contract identity mismatch')
    require(event['operative_clause_sha256'] == RULE, 'Unexpected original rule family')
    operative = ' '.join(projection['description'].partition('\n\n')[0].split())
    require(digest(operative.encode()) == RULE, 'Current operative clause differs from the captured rule family')
    question = projection['questionID']
    require(re.fullmatch(r'0x[0-9a-f]{64}', question) is not None, 'Malformed question locator')
    bindings = []
    for name, adapter in ADAPTERS.items():
        packed = bytes.fromhex(adapter[2:]) + bytes.fromhex(question[2:]) + (2).to_bytes(32, 'big')
        condition = '0x' + keccak256(packed).hex()
        bindings.append({'documented_adapter': name, 'address': adapter, 'computed_standard_ctf_condition_id': condition,
                         'matches_bound_condition': condition == projection['conditionId']})
    matches = [row for row in bindings if row['matches_bound_condition']]
    require(not matches, 'Binding result changed; this stopping-point receipt requires review')
    finding = {
        'market_id': projection['id'], 'condition_id': projection['conditionId'], 'question_id': question,
        'operative_clause_sha256': RULE,
        'operative_clause_unchanged': True,
        'extra_paragraphs': ['Binance BTC/USDT Close with 1m and Candles settings', 'Excludes other exchanges and pairs', 'Precision follows source decimal places'],
        'extra_paragraphs_specify_1159_or_1200_open': False,
        'metadata_created_at': projection['createdAt'], 'metadata_updated_at': projection['updatedAt'],
        'metadata_timestamps_are_authenticated_original_uma_request_times': False,
        'request_transaction_locator': None, 'clarification_transaction_locator': None,
        'standard_ctf_binding_formula': 'keccak256(abi.encodePacked(oracle_address, question_id, uint256(2)))',
        'official_registry_adapter_checks': bindings,
        'authoritative_adapter_binding_established': False,
        'direct_ancillary_call_performed': False,
        'smallest_next_required_evidence': 'An exact original condition-preparation/request record that binds this condition, question ID and actual oracle/adapter, including canonical block and transaction identity. Only then project original ancillary text and creator-authorized clarification timestamps; do not query proposed prices or payouts.',
        'stopping_point': 'The exact Gamma question ID is now known, but none of the three published UMA adapter addresses reproduce this condition under the standard CTF formula. Do not guess an adapter or call a generic getQuestion endpoint.',
        'limits': ['No complete template lineage or operational candle choice is authenticated.', 'A mismatch under the standard CTF formula does not identify an alternative deployment or prove the market uses another architecture.', 'The capture is a later current-metadata projection; its description and timestamps are not a cryptographic historical snapshot.'],
        'primary_sources': [
            'https://docs.polymarket.com/api-reference/markets/get-market-by-id',
            'https://docs.polymarket.com/resources/contracts#resolution-contracts',
            'https://github.com/Polymarket/uma-ctf-adapter/blob/main/src/UmaCtfAdapter.sol',
            'https://github.com/Polymarket/uma-ctf-adapter/blob/main/src/interfaces/IUmaCtfAdapter.sol',
            'https://github.com/Polymarket/uma-ctf-adapter/blob/main/src/mixins/BulletinBoard.sol',
            'https://raw.githubusercontent.com/Polymarket/conditional-tokens-contracts/a927b5a52cf9ace712bf1b5fe1d92bf76399e692/contracts/CTHelpers.sol',
        ],
    }
    code = Path(__file__).resolve()
    report_name = 'rule_locator_findings.json'
    if args.verify_existing:
        receipt = json.loads((OUTPUT / 'completion.json').read_bytes())
        require(receipt['runner_sha256'] == digest(code.read_bytes()) and receipt['input_files_sha256'] == PINS, 'Stored code/input binding mismatch')
        for name, expected in receipt['files_sha256'].items():
            require(digest((OUTPUT / name).read_bytes()) == expected, 'Stored artifact hash mismatch')
        require(json.loads((OUTPUT / report_name).read_bytes()) == finding, 'Offline findings differ on replay')
        print(json.dumps({'verified': True, 'known_answer_checks': len(tests), 'matched_adapter_bindings': len(matches)}))
        return
    require(not (OUTPUT / 'completion.json').exists(), 'Receipt exists; use --verify-existing')
    (OUTPUT / report_name).write_bytes(canonical(finding) + b'\n')
    receipt = {
        'state': 'exact_question_locator_found_operational_candle_and_adapter_link_unverified',
        'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(code), 'runner_sha256': digest(code.read_bytes()),
        'input_files_sha256': PINS,
        'files_sha256': {name: digest((OUTPUT / name).read_bytes()) for name in ['captured_metadata_projection.json', 'capture_receipt.json', report_name]},
        'known_answer_checks': tests, 'exact_bound_market_projections': 1,
        'documented_adapter_candidates_checked_offline': 3, 'matched_standard_ctf_bindings': 0,
        'network_calls_by_offline_verifier': 0, 'prior_metadata_attempts_recorded': 2,
        'prior_successful_metadata_responses': 1, 'clarification_endpoint_requeries': 0,
        'chain_rpc_calls': 0, 'raw_response_body_saved': False,
        'actual_outcomes_or_candle_closes_materialized': False, 'settlement_key_selected': None,
        'strategy_evaluations': 0, 'model_calls': 0, 'orders': 0,
    }
    (OUTPUT / 'completion.json').write_bytes(canonical(receipt) + b'\n')
    print(json.dumps({'state': receipt['state'], 'completion_sha256': digest((OUTPUT / 'completion.json').read_bytes()), 'matched_adapter_bindings': 0}))


if __name__ == '__main__':
    main()
