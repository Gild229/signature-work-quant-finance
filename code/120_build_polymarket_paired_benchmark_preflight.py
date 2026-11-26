import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


PROJECT = Path('/Users/lyc1z/Documents/ChatGPT/SW')
EVIDENCE = PROJECT / 'evidence/restart_20261009'
PREFIX = 'polymarket_nov21_24_'
SUFFIX = '_20261126'
OUTPUT = EVIDENCE / (PREFIX + 'paired_benchmark_preflight' + SUFFIX)


def load_json(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def checked_file(directory, name):
    path = directory / name
    expected = load_json(directory / 'completion.json')['files_sha256'][name]
    if digest(path) != expected:
        raise ValueError(f'Changed evidence file: {path}')
    return path


def keyed(items, field):
    mapping = {item[field]: item for item in items}
    if len(mapping) != len(items):
        raise ValueError(f'Duplicated {field}')
    return mapping


def verify_partition(keys, label, expected):
    if set(keys) != set(expected):
        raise ValueError(f'Incomplete or mismatched {label}')


def event_summary(event, packet, commitment, arrival, depth, positions):
    for field in ('event_group', 'decision_time_utc', 'packet_sha256'):
        if commitment[field] != event[field]:
            raise ValueError(f'Mismatched {field} in method commitment')
    if depth['event_group'] != event['event_group']:
        raise ValueError('Mismatched event group in depth evidence')

    roster = keyed(commitment['event_roster'], 'condition_id')
    packet_roster = keyed(packet['conditions'], 'condition_id')
    paired = keyed(commitment['paired_conditions'], 'condition_id')
    verify_partition(packet_roster, 'shared packet condition roster', roster)
    verify_partition(paired, 'paired condition roster', roster)
    verify_partition(positions, 'settlement identity roster', roster)
    if len(roster) != event['condition_count'] or depth['full_roster_tokens_per_event'] != len(roster) * 2:
        raise ValueError('Mismatched condition count')
    if arrival['roster_tokens'] != len(roster) * 2:
        raise ValueError('Mismatched token count in arrival evidence')
    for condition, identity in positions.items():
        if (identity['event_group'], identity['original_decision_cutoff_utc']) != (
            event['event_group'], event['decision_time_utc']
        ):
            raise ValueError('Mismatched event or cutoff in settlement identity')
        for field in ('yes_asset_id', 'no_asset_id'):
            if len({identity['position'][field], roster[condition][field], packet_roster[condition][field]}) != 1:
                raise ValueError(f'Mismatched {field} in settlement identity')

    gates = {
        'paired_strategy_intents': all(row['paired_action_intents_available'] for row in paired.values()),
        'authenticated_historical_method_readiness': commitment['historical_readiness_authenticated'],
        'whole_roster_same_observed_millisecond': depth['max_native_tokens_visible_at_one_archive_millisecond'] == len(roster) * 2,
        'authenticated_fixed_time_arrival_state': arrival['authenticated_continuous_arrival_state_available'],
    }
    settlement = {
        'conditions_with_bound_outcome_tokens': len(positions),
        'conditions_with_observed_resolution_record': sum(row['condition_resolution_log'] is not None for row in positions.values()),
        'conditions_with_observed_cash_available_time': sum(row['cash_available_at_utc'] is not None for row in positions.values()),
    }
    return {
        'event_group': event['event_group'],
        'event_date_et': event['event_date_et'],
        'decision_time_utc': event['decision_time_utc'],
        'common_input_sha256': event['packet_sha256'],
        'observed_pre_cutoff_trade_rows': event['observed_trade_rows'],
        'conditions': len(roster),
        'paired_intent_conditions': sum(row['paired_action_intents_available'] for row in paired.values()),
        'arms': {key: value['status'] for key, value in commitment['arms'].items()},
        'exact_same_millisecond_token_pairs': depth['pair_coordinates'],
        'maximum_visible_tokens_at_one_millisecond': depth['max_native_tokens_visible_at_one_archive_millisecond'],
        'expected_simultaneous_tokens_if_whole_roster_required': len(roster) * 2,
        'fixed_time_whole_roster_diagnostic': gates,
        'settlement_evidence_coverage': settlement,
        'net_return_available': False,
        'net_return': None,
    }


def main():
    directories = {
        name: EVIDENCE / (PREFIX + segment + SUFFIX)
        for name, segment in {
            'events': 'shared_development_events',
            'intents': 'method_action_commitment_gate',
            'arrival': 'common_execution_evidence',
            'depth': 'paired_displayed_depth',
            'settlement': 'ctf_payout_identity_registry',
        }.items()
    }
    paths = {
        role: checked_file(directories[role], name)
        for role, name in {
            'events': 'event_index.json',
            'intents': 'paired_commitment_status_by_event.json',
            'arrival': 'shared_execution_evidence_by_event.json',
            'depth': 'displayed_depth_summary_by_date.json',
            'settlement': 'condition_payout_identity_registry.json',
        }.items()
    }
    paths['prior_development'] = checked_file(EVIDENCE / 'polymarket_shared_benchmark_inputs_20261125', 'local_pairing_manifest.json')
    paths['configuration'] = PROJECT / 'configs/polymarket_net_return_execution_candidate_v0_1.json'
    loaded = {role: load_json(path) for role, path in paths.items()}
    events = keyed(loaded['events']['events'], 'event_date_et')
    previous = keyed(loaded['prior_development']['events'], 'event_date_et')
    if set(events).intersection(previous):
        raise ValueError('Current and prior development date lists overlap')
    evidence_by_date = {role: keyed(loaded[role], 'event_date_et') for role in ('intents', 'arrival', 'depth')}
    positions = loaded['settlement']['conditions_by_id']
    verify_partition(Counter(row['event_date_et'] for row in positions.values()), 'settlement dates', events)
    for role, table in evidence_by_date.items():
        verify_partition(table, role + ' dates', events)
    summaries = []
    packets = {}
    for day, event in sorted(events.items()):
        packet_path = Path(event['packet_path'])
        checked_file(packet_path.parent, packet_path.name)
        packet_hash = digest(packet_path)
        if packet_hash != event['packet_sha256']:
            raise ValueError(f'Event index does not pin packet at {day}')
        packets[str(packet_path)] = packet_hash
        packet = load_json(packet_path)
        if any(packet[field] != event[field] for field in ('event_group', 'event_date_et', 'decision_time_utc')):
            raise ValueError(f'Mismatched shared packet coordinates at {day}')
        summaries.append(event_summary(
            event, packet, evidence_by_date['intents'][day], evidence_by_date['arrival'][day], evidence_by_date['depth'][day],
            {condition: row for condition, row in positions.items() if row['event_date_et'] == day},
        ))

    config = loaded['configuration']
    if config['primary_endpoint_direction'] != 'net_strategy_return_after_costs' or config['formal_protocol_frozen'] is not False:
        raise ValueError('This development preflight expects the unfrozen net-return direction')
    report = {
        'schema': 'polymarket_paired_benchmark_development_preflight_v1',
        'development_only': True,
        'primary_endpoint_direction': config['primary_endpoint_direction'],
        'formal_protocol_frozen': False,
        'open_protocol_choices': config['comparison_to_review']['review_needed'],
        'known_development_groups_lower_bound': [
            {field: event[field] for field in ('event_group', 'event_date_et')}
            for _, event in sorted((previous | events).items())
        ],
        'events': summaries,
        'events_with_authenticated_fixed_time_arrival': sum(row['fixed_time_whole_roster_diagnostic']['authenticated_fixed_time_arrival_state'] for row in summaries),
        'evidence_sha256': {str(path): digest(path) for path in paths.values()} | packets,
        'runner_sha256': digest(Path(__file__)),
        'model_runs': 0,
        'strategy_returns_calculated': 0,
        'orders_sent': 0,
        'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    output = OUTPUT / 'completion.json'
    temporary = output.with_suffix('.tmp')
    temporary.write_text(json.dumps(report, indent=2) + '\n')
    temporary.replace(output)
    print(output)


if __name__ == '__main__':
    main()
