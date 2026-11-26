from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo


HERE = Path(__file__).resolve().parent
ROOT = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
OUTPUT = ROOT / 'polymarket_nov21_24_ctf_payout_identity_registry_20261126'
POSITIONS = ROOT / 'polymarket_ctf_position_slot_bindings_20261126'
PREPARATIONS = ROOT / 'polymarket_nov21_24_ctf_preparation_bindings_20261126'
SHARED = ROOT / 'polymarket_nov21_24_shared_development_events_20261126'
PRIOR_INTAKE = ROOT / 'polymarket_ctf_payout_intake_rehearsal_20261126'
REUSED_ANCHOR = ROOT / 'polymarket_condition_preparation_alternative_20261126'
INTAKE_PATH = HERE / '102_rehearse_polymarket_ctf_payout_intake.py'
INTAKE = runpy.run_path(str(INTAKE_PATH))
HEX, RPC_UINT, SHA = (INTAKE[name] for name in ('sized_hex', 'rpc_uint', 'sha'))
REQUIRE = INTAKE['require']
CTF = INTAKE['CTF']
DATES = ('2026-11-21', '2026-11-22', '2026-11-23', '2026-11-24')
NY = ZoneInfo('America/New_York')
PREPARATION_TOPIC = '0x' + INTAKE['KECCAK'](b'ConditionPreparation(bytes32,address,bytes32,uint256)').hex()
POSITION_FIELDS = ('condition_id', 'status', 'collateral_address', 'collateral_symbol', 'yes_payout_slot_index',
                   'no_payout_slot_index', 'yes_asset_id', 'no_asset_id', 'collection_ids_in_slot_order',
                   'checked_position_ids_in_slot_order')


def utc(value):
    return INTAKE['strict_utc'](datetime.fromisoformat(value))


def unique(rows, field):
    by_key = {row[field]: row for row in rows}
    REQUIRE(len(by_key) == len(rows), f'repeated key: {field}')
    return by_key


def bound(directory, filename, digests):
    return INTAKE['POSITION']['bound'](directory, filename, digests)


def verify_runner(directory, runner, digests):
    receipt_path = directory / 'completion.json'
    receipt_data = receipt_path.read_bytes()
    receipt = json.loads(receipt_data)
    code_digest = SHA(runner.read_bytes())
    REQUIRE(receipt['runner_sha256'] == code_digest, f'changed runner: {runner.name}')
    digests.update({str(receipt_path): SHA(receipt_data), str(runner): code_digest})
    return receipt


def compact_header(projection):
    return (RPC_UINT(projection['number']), HEX(projection['hash'], 32),
            datetime.fromtimestamp(RPC_UINT(projection['timestamp']), UTC))


def creation_clock(block_time, decision_cutoff):
    block = INTAKE['strict_utc'](block_time)
    cutoff = INTAKE['strict_utc'](decision_cutoff)
    relation = 'before_cutoff' if block < cutoff else 'exactly_at_cutoff' if block == cutoff else 'after_cutoff'
    return {'preparation_block_time_relative_to_decision_cutoff': relation,
            'block_timestamp_strictly_before_cutoff': block < cutoff,
            'precutoff_preparation_public_availability': None}


def qualification_checks():
    cutoff = datetime(2000, 1, 1, tzinfo=UTC)
    checks = {}
    for name, offset in (('before_cutoff', -1), ('exactly_at_cutoff', 0), ('after_cutoff', 1)):
        result = creation_clock(cutoff + timedelta(microseconds=offset), cutoff)
        REQUIRE(result['preparation_block_time_relative_to_decision_cutoff'] == name
                and result['block_timestamp_strictly_before_cutoff'] is (offset < 0)
                and result['precutoff_preparation_public_availability'] is None, 'artificial cutoff classification failed')
        checks[name] = result
    try:
        creation_clock(cutoff.replace(tzinfo=None), cutoff)
    except ValueError as error:
        REQUIRE(str(error) == 'expected_utc_datetime', 'wrong naive timestamp rejection')
        checks['naive_clock_rejected'] = True
    else:
        raise ValueError('naive timestamp was accepted')
    return checks


