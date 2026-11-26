from collections import Counter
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
IDENTITY_CODE = HERE / '101_bind_polymarket_ctf_position_slots.py'
POSITIONS = runpy.run_path(str(IDENTITY_CODE))
CHAIN = POSITIONS['CHAIN']
ROOT = POSITIONS['ROOT']
OUTPUT = ROOT / 'polymarket_nov21_24_redemption_route_metadata_20261126'
BOUNDARIES = ROOT / 'polymarket_nov21_24_precutoff_creator_updates_recovery_20261126'
REGISTRY = ROOT / 'polymarket_nov21_24_ctf_payout_identity_registry_20261126'
PAYOUT = ROOT / 'polymarket_ctf_payout_intake_rehearsal_20261126'
PAIRED = ROOT / 'polymarket_paired_cash_ledger_rehearsal_20261126'
STANDARD = '0xada100db00ca00073811820692005400218fce1f'
NEGATIVE = '0xada2005600dec949baf300f4c6120000bdb6eaab'
PUSD = POSITIONS['COLLATERALS']['pUSD']
USDCE = POSITIONS['COLLATERALS']['USDC.e']
CTF = POSITIONS['CTF']
IMPLEMENTATION_SLOT = '0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc'
RPC = CHAIN['RPC']
CHAIN_SOURCE = 'https://sourcify.dev/server/v2/contract/137'
REDEEM_TOPIC = 'PositionsRedeemed(address,bytes32,uint256[],uint256)'
DATES = tuple(f'2026-11-{day}' for day in range(21, 25))


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(body):
    return sha256(body).hexdigest()


def hex_bytes(value):
    require(isinstance(value, str) and re.fullmatch(r'0x(?:[0-9a-fA-F]{2})*', value) is not None, 'Malformed hex metadata')
    return bytes.fromhex(value[2:])


def addr_word(value):
    raw = hex_bytes(value)
    require(len(raw) == 32 and raw[:12] == bytes(12) and raw[12:] != bytes(20), 'Malformed nonzero address word')
    return '0x' + raw[12:].hex()


def value_word(value):
    raw = hex_bytes(value)
    require(len(raw) == 32, 'Malformed uint word')
    return int.from_bytes(raw, 'big')


def abi_calldata(signature, *arguments):
    return '0x' + (POSITIONS['KECCAK'](signature.encode())[:4] + b''.join(arguments)).hex()


def call_item(address, signature, block, *arguments):
    return 'eth_call', [{'to': address, 'data': abi_calldata(signature, *arguments)}, block]


def encoded_address(address):
    return bytes(12) + POSITIONS['sized_hex'](address, 20)


def rpc_batch(pairs, attempts):
    require(1 <= len(pairs) <= 3, 'Overly broad metadata batch')
    require({method for method, _ in pairs} <= {'eth_chainId', 'eth_getBlockByNumber', 'eth_getCode', 'eth_getStorageAt', 'eth_call'},
            'Unexpected metadata endpoint method')
    tokens = [{'id': index, 'jsonrpc': '2.0', 'method': method, 'params': params}
              for index, (method, params) in enumerate(pairs)]
    if attempts:
        sleep(0.32)
    result = CHAIN['request'](RPC, tokens, attempts)
    require(isinstance(result, list) and len(result) == len(tokens) and not any('error' in entry for entry in result),
            'Metadata RPC request incomplete or unavailable')
    returned = {row['id']: row['result'] for row in result}
    require(set(returned) == set(range(len(tokens))), 'RPC result metadata batch mismatch')
    return tuple(returned[index] for index in range(len(tokens)))


