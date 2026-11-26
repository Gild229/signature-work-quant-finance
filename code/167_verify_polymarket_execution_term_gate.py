from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
MODULE = HERE / '166_gate_polymarket_execution_term_evidence.py'
HISTORICAL = ROOT / 'polymarket_nov21_24_execution_parameter_units_20261126'
TRANSPORT = ROOT / 'polymarket_binance_shared_observer_transport_20261126'
FEE_GUARD = ROOT / 'polymarket_historical_exchange_fee_ceiling_20261126'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path, bindings, expected=None):
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    require(expected is None or digest == expected, f'Evidence digest mismatch for {path.name}')
    bindings[str(path)] = digest
    return raw


def check_unadmitted(gate, *, condition, asset, purpose, at, source=None):
    request = {'purpose': purpose, 'condition_id': condition, 'asset_id': asset,
               'exchange_route': 'standard_ctf', 'order_side': 'buy', 'time_in_force': 'FAK', 'arrival_at_utc': at}
    result = gate(request, source, trusted_admissions={})
    require(result['receipt_bound'] is False and result['arithmetic_terms_eligible'] is False
            and result['formal_execution_authorized'] is False and result['terms'] is None
            and result['failures'] == [{'code': 'independent_admission_seal_missing', 'term': None}],
            'Unverified evidence reached execution terms')
    return result


def verify():
    gate = runpy.run_path(str(MODULE))['preflight_execution_terms']
    bindings = {}
    read(MODULE, bindings)
    historical_body = read(HISTORICAL / 'completion.json', bindings)
    historical = json.loads(historical_body)
    manifests = historical['files_sha256']
    conditions = json.loads(read(HISTORICAL / 'condition_parameter_status.json', bindings,
                                 manifests['condition_parameter_status.json']))
    roster = {row['condition_id']: (row['yes_asset_id'], row['no_asset_id']) for row in conditions}
    require(len(conditions) == len(roster) == historical['conditions'] and all(
        len(set(tokens)) == 2 for tokens in roster.values()), 'Historical roster mismatch')
    quote_file = 'paired_quote_parameter_admission.jsonl'
    quotes = [json.loads(line) for line in read(HISTORICAL / quote_file, bindings, manifests[quote_file]).splitlines()]
    require(len(quotes) == historical['paired_archive_quote_coordinates'] and historical[
        'quote_coordinates_with_admissible_execution_parameters'] == 0, 'Historical evidence changed scope')
    counts = Counter()
    for quote in quotes:
        condition = quote['condition_id']
        require(quote['quote_parameters_admitted_for_execution'] is False and all(
            value is None for value in quote['historical_parameters'].values()), 'Historical fields unexpectedly present')
        for asset in roster[condition]:
            check_unadmitted(gate, condition=condition, asset=asset, purpose='historical_development',
                             at=quote['archive_receive_time_utc'], source=historical_body)
            counts['historical_archive_token_coordinates'] += 1

    guard_receipt = json.loads(read(FEE_GUARD / 'completion.json', bindings))
    guard_file = 'bounds_by_block.json'
    guard_body = read(FEE_GUARD / guard_file, bindings, guard_receipt['files_sha256'][guard_file])
    blocks = json.loads(guard_body)
    require(len(blocks) == guard_receipt['canonical_state_blocks_verified']
            and guard_receipt['market_fee_schedule_authenticated'] is False, 'Fee guard evidence changed scope')
    for block in blocks:
        require(block['guard_enabled'] is False and block['fee_guard_cap_basis_points'] == 0,
                'Expected the retained disabled guard, rather than a venue fee rate')
        condition = min(row['condition_id'] for row in conditions if row['event_date_et'] == block['event_date_et'])
        check_unadmitted(gate, condition=condition, asset=roster[condition][0], purpose='historical_development',
                         at=block['cutoff_utc'], source=guard_body)
        counts['disabled_exchange_guard_points'] += 1

    transport = json.loads(read(TRANSPORT / 'completion.json', bindings))
    frame_file = 'same_process_transport_evidence.json'
    frame = json.loads(read(TRANSPORT / frame_file, bindings, transport['files_sha256'][frame_file]))
    retention = json.loads(read(TRANSPORT / 'asof_retention_verification.json', bindings))
    require(transport['sample_excluded_from_evaluation'] is True and retention[
        'both_roster_tokens_have_unresolved_retained_asof_state'] is True, 'Sample scope or retained frame status changed')
    gamma_body = read(TRANSPORT / 'example_gamma_execution_metadata_verified_tls.json', bindings)
    gamma = json.loads(gamma_body)
    marker_ns = frame['transport_handoff']['marker']['host_wall_unix_ns']
    marker = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=marker_ns // 1000)
    assets = frame['declared_example_roster']
    require(set(assets.values()) == {gamma['condition_id']} and assets.keys() == set(gamma['clob_token_ids'])
            and datetime.fromisoformat(gamma['request_started_at_utc']) > marker
            and gamma['minimum_size_unit_in_gamma_documentation'] == 'USDC notional'
            and gamma['verified_historical_matching_engine_terms'] is False, 'Sample metadata evidence changed scope')
    for asset, condition in assets.items():
        check_unadmitted(gate, condition=condition, asset=asset, purpose='prospective_development',
                         at=marker.isoformat(), source=gamma_body)
        counts['excluded_example_tokens_with_later_gamma_metadata'] += 1

    result = {'scope': 'Observed evidence compatibility checks only', 'recorded_at_utc': datetime.now(UTC).isoformat(),
              'historical_conditions_in_roster': len(roster), 'historical_archive_quote_coordinates': len(quotes),
              'checks': dict(counts), 'trusted_admission_receipts': 0, 'eligible_arithmetic_term_records': 0,
              'formal_orders_simulated': 0, 'strategy_returns_calculated': 0, 'network_requests': 0,
              'book_state_reconstructible_at_excluded_example_marker': False,
              'diagnostic_route_side_and_order_type_selected_for_study': False,
              'input_files_sha256': bindings, 'runner_sha256': sha256(Path(__file__).read_bytes()).hexdigest()}
    return result


if __name__ == '__main__':
    print(json.dumps(verify(), indent=2, sort_keys=True))