def scope_checks(scope, relevant_conditions):
    REQUIRE(scope['scope_query_status'] == 'exact_preparation_search_completed'
            and scope['scope_targets'] == scope['preparations_verified'] == len(relevant_conditions),
            'incomplete creation scope')
    lower, upper = scope['block_range']
    left, middle, right = map(compact_header, scope['canonical_window_headers'])
    REQUIRE(left[0] == lower < middle[0] < upper == right[0] and left[2] <= middle[2] <= right[2],
            'invalid canonical window projection')
    header_queries, log_filters = {}, []
    for attempt in scope['attempts']:
        REQUIRE(attempt['curl_exit_code'] == 0 and attempt['http_status'] == '200' and attempt['retry_count'] == 0,
                'unsuccessful provider attempt in completed scope')
        digest = INTAKE['verify_sha256'](attempt['response_sha256'])
        requests = attempt['request_json']
        if requests is None:
            continue
        for request in requests if isinstance(requests, list) else [requests]:
            if request['method'] == 'eth_getBlockByNumber':
                number, include_transactions = request['params']
                REQUIRE(include_transactions is False, 'overly broad header request')
                header_queries.setdefault(RPC_UINT(number), []).append(digest)
            if request['method'] == 'eth_getLogs':
                query, = request['params']
                topic, conditions = query['topics']
                REQUIRE(HEX(query['address'], 20) == CTF and topic == PREPARATION_TOPIC
                        and RPC_UINT(query['fromBlock']) == lower and RPC_UINT(query['toBlock']) == upper,
                        'request is not the retained bounded preparation-only filter')
                log_filters.append((conditions, digest))
    ((queried_condition_ids, log_digest),) = log_filters
    reused = scope.get('reused_reference_condition')
    excluded = {reused} if reused is not None else set()
    REQUIRE(set(queried_condition_ids) == relevant_conditions - excluded
            and len(queried_condition_ids) == len(relevant_conditions - excluded), 'mismatched source log filter')
    return (left, middle, right), header_queries, log_digest, reused


def reconcile_preparation(row, decision_cutoff, observations, reused_anchor):
    headers, header_queries, log_digest, reused_id = observations
    prep = row['verified_ctf_preparation']
    REQUIRE(row['status'] == 'verified_exact_preparation' and prep['condition_id'] == row['condition_id']
            and prep['ctf_preimage_verified'] is True and prep['outcome_slot_count'] == 2
            and INTAKE['condition_id_for'](prep['oracle'], prep['question_id']) == row['condition_id'],
            'mismatched binary preparation identity')
    height, block_hash, block_time = compact_header(prep['verified_header'])
    left, midpoint, right = headers
    REQUIRE((height, block_hash, block_time) == (prep['block_number'], prep['block_hash'], utc(prep['block_time_utc']))
            and left[0] <= height <= right[0] and left[2] <= block_time <= right[2]
            and height in header_queries, 'unbound exact preparation header')
    for marker in (left, midpoint, right):
        REQUIRE(height != marker[0] or (height, block_hash, block_time) == marker,
                'exact header disagrees with overlapping window marker')
    log_index = INTAKE['as_uint'](prep['log_index'])
    tx_hash = HEX(prep['transaction_hash'], 32)
    mode = '105_bounded_preparation_filter'
    if row['condition_id'] == reused_id:
        prior, = reused_anchor['decoded_preparations']
        REQUIRE((height, block_hash, block_time) == compact_header(reused_anchor['preparation_block_header'])
                and all(prep[field] == prior[field] for field in (
                    'condition_id', 'oracle', 'question_id', 'block_hash', 'block_number', 'log_index', 'transaction_hash')),
                'reused preparation does not match its earlier independent observation')
        queries = [attempt for attempt in reused_anchor['network_attempts']
                   if isinstance(attempt['request_json'], list)
                   and any(r['method'] == 'eth_getLogs' and r['params'][0]['topics'][0] == PREPARATION_TOPIC
                           for r in attempt['request_json'])]
        source, = queries
        REQUIRE(source['curl_exit_code'] == 0 and source['http_status'] == '200', 'unavailable reused preparation request')
        log_digest = INTAKE['verify_sha256'](source['response_sha256'])
        mode = '98_exact_preparation_anchor_reused_and_header_rechecked_by_105'
    return ({'condition_id': prep['condition_id'], 'oracle': prep['oracle'], 'question_id': prep['question_id'],
             'outcome_slot_count': 2, 'block_number': height, 'block_hash': block_hash, 'log_index': log_index,
             'block_timestamp_utc': block_time.isoformat()},
            {'source': mode, 'transaction_hash': tx_hash, 'exact_header': prep['verified_header'],
             'exact_header_response_sha256': header_queries[height], 'preparation_log_response_sha256': log_digest},
            creation_clock(block_time, decision_cutoff))


