from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUTPUT = ROOT / 'polymarket_ctf_payout_intake_rehearsal_20261126'
POSITION_SOURCE = ROOT / 'polymarket_ctf_position_slot_bindings_20261126'
PREPARATION_SOURCE = ROOT / 'polymarket_condition_preparation_alternative_20261126'
POSITION_RUNNER = HERE / '101_bind_polymarket_ctf_position_slots.py'
POSITION = runpy.run_path(str(POSITION_RUNNER))
KECCAK = POSITION['KECCAK']
CTF = POSITION['CTF']
CHAIN_ID = 137
MAX_UINT = (1 << 256) - 1
RESOLUTION_SIGNATURE = b'ConditionResolution(bytes32,address,bytes32,uint256,uint256[])'
RESOLUTION_TOPIC = '0x' + KECCAK(RESOLUTION_SIGNATURE).hex()
CONTRACT_SOURCE = 'https://raw.githubusercontent.com/Polymarket/conditional-tokens-contracts/a927b5a52cf9ace712bf1b5fe1d92bf76399e692/contracts/ConditionalTokens.sol'
CONTRACT_SHA256 = '89f8ca9fd646044e22036c96fe04f7c5e78b7c4a628aa0bbf2abccacfcc84a08'
ABI_SPEC = 'https://docs.soliditylang.org/en/latest/abi-spec.html'


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def verify_sha256(value):
    require(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None,
            'missing_evidence_sha256')
    require(value != '0' * 64, 'empty_evidence_sha256')
    return value


def sha(data):
    return sha256(data).hexdigest()


def json_sha(value):
    return sha(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())


def sized_hex(value, width):
    require(isinstance(value, str) and re.fullmatch(fr'0x[0-9A-Fa-f]{{{2 * width}}}', value) is not None,
            'invalid_hex_field')
    return value.lower()


def as_uint(value):
    require(type(value) is int and 0 <= value <= MAX_UINT, 'uint256_overflow_or_invalid')
    return value


def word(value):
    return as_uint(value).to_bytes(32, 'big')


def rpc_uint(value):
    require(isinstance(value, str) and re.fullmatch(r'0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})', value) is not None,
            'invalid_rpc_quantity')
    return int(value, 16)


def strict_utc(value):
    require(isinstance(value, datetime) and value.utcoffset() == timedelta(0), 'expected_utc_datetime')
    return value


def condition_id_for(oracle, question):
    oracle_bytes = bytes.fromhex(sized_hex(oracle, 20)[2:])
    question_bytes = bytes.fromhex(sized_hex(question, 32)[2:])
    return '0x' + KECCAK(oracle_bytes + question_bytes + word(2)).hex()


def normalize_log(raw):
    require(raw.get('removed') is False, 'log_removed_or_unconfirmed')
    topics = raw['topics']
    require(isinstance(topics, (tuple, list)) and len(topics) == 4, 'invalid_topic_count')
    return {
        'address': sized_hex(raw['address'], 20),
        'topics': [sized_hex(topic, 32) for topic in topics],
        'data': sized_hex(raw['data'], 5 * 32),
        'block_number': rpc_uint(raw['blockNumber']),
        'block_hash': sized_hex(raw['blockHash'], 32),
        'transaction_hash': sized_hex(raw['transactionHash'], 32),
        'transaction_index': rpc_uint(raw['transactionIndex']),
        'log_index': rpc_uint(raw['logIndex']),
    }


def check_canonical_and_availability(raw, log, proof, next_cutoff_utc):
    certificate_hashes = tuple(verify_sha256(proof[key]) for key in (
        'canonical_header_evidence_sha256', 'receipt_inclusion_evidence_sha256',
        'availability_evidence_sha256', 'raw_log_evidence_sha256'))
    require(len(set(certificate_hashes)) == len(certificate_hashes), 'independent_evidence_references_missing')
    require(proof['chain_id'] == CHAIN_ID and type(proof['chain_id']) is int, 'wrong_chain')
    require(as_uint(proof['block_number']) == log['block_number']
            and sized_hex(proof['block_hash'], 32) == log['block_hash'], 'canonical_header_mismatch')
    log_digest = json_sha(log)
    require(proof['verified_log_projection_sha256'] == log_digest, 'receipt_log_mismatch')
    block_time = strict_utc(proof['block_timestamp_utc'])
    require(block_time.microsecond == 0, 'expected_whole_second_block_time')
    if 'blockTimestamp' in raw:
        require(rpc_uint(raw['blockTimestamp']) == int(block_time.timestamp()), 'log_timestamp_mismatch')
    log_available = strict_utc(proof['log_available_at_utc'])
    canonical_available = strict_utc(proof['canonicality_available_at_utc'])
    cutoff = strict_utc(next_cutoff_utc)
    require(block_time <= min(log_available, canonical_available), 'evidence_predates_block')
    usable_at = max(log_available, canonical_available)
    require(usable_at < cutoff, 'resolution_evidence_not_available_before_next_cutoff')
    return block_time, usable_at, log_digest, certificate_hashes