def exact_source(address, sourcepath, attempts):
    url = f'{CHAIN_SOURCE}/{address}?fields=deployment,sources,runtimeBytecode'
    report = CHAIN['request'](url, None, attempts)
    require(report['address'].lower() == address and report['runtimeMatch'] in {'exact_match', 'match'},
            'No verified runtime source at this deployment')
    source = report['sources'][sourcepath]['content']
    code = hex_bytes(report['runtimeBytecode']['onchainBytecode'])
    require(source and len(code) > 0, 'Verified-source response incomplete')
    return source, {'deployment_address': address, 'verified_source_path': sourcepath, 'verification_url': url,
                    'runtime_source_verification': report['runtimeMatch'], 'deployment': report['deployment'],
                    'runtime_bytecode_sha256': sha(code), 'root_source_sha256': sha(source.encode()),
                    'source_response_sha256': attempts[-1]['response_sha256']}


def source_assertions(standard, negative, tokens):
    event = re.search(r'event\s+PositionsRedeemed\s*\((.*?)\)\s*;', standard, re.S)
    require(event is not None, 'Deployed adapter receipt event not found')
    signature = ','.join(part.strip().split()[0] for part in event.group(1).split(','))
    require(f'PositionsRedeemed({signature})' == REDEEM_TOPIC, 'Redemption event signature differs')
    redeem = standard.split('function redeemPositions(', 1)[1].split('emit PositionsRedeemed', 1)[0]
    require(all(fragment in redeem for fragment in ('onlyUnpaused(USDCE)', 'CONDITIONAL_TOKENS.balanceOf(msg.sender, positionIds[0])',
                 'CONDITIONAL_TOKENS.balanceOf(msg.sender, positionIds[1])', 'safeBatchTransferFrom(msg.sender, address(this)',
                 '_redeemPositions(_conditionId, CTFHelpers.partition())', 'USDCE).balanceOf(address(this))',
                 'USDCE.safeTransfer(COLLATERAL_TOKEN, amount)', '_to: msg.sender', '_amount: amount')),
            'Deployed standard adapter redemption path changed')
    require('CTFHelpers.positionIds(USDCE, _conditionId)' in standard
            and 'CTFHelpers.positionIds(WRAPPED_COLLATERAL, _conditionId)' in negative
            and 'INegRiskAdapter(NEG_RISK_ADAPTER).redeemPositions(_conditionId, amounts)' in negative,
            'Standard and negative-risk position derivation changed')
    for source in tokens:
        require('onlyRoles(WRAPPER_ROLE)' in source and '_mint(_to, _amount)' in source
                and 'emit Wrapped(' in source and re.search(r'WRAPPER_ROLE\s*=\s*_ROLE_1', source) is not None,
                'Historical pUSD wrapping logic or role differs')
    return {'standard_atomic_operation': 'approve external transfer separately, take both exact ERC1155 balances, redeem through CTF under USDC.e, then mint pUSD in same successful call',
            'standard_ctf_collateral_address': USDCE, 'wrapper_token_proxy': PUSD,
            'standard_compiled_contract_mints_same_base_unit_input': True,
            'deduction_inside_the_examined_wrap_paths': False,
            'redemption_event_topic': '0x' + POSITIONS['KECCAK'](REDEEM_TOPIC.encode()).hex(),
            'adapter_own_entire_usdce_balance_used_for_wrap': True,
            'exact_claim_to_credit_requires_zero_unrelated_balance_or_actual_event_reconciliation': True,
            'gas_relayer_approval_and_any_offchain_cost_excluded_from_identity_claim': True,
            'neg_risk_uses_distinct_ctf_position_collateral': True,
            'actual_redemption_call_or_payout_values_read': False}