def build_registry(digests):
    receipt_102 = verify_runner(PRIOR_INTAKE, INTAKE_PATH, digests)
    receipt_101 = verify_runner(POSITIONS, INTAKE['POSITION_RUNNER'], digests)
    receipt_105 = verify_runner(PREPARATIONS, HERE / '105_bind_polymarket_four_date_ctf_preparations.py', digests)
    receipt_83 = verify_runner(SHARED, HERE / '83_index_polymarket_shared_development_events.py', digests)
    positions = unique(bound(POSITIONS, 'position_slot_bindings.json', digests), 'condition_id')
    preparations = unique(bound(PREPARATIONS, 'condition_preparations.json', digests), 'condition_id')
    scopes = unique(bound(PREPARATIONS, 'bounded_scope_checks.json', digests), 'event_date_et')
    conditions = unique(bound(SHARED, 'condition_coverage.json', digests), 'condition_id')
    event_index = bound(SHARED, 'event_index.json', digests)
    anchor = bound(REUSED_ANCHOR, 'alternative_lookup.json', digests)
    position_file = str(POSITIONS / 'position_slot_bindings.json')
    preparation_file = str(PREPARATIONS / 'condition_preparations.json')
    REQUIRE(receipt_102['input_files_sha256'][position_file] == digests[position_file]
            and receipt_105['input_files_sha256'][position_file] == digests[position_file]
            and receipt_105['input_files_sha256'][str(REUSED_ANCHOR / 'alternative_lookup.json')]
            == digests[str(REUSED_ANCHOR / 'alternative_lookup.json')], 'cross-receipt binding mismatch')
    REQUIRE(receipt_83['development_only'] is True and event_index['development_only'] is True
            and receipt_105['settlement_outcomes_read'] is False
            and receipt_101['settlement_outcomes_read'] is False, 'incompatible evidence scope')
    dates = unique(event_index['events'], 'event_date_et')
    REQUIRE(set(dates) == set(scopes) == set(DATES)
            and set(conditions) == set(preparations) <= set(positions)
            and len(conditions) == len(DATES) * 11, 'inconsistent development scope')
    registry = {}
    for day, event in sorted(dates.items()):
        cutoff = utc(event['decision_time_utc'])
        local_cutoff = datetime.combine(date.fromisoformat(day), time(6), NY)
        REQUIRE(cutoff == local_cutoff.astimezone(UTC) and event['condition_count'] == 11,
                'event cutoff or roster mismatch')
        rows = {condition: row for condition, row in conditions.items() if row['event_date_et'] == day}
        REQUIRE(len(rows) == 11, 'incomplete dated roster')
        observations = scope_checks(scopes[day], set(rows))
        for condition, condition_row in sorted(rows.items()):
            position = positions[condition]
            prepared = preparations[condition]
            REQUIRE(all(position[field] == condition_row[field] for field in (
                'event_date_et', 'condition_id', 'strike_usdt', 'yes_asset_id', 'no_asset_id'))
                    and prepared['event_date_et'] == day and prepared['strike_usdt'] == condition_row['strike_usdt'],
                    'condition, strike, date or exact token mismatch')
            position_for_intake = {key: position[key] for key in POSITION_FIELDS}
            INTAKE['position_binding'](position_for_intake, digests[position_file])
            preparation_for_intake, credential, clock = reconcile_preparation(prepared, cutoff, observations, anchor)
            preparation_for_intake['preparation_evidence_sha256'] = digests[preparation_file]
            registry[condition] = {'event_date_et': day, 'event_group': event['event_group'],
                                   'strike_usdt': condition_row['strike_usdt'],
                                   'original_decision_cutoff_utc': cutoff.isoformat(),
                                   'position': position_for_intake, 'position_evidence_sha256': digests[position_file],
                                   'preparation': preparation_for_intake,
                                   'preparation_header_evidence': credential,
                                   **clock, 'condition_resolution_log': None, 'resolution_observed_at_utc': None,
                                   'resolution_canonicality_available_at_utc': None,
                                   'resolution_payout_entitlement_base_units': None,
                                   'redemption_at_utc': None, 'cash_available_at_utc': None}
    REQUIRE(len({(row['preparation']['block_number'], row['preparation']['log_index']) for row in registry.values()})
            == len(registry), 'repeated preparation log coordinate')
    return registry