def check_preparation(log, preparation, block_time):
    verify_sha256(preparation['preparation_evidence_sha256'])
    preparation_height = as_uint(preparation['block_number'])
    preparation_index = as_uint(preparation['log_index'])
    require(block_time >= strict_utc(preparation['block_timestamp_utc']), 'resolution_predates_preparation')
    require((log['block_number'], log['log_index']) > (preparation_height, preparation_index),
            'resolution_not_after_preparation')
    if log['block_number'] == preparation_height:
        require(log['block_hash'] == sized_hex(preparation['block_hash'], 32)
                and block_time == preparation['block_timestamp_utc'], 'same_height_preparation_mismatch')
    condition = sized_hex(preparation['condition_id'], 32)
    oracle = sized_hex(preparation['oracle'], 20)
    question = sized_hex(preparation['question_id'], 32)
    require(preparation['outcome_slot_count'] == 2 and type(preparation['outcome_slot_count']) is int,
            'preparation_not_binary')
    require(condition_id_for(oracle, question) == condition, 'wrong_condition_preimage')
    require(log['topics'] == [RESOLUTION_TOPIC, condition, '0x' + '0' * 24 + oracle[2:], question],
            'unexpected_resolution_topics')
    return condition


def position_binding(row, binding_digest):
    digest = verify_sha256(binding_digest)
    condition = sized_hex(row['condition_id'], 32)
    require(row['status'] == 'unique_root_ctf_position_id_match', 'missing_unique_root_position')
    collateral = sized_hex(row['collateral_address'], 20)
    require(POSITION['COLLATERALS'].get(row['collateral_symbol']) == collateral, 'unknown_collateral_identity')
    yes_slot = row['yes_payout_slot_index']
    no_slot = row['no_payout_slot_index']
    require(type(yes_slot) is int and yes_slot in (0, 1) and type(no_slot) is int and no_slot == 1 - yes_slot,
            'wrong_binary_slots')
    collections = tuple(POSITION['collection_id_at_root'](condition, mask) for mask in (1, 2))
    require(row['collection_ids_in_slot_order'] == ['0x' + item.hex() for item in collections],
            'not_root_singletons')
    ids = tuple(POSITION['position_id'](collateral, item) for item in collections)
    require(ids == tuple(row['checked_position_ids_in_slot_order'][row['collateral_symbol']])
            and (ids[yes_slot], ids[no_slot]) == (row['yes_asset_id'], row['no_asset_id'])
            and len(set(ids)) == 2, 'wrong_position_ids')
    return condition, collateral, ids, yes_slot, digest


def decode_payouts(data):
    raw = bytes.fromhex(data[2:])
    words = tuple(int.from_bytes(raw[offset:offset + 32], 'big') for offset in range(0, len(raw), 32))
    require(words[:3] == (2, 64, 2), 'invalid_binary_payout_abi_head_or_length')
    payouts = words[3:]
    denominator = as_uint(sum(payouts))
    require(denominator > 0, 'all_zero_payout')
    return payouts, denominator