def read_local(bindings):
    positions = POSITIONS['bound'](POSITIONS['OUTPUT'], 'position_slot_bindings.json', bindings)
    identity = POSITIONS['bound'](REGISTRY, 'condition_payout_identity_registry.json', bindings)
    boundaries = POSITIONS['bound'](BOUNDARIES, 'date_boundary_checks.json', bindings)
    payout_summary = POSITIONS['bound'](PAYOUT, 'identity_readiness.json', bindings)
    cash_summary = PAIRED / 'completion.json'
    data = cash_summary.read_bytes()
    bindings[str(cash_summary)] = sha(data)
    cash = json.loads(data)
    require(cash['actual_payout_vectors_read'] == payout_summary['actual_resolution_logs_read'] == 0
            and cash['actual_market_fills_simulated'] == payout_summary['actual_redeem_or_cash_credits_read'] == 0,
            'Unexpected old cash or resolution data scope')
    require(sha(IDENTITY_CODE.read_bytes()) == json.loads((POSITIONS['OUTPUT'] / 'completion.json').read_bytes())['runner_sha256'],
            'Missing exact prior position identity code pin')
    bindings[str(IDENTITY_CODE)] = sha(IDENTITY_CODE.read_bytes())
    for path, expected in json.loads((POSITIONS['OUTPUT'] / 'completion.json').read_bytes())['dependency_sha256'].items():
        require(sha(Path(path).read_bytes()) == expected, 'Changed identity derivation dependency')
        bindings[path] = expected
    require(tuple(row['event_date_et'] for row in boundaries) == DATES, 'Unexpected cutoff sequence')
    base = {row['condition_id']: row for row in positions}
    roster = identity['conditions_by_id']
    require(len(roster) == 44 and len(base) == 55 and set(roster) <= set(base) and identity['chain_id'] == 137,
            'Unexpected position registry scope')
    for condition, row in roster.items():
        require(row['position']['collateral_address'] == base[condition]['collateral_address'] == USDCE
                and row['position']['yes_asset_id'] == base[condition]['yes_asset_id']
                and row['position']['no_asset_id'] == base[condition]['no_asset_id'], 'Position collateral cross-binding failed')
    return roster, base, boundaries


def historical_read(boundaries, verified_standard, verified_negative, attempts, rows):
    for boundary in boundaries:
        day = boundary['event_date_et']
        saved = boundary['last_strictly_precutoff_header']
        height, block_hash = saved['number'], saved['hash']
        cutoff = datetime.fromisoformat(boundary['cutoff_utc'])
        block_time = datetime.fromtimestamp(int(saved['timestamp'], 16), UTC)
        require(cutoff.utcoffset() == timedelta(0) and block_time < cutoff < block_time + timedelta(seconds=12)
                and boundary['boundary_hashes_rechecked'], 'Unbound historical cutoff')
        try:
            header, implementation_word, paused_word = rpc_batch([
                ('eth_getBlockByNumber', [height, False]), ('eth_getStorageAt', [PUSD, IMPLEMENTATION_SLOT, height]),
                call_item(STANDARD, 'paused(address)', height, encoded_address(USDCE))], attempts)
            require(all(header[field] == saved[field] for field in ('hash', 'number', 'timestamp', 'parentHash')), 'Cutoff block changed')
            standard_code, neg_code, wrapper_role = rpc_batch([
                ('eth_getCode', [STANDARD, height]), ('eth_getCode', [NEGATIVE, height]),
                call_item(PUSD, 'rolesOf(address)', height, encoded_address(STANDARD))], attempts)
            require(sha(hex_bytes(standard_code)) == verified_standard['runtime_bytecode_sha256']
                    and sha(hex_bytes(neg_code)) == verified_negative['runtime_bytecode_sha256'], 'Historical wrapper code mismatch')
            collateral_word, neg_wrapped_word, ctf_word = rpc_batch([
                call_item(STANDARD, 'USDCE()', height), call_item(NEGATIVE, 'WRAPPED_COLLATERAL()', height),
                call_item(STANDARD, 'CONDITIONAL_TOKENS()', height)], attempts)
            pUSD_word, = rpc_batch([call_item(STANDARD, 'COLLATERAL_TOKEN()', height)], attempts)
            require(addr_word(collateral_word) == USDCE and addr_word(ctf_word) == CTF and addr_word(pUSD_word) == PUSD,
                    'Direct historical standard adapter address binding changed')
            paused = value_word(paused_word)
            require(paused in (0, 1), 'Malformed Solidity bool')
            rows.append({'event_date_et': day, 'cutoff_utc': cutoff.isoformat(), 'block_number': int(height, 16),
                         'block_hash': block_hash, 'block_time_utc': block_time.isoformat(),
                         'standard_runtime_sha256': verified_standard['runtime_bytecode_sha256'],
                         'neg_risk_runtime_sha256': verified_negative['runtime_bytecode_sha256'],
                         'pUSD_implementation_at_block': addr_word(implementation_word),
                         'ctf_collateral_at_block': USDCE, 'pUSD_proxy_at_block': PUSD,
                         'standard_usdce_pause_at_block': bool(paused), 'standard_adapter_role_bitmap': value_word(wrapper_role),
                         'standard_has_wrapper_role_at_block': bool(value_word(wrapper_role) & 2),
                         'negative_wrapper_ctf_collateral_at_block': addr_word(neg_wrapped_word), 'state': 'verified_cutoff_metadata_only'})
        except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
            rows.append({'event_date_et': day, 'cutoff_utc': cutoff.isoformat(), 'block_hash': block_hash,
                         'state': 'unverified_cutoff_metadata_no_retry', 'reason': str(error)[:500]})
            break