def payout_identity_for(condition_id, registry_path=OUTPUT / 'condition_payout_identity_registry.json'):
    digests = {}
    registry = bound(registry_path.parent, registry_path.name, digests)
    row = registry['conditions_by_id'][HEX(condition_id, 32)]
    REQUIRE(row['block_timestamp_strictly_before_cutoff'] is True, 'preparation_block_not_before_registered_decision_cutoff')
    preparation = dict(row['preparation'])
    preparation['block_timestamp_utc'] = utc(preparation['block_timestamp_utc'])
    return {'preparation': preparation, 'position_row': row['position'],
            'position_evidence_sha256': row['position_evidence_sha256']}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    digests = {}
    registry = build_registry(digests)
    checks = qualification_checks()
    chronological = Counter(row['preparation_block_time_relative_to_decision_cutoff'] for row in registry.values())
    case_count = dict(Counter(row['event_date_et'] for row in registry.values()))
    header_count = len({row['preparation']['block_hash'] for row in registry.values()})
    with TemporaryDirectory(dir=ROOT) as stage:
        directory = Path(stage) / OUTPUT.name
        directory.mkdir()
        files = {}
        for name, contents in (
            ('condition_payout_identity_registry.json', {'schema': 'polymarket_ctf_payout_identity_registry_v1',
                                                         'development_only': True, 'chain_id': 137,
                                                         'ctf_contract': CTF, 'conditions_by_id': registry}),
            ('creation_clock_checks.json', {'artificial_checks': checks, 'actual_block_chronology': dict(chronological),
                                           'actual_contemporaneous_preparation_availability_verified': 0}),
        ):
            serialized = (json.dumps(contents, indent=2, sort_keys=True) + '\n').encode()
            (directory / name).write_bytes(serialized)
            files[name] = SHA(serialized)
        receipt = {'status': 'payout_identity_registry_verified_without_outcomes',
                   'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                   'runner_sha256': SHA(Path(__file__).read_bytes()), 'files_sha256': files,
                   'input_files_sha256': digests, 'conditions': len(registry), 'conditions_by_date': case_count,
                   'bound_outcome_token_ids': 2 * len(registry), 'unique_preparation_block_headers': header_count,
                   'creation_block_relations_to_cutoff': dict(chronological), 'artificial_clock_checks': len(checks),
                   'preparation_contemporaneous_availability_verified': 0, 'provider_requests': 0,
                   'actual_resolution_logs_read': 0, 'actual_redemption_or_cash_credits_read': 0,
                   'actual_payout_entitlements_computed': 0, 'models_run': 0, 'orders_sent': 0,
                   'limits': ['Offline verification rebinds retained 105 provider header projections to exact preparation coordinates, request ranges and checkpoint projections. It does not newly query chain state, validate block header cryptography or prove chain finality.',
                              'Creation block chronology only. Later provider receipt timestamps cannot establish public availability at the historical decision cutoff.',
                              '102 intake still needs independently verified exact resolution-log inclusion, canonicality and contemporaneous availability before the downstream cutoff, plus separate redemption and cash evidence.']}
        (directory / 'completion.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
        directory.rename(OUTPUT)
    print(f"{len(registry)} preparation/slot identities across {len(case_count)} dates; "
          f"{header_count} distinct preparation block headers; resolution logs read=0")


if __name__ == '__main__':
    main()