def verify_payout_intake(raw, proof, preparation, position_row, position_evidence_sha256,
                         balance_base_units_by_asset, next_cutoff_utc):
    log = normalize_log(raw)
    require(log['address'] == CTF, 'unexpected_ctf_emitter')
    block_time, usable_at, log_digest, certificate_hashes = check_canonical_and_availability(
        raw, log, proof, next_cutoff_utc)
    condition = check_preparation(log, preparation, block_time)
    bound_condition, collateral, assets, yes_slot, bound_digest = position_binding(position_row, position_evidence_sha256)
    require(bound_condition == condition, 'wrong_position_condition')
    payouts, denominator = decode_payouts(log['data'])
    require(isinstance(balance_base_units_by_asset, dict) and set(balance_base_units_by_asset) <= set(assets),
            'foreign_or_nonmapping_balance')
    stakes = tuple(as_uint(balance_base_units_by_asset.get(asset, 0)) for asset in assets)
    per_position = tuple(as_uint(stake * payout) // denominator
                         for stake, payout in zip(stakes, payouts, strict=True))
    return {
        'status': 'protocol_payout_entitlement_only',
        'condition_id': condition,
        'ctf_contract': CTF,
        'chain_id': CHAIN_ID,
        'asset_ids_in_slot_order': list(assets),
        'yes_slot': yes_slot,
        'root_singleton_index_masks': [1, 2],
        'payout_numerators_in_slot_order': list(payouts),
        'payout_denominator': denominator,
        'payout_kind': 'one_hot' if 0 in payouts else 'fractional_split',
        'position_balance_base_units_in_slot_order': list(stakes),
        'entitlement_base_units_in_slot_order': list(per_position),
        'total_entitlement_collateral_base_units': as_uint(sum(per_position)),
        'entitlement_collateral': position_row['collateral_symbol'],
        'entitlement_collateral_address': collateral,
        'block_hash': log['block_hash'],
        'block_number': log['block_number'],
        'resolution_block_timestamp_utc': block_time.isoformat(),
        'log_available_at_utc': proof['log_available_at_utc'].isoformat(),
        'canonicality_available_at_utc': proof['canonicality_available_at_utc'].isoformat(),
        'resolution_usable_at_utc': usable_at.isoformat(),
        'next_cutoff_utc': next_cutoff_utc.isoformat(),
        'redemption_at_utc': None,
        'credited_cash_asset': None,
        'credited_cash_base_units': None,
        'cash_available_at_utc': None,
        'resolution_log_projection_sha256': log_digest,
        'canonical_header_evidence_sha256': certificate_hashes[0],
        'receipt_inclusion_evidence_sha256': certificate_hashes[1],
        'availability_evidence_sha256': certificate_hashes[2],
        'raw_log_evidence_sha256': certificate_hashes[3],
        'preparation_evidence_sha256': preparation['preparation_evidence_sha256'],
        'position_evidence_sha256': bound_digest,
    }


def fixture_row(condition):
    collateral = POSITION['COLLATERALS']['USDC.e']
    collections = tuple(POSITION['collection_id_at_root'](condition, mask) for mask in (1, 2))
    assets = tuple(POSITION['position_id'](collateral, item) for item in collections)
    return {'condition_id': condition, 'status': 'unique_root_ctf_position_id_match',
            'collateral_address': collateral, 'collateral_symbol': 'USDC.e',
            'yes_payout_slot_index': 0, 'no_payout_slot_index': 1,
            'yes_asset_id': assets[0], 'no_asset_id': assets[1],
            'collection_ids_in_slot_order': ['0x' + item.hex() for item in collections],
            'checked_position_ids_in_slot_order': {'USDC.e': assets}}