def verify_cutoff_implementations(rows, source_attempts, rpc_attempts):
    result, source_texts = {}, []
    implementations = {row['pUSD_implementation_at_block'] for row in rows if row['state'] == 'verified_cutoff_metadata_only'}
    for address in sorted(implementations):
        source, info = exact_source(address, 'src/collateral/CollateralToken.sol', source_attempts)
        result[address] = info
        source_texts.append(source)
    for row in rows:
        if row['state'] != 'verified_cutoff_metadata_only':
            continue
        address = row['pUSD_implementation_at_block']
        code, = rpc_batch([('eth_getCode', [address, hex(row['block_number'])])], rpc_attempts)
        require(sha(hex_bytes(code)) == result[address]['runtime_bytecode_sha256'], 'Historical pUSD implementation code not verified')
        row['historical_pUSD_implementation_sha256'] = result[address]['runtime_bytecode_sha256']
    return result, source_texts


def route_registry(identity, positions, rows):
    cutoffs = {row['event_date_et']: row for row in rows if 'historical_pUSD_implementation_sha256' in row}
    out = []
    for condition, row in sorted(identity.items()):
        historic = cutoffs.get(row['event_date_et'])
        evidence = positions[condition]
        names = (evidence['yes_asset_id'], evidence['no_asset_id'])
        neg_match = None
        if historic:
            negative_collateral = historic['negative_wrapper_ctf_collateral_at_block']
            alternative = {POSITIONS['position_id'](negative_collateral, POSITIONS['collection_id_at_root'](condition, mask))
                           for mask in (1, 2)}
            neg_match = set(names) == alternative
        out.append({'event_date_et': row['event_date_et'], 'condition_id': condition, 'yes_asset_id': names[0],
                    'no_asset_id': names[1], 'positive_standard_root_deployment_compatibility': historic is not None,
                    'negative_risk_wrapper_position_ids_match': neg_match,
                    'standard_wrapper_operable_state_read_at_cutoff': bool(historic and not historic['standard_usdce_pause_at_block']
                                                                           and historic['standard_has_wrapper_role_at_block']),
                    'standard_cutoff_block_hash': None if historic is None else historic['block_hash'],
                    'pUSD_implementation_at_cutoff': None if historic is None else historic['pUSD_implementation_at_block'],
                    'actual_settlement_block_unknown': True, 'holder_approval_and_inventory_verified': False,
                    'actual_payout_redeem_or_cash_credit_verified': False})
    return out


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    digests, metadata_attempts, rpc_attempts = {}, [], []
    identity, positions, boundaries = read_local(digests)
    rows, result, semantics = [], {}, None
    failure = None
    try:
        standard, standard_metadata = exact_source(STANDARD, 'src/adapters/CtfCollateralAdapter.sol', metadata_attempts)
        negative, negative_metadata = exact_source(NEGATIVE, 'src/adapters/NegRiskCtfCollateralAdapter.sol', metadata_attempts)
        result = {'standard_ctf_collateral_adapter': standard_metadata, 'negative_risk_ctf_collateral_adapter': negative_metadata}
        require(standard_metadata['runtime_source_verification'] == negative_metadata['runtime_source_verification'] == 'exact_match',
                'Expected exact source verification for both adapters')
        historical_read(boundaries, standard_metadata, negative_metadata, rpc_attempts, rows)
        implementations, source_texts = verify_cutoff_implementations(rows, metadata_attempts, rpc_attempts)
        result['verified_pUSD_implementations'] = implementations
        semantics = source_assertions(standard, negative, source_texts)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        failure = str(error)[:500]
    cohort = route_registry(identity, positions, rows)
    state = 'actual_ctf_wrap_route_at_four_cutoffs_with_future_credit_unverified' if all(
        row['positive_standard_root_deployment_compatibility'] for row in cohort) and semantics and not failure else 'remaining_source_metadata_unverified'
    with TemporaryDirectory(dir=ROOT) as stage:
        directory = Path(stage) / OUTPUT.name
        directory.mkdir()
        hashes = {}
        for name, contents in (('deployed_source_metadata.json', {'contracts': result, 'source_semantics': semantics}),
                               ('historical_wrapper_cutoff_metadata.json', rows), ('cohort_readiness.json', cohort),
                               ('bounded_metadata_requests.json', {'source_verification': metadata_attempts, 'exact_rpc': rpc_attempts})):
            raw = (json.dumps(contents, indent=2, sort_keys=True) + '\n').encode()
            (directory / name).write_bytes(raw)
            hashes[name] = sha(raw)
        receipt = {'status': state, 'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                   'runner_sha256': sha(Path(__file__).read_bytes()), 'input_files_sha256': digests, 'files_sha256': hashes,
                   'condition_count': len(cohort), 'standard_root_deployment_compatible_conditions':
                       sum(row['positive_standard_root_deployment_compatibility'] for row in cohort),
                   'negative_wrapper_matches': sum(row['negative_risk_wrapper_position_ids_match'] is True for row in cohort),
                   'negative_wrapper_identity_mismatches_verified': sum(row['negative_risk_wrapper_position_ids_match'] is False for row in cohort),
                   'cutoff_state_counts': dict(Counter(row['state'] for row in rows)), 'failure': failure,
                   'pUSD_implementations_at_verified_cutoffs': dict(Counter(row['pUSD_implementation_at_block'] for row in rows
                                                                             if 'historical_pUSD_implementation_sha256' in row)),
                   'actual_payout_values_read': 0, 'actual_redemption_calls_or_cash_credits_read': 0, 'orders_sent': 0,
                   'model_runs': 0, 'real_market_returns_computed': False,
                   'metadata_transport_requests': len(metadata_attempts), 'rpc_transport_requests': len(rpc_attempts),
                   'primary_sources': ['https://docs.polymarket.com/resources/contracts',
                                       'https://docs.polymarket.com/trading/positions/manage', CHAIN_SOURCE],
                   'limitations': ['Only already bound pre-cutoff blocks were read for code and operational metadata. Availability at the later redemption time and actual transaction inclusion/finality were not tested.',
                                   'An atomic transaction can redeem and wrap into pUSD on success. An authenticated outcome, ERC1155 balances and approvals, execution eligibility, wrapper allowance/role and pause state at redemption, gas/relayer costs, and actual credit availability remain separate.',
                                   'The standard adapter wraps its full post-redemption USDC.e balance, so a 1:1 mint input does not certify that a hypothetical payout exactly equals net usable cash. No outcome or wallet balances were requested.']}
        (directory / 'completion.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
        directory.rename(OUTPUT)
    print(f"cutoffs_verified={len(rows)} compatible_conditions={receipt['standard_root_deployment_compatible_conditions']} "
          f"conditional_route={state} failure={failure}", flush=True)


if __name__ == '__main__':
    main()