def artificial_checks():
    timestamp = datetime(2000, 1, 1, tzinfo=UTC)
    oracle, question = '0x' + '11' * 20, '0x' + '22' * 32
    condition = condition_id_for(oracle, question)
    row = fixture_row(condition)
    assets = (row['yes_asset_id'], row['no_asset_id'])
    preparation = {'condition_id': condition, 'oracle': oracle, 'question_id': question, 'block_hash': '0x' + '99' * 32,
                   'outcome_slot_count': 2, 'block_number': 10, 'log_index': 1, 'block_timestamp_utc': timestamp,
                   'preparation_evidence_sha256': sha(b'artificial preparation')}
    raw = {'address': CTF, 'blockNumber': '0xb', 'blockHash': '0x' + '33' * 32, 'transactionIndex': '0x2',
           'transactionHash': '0x' + '44' * 32, 'logIndex': '0x3', 'removed': False,
           'topics': [RESOLUTION_TOPIC, condition, '0x' + '0' * 24 + oracle[2:], question]}
    block_time = timestamp + timedelta(seconds=2)
    proof = {'chain_id': CHAIN_ID, 'block_number': 11, 'block_hash': raw['blockHash'],
             'block_timestamp_utc': block_time, 'log_available_at_utc': timestamp + timedelta(seconds=4),
             'canonicality_available_at_utc': timestamp + timedelta(seconds=6)}
    for name in ('canonical_header', 'receipt_inclusion', 'availability', 'raw_log'):
        proof[name + '_evidence_sha256'] = sha(('artificial ' + name).encode())
    cutoff = timestamp + timedelta(seconds=7)

    def evaluate(payouts=(1, 0), raw_changes=None, proof_changes=None, prep_changes=None,
                 row_changes=None, stakes=None, clock=cutoff, abi_prefix=(2, 64, 2), bind_log=True):
        data = '0x' + b''.join(map(word, (*abi_prefix, *payouts))).hex()
        message = {**raw, 'data': data, **(raw_changes or {})}
        certificate = {**proof, **(proof_changes or {})}
        if bind_log:
            certificate['verified_log_projection_sha256'] = json_sha(normalize_log(message))
        return verify_payout_intake(message, certificate, {**preparation, **(prep_changes or {})},
                                    {**row, **(row_changes or {})}, sha(b'artificial position evidence'),
                                    dict(zip(assets, (5, 3), strict=True)) if stakes is None else stakes, clock)

    yes = evaluate((1, 0))
    no = evaluate((0, 7))
    split = evaluate((1, 1))
    uneven = evaluate((2, 1))
    dust = evaluate((1, 1), stakes=dict.fromkeys(assets, 1))
    empty = evaluate(stakes={})
    accepted = {
        'yes_vector': yes['entitlement_base_units_in_slot_order'] == [5, 0],
        'no_vector_nonunit_numerator': no['entitlement_base_units_in_slot_order'] == [0, 3],
        'equal_split_preserved': split['payout_numerators_in_slot_order'] == [1, 1]
        and split['entitlement_base_units_in_slot_order'] == [2, 1] and split['payout_kind'] == 'fractional_split',
        'uneven_split_preserved': uneven['payout_denominator'] == 3
        and uneven['entitlement_base_units_in_slot_order'] == [3, 1],
        'per_position_floor_precedes_total': dust['total_entitlement_collateral_base_units'] == 0,
        'zero_balances': empty['total_entitlement_collateral_base_units'] == 0,
        'canonicality_clock_later_than_receipt': yes['resolution_usable_at_utc'] == proof['canonicality_available_at_utc'].isoformat(),
        'cash_and_redemption_unknown': all(yes[key] is None for key in (
            'redemption_at_utc', 'credited_cash_asset', 'credited_cash_base_units', 'cash_available_at_utc')),
    }
    require(all(accepted.values()), 'unexpected_positive_artificial_result')
    wrong_topic = '0x' + 'aa' * 32
    rejection_fixtures = [
        ('all_zero_payout', {'payouts': (0, 0)}),
        ('invalid_binary_payout_abi_head_or_length', {'abi_prefix': (3, 64, 2)}),
        ('invalid_binary_payout_abi_head_or_length', {'abi_prefix': (2, 96, 2)}),
        ('invalid_binary_payout_abi_head_or_length', {'abi_prefix': (2, 64, 3)}),
        ('invalid_hex_field', {'payouts': (1, 0, 0)}),
        ('invalid_hex_field', {'raw_changes': {'data': '0x01'}}),
        ('invalid_rpc_quantity', {'raw_changes': {'logIndex': '0x03'}}),
        ('log_removed_or_unconfirmed', {'raw_changes': {'removed': True}}),
        ('log_removed_or_unconfirmed', {'raw_changes': {'removed': None}}),
        ('invalid_topic_count', {'raw_changes': {'topics': raw['topics'][:3]}}),
        ('unexpected_resolution_topics', {'raw_changes': {'topics': [wrong_topic, *raw['topics'][1:]]}}),
        ('unexpected_resolution_topics', {'raw_changes': {'topics': [*raw['topics'][:2], wrong_topic, question]}}),
        ('unexpected_resolution_topics', {'raw_changes': {'topics': [*raw['topics'][:3], wrong_topic]}}),
        ('unexpected_ctf_emitter', {'raw_changes': {'address': oracle}}),
        ('wrong_condition_preimage', {'prep_changes': {'question_id': wrong_topic}}),
        ('canonical_header_mismatch', {'proof_changes': {'block_hash': wrong_topic}}),
        ('canonical_header_mismatch', {'proof_changes': {'block_number': 12}}),
        ('log_timestamp_mismatch', {'raw_changes': {'blockTimestamp': '0x1'}}),
        ('wrong_chain', {'proof_changes': {'chain_id': 1}}),
        ('receipt_log_mismatch', {'proof_changes': {'verified_log_projection_sha256': '1' * 64}, 'bind_log': False}),
        ('missing_evidence_sha256', {'proof_changes': {'receipt_inclusion_evidence_sha256': None}}),
        ('independent_evidence_references_missing', {'proof_changes': {
            'availability_evidence_sha256': proof['receipt_inclusion_evidence_sha256']}}),
        ('resolution_not_after_preparation', {'prep_changes': {'block_number': 12}}),
        ('same_height_preparation_mismatch', {'prep_changes': {'block_number': 11}}),
        ('evidence_predates_block', {'proof_changes': {'log_available_at_utc': timestamp}}),
        ('expected_utc_datetime', {'proof_changes': {'log_available_at_utc': timestamp.replace(tzinfo=None)}}),
        ('resolution_evidence_not_available_before_next_cutoff', {'clock': proof['canonicality_available_at_utc']}),
        ('resolution_evidence_not_available_before_next_cutoff', {'proof_changes': {'log_available_at_utc': cutoff}}),
        ('wrong_binary_slots', {'row_changes': {'yes_payout_slot_index': 1}}),
        ('not_root_singletons', {'row_changes': {'collection_ids_in_slot_order': [wrong_topic, wrong_topic]}}),
        ('wrong_position_ids', {'row_changes': {'yes_asset_id': row['no_asset_id']}}),
        ('foreign_or_nonmapping_balance', {'stakes': {'0': 1}}),
        ('uint256_overflow_or_invalid', {'stakes': {assets[0]: True}}),
        ('uint256_overflow_or_invalid', {'stakes': {assets[0]: -1}}),
        ('uint256_overflow_or_invalid', {'payouts': (MAX_UINT, 1)}),
        ('uint256_overflow_or_invalid', {'payouts': (2, 0), 'stakes': {assets[0]: MAX_UINT}}),
        ('uint256_overflow_or_invalid', {'payouts': (1, 1), 'stakes': dict.fromkeys(assets, MAX_UINT + 1)}),
    ]
    rejected = []
    for expected_error, arguments in rejection_fixtures:
        try:
            evaluate(**arguments)
        except ValueError as error:
            require(str(error) == expected_error, f'wrong_rejection: {error}, expected {expected_error}')
            rejected.append(expected_error)
        else:
            raise ValueError(f'expected_rejection: {expected_error}')
    return {'scope': 'artificial inputs only', 'accepted_checks': accepted, 'rejected_fixture_statuses': rejected,
            'accepted_count': len(accepted), 'rejection_count': len(rejected),
            'examples': {'yes': yes, 'no': no, 'equal_split': split, 'uneven_split': uneven, 'odd_unit_rounding': dust}}


def identity_readiness(input_hashes):
    rows = POSITION['bound'](POSITION_SOURCE, 'position_slot_bindings.json', input_hashes)
    view = POSITION['bound'](POSITION_SOURCE, 'pure_ctf_view_check.json', input_hashes)
    saved_preparation = POSITION['bound'](PREPARATION_SOURCE, 'alternative_lookup.json', input_hashes)
    position_path = POSITION_SOURCE / 'position_slot_bindings.json'
    preparation_path = PREPARATION_SOURCE / 'alternative_lookup.json'
    position_digest = input_hashes[str(position_path)]
    conditions = [position_binding(row, position_digest)[0] for row in rows]
    require(len(conditions) == len(set(conditions)) == 55, 'mismatched_position_identity_coverage')
    require(len({row[key] for row in rows for key in ('yes_asset_id', 'no_asset_id')}) == 110,
            'repeated_position_token_identity')
    preparation, = saved_preparation['decoded_preparations']
    header = saved_preparation['preparation_block_header']
    condition = preparation['condition_id']
    require(preparation['ctf_preimage_verified'] is True and preparation['outcome_slot_count'] == 2
            and saved_preparation['condition_id'] == condition == condition_id_for(preparation['oracle'], preparation['question_id'])
            and preparation['block_hash'] == sized_hex(header['hash'], 32)
            and preparation['block_number'] == rpc_uint(header['number']), 'unbound_preparation_identity')
    require(condition in conditions and view['condition_id'] == condition
            and view['status'] == 'four_pure_ctf_identity_views_verified', 'unmatched_preparation_or_pure_views')
    return {'position_conditions_rechecked': len(conditions), 'position_tokens_rechecked': 2 * len(conditions),
            'positions_by_backing_symbol': dict(Counter(row['collateral_symbol'] for row in rows)),
            'yes_slot_counts': dict(Counter(row['yes_payout_slot_index'] for row in rows)),
            'joint_oracle_question_and_root_position_identity_count': 1,
            'remaining_without_bound_preparation': len(conditions) - 1,
            'joined_condition': {**preparation, 'block_timestamp_utc':
                                 datetime.fromtimestamp(rpc_uint(header['timestamp']), UTC).isoformat(),
                                 'preparation_evidence_sha256': input_hashes[str(preparation_path)]},
            'actual_resolution_logs_read': 0, 'actual_redeem_or_cash_credits_read': 0,
            'actual_payout_entitlements_computed': 0}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    input_hashes = {}
    position_receipt = json.loads((POSITION_SOURCE / 'completion.json').read_text())
    require(sha(POSITION_RUNNER.read_bytes()) == position_receipt['runner_sha256'], 'changed_position_runner')
    for filename, digest in position_receipt['dependency_sha256'].items():
        require(sha(Path(filename).read_bytes()) == digest, 'changed_position_dependency')
        input_hashes[filename] = digest
    input_hashes[str(POSITION_RUNNER)] = position_receipt['runner_sha256']
    POSITION['HELPER']['fixture_checks']()
    readiness = identity_readiness(input_hashes)
    fixtures = artificial_checks()
    with TemporaryDirectory(dir=ROOT) as staging:
        directory = Path(staging) / OUTPUT.name
        directory.mkdir()
        digests = {}
        for name, contents in (('artificial_checks.json', fixtures), ('identity_readiness.json', readiness)):
            raw = (json.dumps(contents, indent=2, sort_keys=True) + '\n').encode()
            (directory / name).write_bytes(raw)
            digests[name] = sha(raw)
        receipt = {'status': 'payout_intake_rehearsed_on_artificial_inputs',
                   'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                   'runner_sha256': sha(Path(__file__).read_bytes()), 'input_files_sha256': input_hashes,
                   'files_sha256': digests, 'resolution_abi_topic': RESOLUTION_TOPIC,
                   'contract_source': CONTRACT_SOURCE, 'contract_source_sha256': CONTRACT_SHA256, 'abi_spec': ABI_SPEC,
                   'synthetic_acceptance_checks': fixtures['accepted_count'],
                   'synthetic_rejection_checks': fixtures['rejection_count'],
                   'real_condition_slot_identities_rechecked': readiness['position_conditions_rechecked'],
                   'real_oracle_question_bindings_rechecked': readiness['joint_oracle_question_and_root_position_identity_count'],
                   'real_resolution_logs_read': 0, 'real_redemption_or_cash_credits_read': 0, 'model_calls': 0,
                   'orders_sent': 0, 'market_pnl_simulated': False,
                   'external_evidence_boundary': [
                       'Independent canonical-header, successful receipt inclusion, and actual availability evidence must be authenticated upstream. The verifier checks their projections, digest references, identity and time joins, not the truth of supplied certificates.',
                       'The SHA-256 of normalized RPC log fields binds the exact emitter, ABI topics and data, block, transaction and log coordinates. The external receipt authority must compute that same digest independently.',
                       'Eligibility uses the later of observed log availability and observed canonicality, strictly before the next decision cutoff. The block timestamp is a lower bound, never evidence of real-time availability.',
                       'The computation mirrors one holder redeeming aggregate balances for exact root singleton ERC-1155 positions. It establishes protocol collateral entitlement only. Redemption, wrapping, fees, credits and usable cash clocks require separate evidence.',
                   ]}
        (directory / 'completion.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
        directory.rename(OUTPUT)
    print(f"artificial_checks={fixtures['accepted_count'] + fixtures['rejection_count']} "
          f"position_conditions={readiness['position_conditions_rechecked']} real_resolution_logs=0")


if __name__ == '__main__':
    main()
