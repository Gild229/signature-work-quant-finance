import argparse
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo


HERE = Path(__file__).resolve().parent
TOOLS = runpy.run_path(str(HERE / '129_inventory_polymarket_later_rule_exposure.py'))
ROOT, require, digest = (TOOLS[name] for name in ('ROOT', 'require', 'digest'))
DEFAULT_OUTPUT = ROOT / 'polymarket_long_sample_eligibility_20261126'
NY = ZoneInfo('America/New_York')
METADATA_FIELDS = {'event_date_et', 'event_group', 'event_slug', 'candidate_cutoff_utc', 'gamma_fetch_status',
                   'metadata_ready', 'archive_shard_listed', 'contracts', 'condition_id', 'operative_clause_sha256',
                   'metadata_issues', 'prior_slug_attempts', 'status', 'event_metadata_issues'}


def dates(start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    return [(first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1)]


def bundle(bindings, folder_name, filename, fields=None):
    folder, receipt = TOOLS['receipt'](folder_name, bindings)
    return receipt, TOOLS['artifact'](folder, receipt, filename, bindings, fields)


def roster(row, column):
    raw = row[column]
    members = {member['condition_id'] if isinstance(member, dict) else member for member in raw}
    require(len(raw) == len(members) and None not in members, 'Ambiguous condition roster')
    return members


def cutoff_matches(timestamp, day):
    eastern = datetime.fromisoformat(timestamp).astimezone(NY)
    return eastern.date().isoformat() == day and (eastern.hour, eastern.minute, eastern.second) == (6, 0, 0)


def valid_trade_metadata(row, earliest, latest):
    count, distinct = row['archived_fills_in_window'], row['distinct_trade_seconds']
    first, last = row['first_trade_second'], row['latest_trade_second']
    require(type(count) is int and type(distinct) is int and 0 <= distinct <= count, 'Invalid archive-count row')
    if count:
        require(earliest <= first <= last < latest and distinct > 0 and row['latest_trade_age_at_cutoff_seconds'] == latest - last,
                'Archive trade metadata crossed its original bounds')
    else:
        require(first is None and last is None and row['latest_trade_age_at_cutoff_seconds'] is None,
                'A zero-coverage row unexpectedly contains a trade timestamp')


def run():
    bindings = {}
    metadata, inventory_rows = bundle(bindings, 'polymarket_metadata_inventory_20261125',
                                      'v2-resolved/event_inventory.jsonl', METADATA_FIELDS)
    inventory = TOOLS['by_date'](inventory_rows)
    archive_dir, archive_receipt = TOOLS['receipt']('polymarket_v2_archive_coverage_20261125', bindings)
    coverage = TOOLS['artifact'](archive_dir, archive_receipt, 'coverage.json', bindings)
    require(coverage['inventory_sha256'] == metadata['files_sha256']['v2-resolved/event_inventory.jsonl'],
            'Archive timestamps and rule inventory use different provenance')
    require(set(coverage['archive_body_columns']) == {'condition_id', 'block_timestamp'}, 'Unexpected historical scan fields')
    later_receipt, later = bundle(bindings, 'polymarket_later_rule_exposure_inventory_20261126', 'later_rule_exposure_inventory.json')
    early_rule = later['earlier_nonpooled_v2_family']['gamma_operative_clause_sha256']
    late_rule = later['later_gamma_operative_clause_sha256']
    require(early_rule != late_rule, 'Distinct previously attested rule families unexpectedly agree')
    _, lineage = bundle(bindings, 'polymarket_date_access_lineage_20261126', 'event_date_access_lineage.json')
    history = TOOLS['by_date'](lineage['calendar'])
    require(not lineage['historical_evaluation_split_selected'] and all(
        row['research_holdout_eligibility'] is None for row in history.values()), 'Study split has changed; review this audit before reusing it')
    _, preflight = TOOLS['receipt']('polymarket_nov21_24_paired_benchmark_preflight_20261126', bindings)
    terms_receipt, term_rows = bundle(bindings, 'polymarket_nov21_24_execution_parameter_units_20261126', 'condition_parameter_status.json')
    audited = defaultdict(set)
    for row in term_rows:
        require(row['quote_parameters_admitted_for_execution'] is False, 'Previously unqualified terms changed')
        audited[row['event_date_et']].add(row['condition_id'])
    later_events = TOOLS['by_date'](later['events'])
    preflight_rows = TOOLS['by_date'](preflight['events'])
    _, shared_later = bundle(bindings, 'polymarket_nov21_24_shared_development_events_20261126', 'event_index.json')
    later_packets = TOOLS['by_date'](shared_later['events'])
    require(audited.keys() == preflight_rows.keys() and preflight['events_with_authenticated_fixed_time_arrival'] == 0,
            'Later conditions and common execution preflight do not cover the same dates')
    _, chain_rows = bundle(bindings, 'polymarket_nov21_24_original_rule_clauses_20261126', 'oracle_rule_clause_by_condition.json')
    chain = defaultdict(set)
    for row in chain_rows:
        require(row['normalized_operative_clause_sha256'] == late_rule and row['posting_before_diagnostic_cutoff'] is True
                and row['exact_binance_candle_open_key_selected'] is None and row['historical_public_observation_verified'] is False,
                'Original-rule record exceeds its verified scope')
        chain[row['event_date_et']].add(row['condition_id'])
    require(dict(chain) == dict(audited), 'Original rule and assessed execution have different conditions')
    paired_receipt, packets = bundle(bindings, 'polymarket_shared_benchmark_inputs_20261125', 'local_pairing_manifest.json')
    paired = TOOLS['by_date'](packets['events'])
    _, method_receipt = TOOLS['receipt']('polymarket_observed_development_20261126', bindings)
    require(len(paired) == method_receipt['verified_same_packet_per_event'] and method_receipt['scoring_performed'] is False
            and method_receipt['input_ledger_id'] == paired_receipt['input_ledger_id'], 'Method output scope differs from the shared packet receipt')
    v1_receipt, v1_rows = bundle(bindings, 'december_submission_development_panel_20261125', 'contracts.jsonl')
    v1_dates = {datetime.fromisoformat(row['cutoff_utc']).astimezone(NY).date().isoformat() for row in v1_rows}
    require(len(v1_dates) == v1_receipt['observed']['event_groups'] and len(v1_rows) == v1_receipt['observed']['contracts'],
            'Original April V1 development roster differs from its receipt')

    earlier_dates = set(coverage['calendar_dates_et'])
    earlier_span = dates(archive_receipt['start_event_day_et'], archive_receipt['end_event_day_et'])
    require(earlier_dates <= set(earlier_span) and paired.keys() <= earlier_dates
            and not ((earlier_dates | v1_dates) & later_events.keys()) and not (v1_dates & earlier_dates), 'Historical periods overlap')
    require(set(history) >= set(earlier_span) | later_events.keys() | v1_dates, 'Date access is missing for an audited period')
    conditions_seen = {row['condition_id'] for row in v1_rows}
    missing = []
    rows = []
    size_distribution = Counter()
    filled_count = multiple_count = fills = total_contracts = 0
    for day in earlier_span:
        static = inventory[day]
        if day not in earlier_dates:
            require(static['metadata_ready'] is False and static['gamma_fetch_status'] == 'http_404' and static['archive_shard_listed'],
                    'An omitted date has a different evidence status than the original slug failure')
            missing.append({'event_date_et': day, 'slug': static['event_slug'], 'prior_lookup_status': static['gamma_fetch_status'],
                            'archive_shard_listed': static['archive_shard_listed']})
            continue
        data = TOOLS['artifact'](archive_dir, archive_receipt, f'days/{day}.json', bindings)
        keys = roster(data, 'contracts')
        require(day == data['event_date_et'] and static['metadata_ready'] and keys == roster(static, 'contracts')
                and not keys & conditions_seen, 'Timestamp coverage does not match its unique rule roster')
        require(all(contract['operative_clause_sha256'] == early_rule and not contract['metadata_issues']
                    for contract in static['contracts']), 'A roster contains a different settlement clause or unresolved metadata')
        start, end = data['candidate_window_utc']
        lo, hi = (int(datetime.fromisoformat(value).timestamp()) for value in (start, end))
        require(static['candidate_cutoff_utc'] == end and cutoff_matches(end, day) and hi - lo == 21_600,
                'Unbound decision-time coordinate')
        for trade in data['contracts']:
            valid_trade_metadata(trade, lo, hi)
        conditions_seen.update(keys)
        fills += sum(row['archived_fills_in_window'] for row in data['contracts'])
        with_fill = sum(row['archived_fills_in_window'] > 0 for row in data['contracts'])
        multiple = sum(row['distinct_trade_seconds'] >= 2 for row in data['contracts'])
        total_contracts += len(keys)
        filled_count += with_fill
        multiple_count += multiple
        size_distribution[len(keys)] += 1
        if day in paired:
            packet = paired[day]
            require(set(packet['case_to_condition'].values()) == keys and packet['event_group'] == data['event_group']
                    and packet['decision_time_utc'] == end, 'Earlier shared method input differs from the archive roster or cutoff')
            leaf = 'inputs/' + packet['file']
            require(paired_receipt['files_sha256'][leaf] == packet['file_sha256'], 'Unbound earlier packet hash')
            TOOLS['tracked'](ROOT / 'polymarket_shared_benchmark_inputs_20261125' / leaf, bindings, packet['file_sha256'])
        rows.append({'event_date_et': day, 'event_group': data['event_group'], 'rule_sha256': early_rule,
                     'cutoff_utc': end, 'conditions': len(keys), 'contracts_with_archive_fills': with_fill,
                     'contracts_with_multiple_trade_seconds': multiple, 'shared_market_input_verified': day in paired,
                     'paired_offline_development_outputs_attested': day in paired,
                     'study_execution_evidence': 'not_established_in_this_cohort_audit',
                     'known_access': history[day]['strongest_attested_project_access'], 'holdout_eligibility': None})
    require((total_contracts, filled_count, multiple_count, fills) == tuple(coverage[name] for name in (
        'roster_contracts_on_read_days', 'contracts_with_any_fill', 'contracts_with_multiple_trade_seconds', 'archived_fills_in_window')),
        'Earlier archive totals do not reconcile')

    for day, data in later_events.items():
        keys = roster(data, 'condition_ids')
        require(not keys & conditions_seen and cutoff_matches(data['cutoff_utc'], day), 'Repeated condition or wrong later clock')
        conditions_seen.update(keys)
        if day in preflight_rows:
            packet = preflight_rows[day]
            network_input = later_packets[day]
            require(keys == audited[day] and data['shared_precutoff_market_packet_available']
                    and packet['event_group'] == data['event_group'] and packet['decision_time_utc'] == data['cutoff_utc']
                    and packet['paired_intent_conditions'] == 0 and packet['net_return_available'] is False
                    and network_input['event_group'] == packet['event_group'] and network_input['decision_time_utc'] == packet['decision_time_utc']
                    and network_input['packet_sha256'] == packet['common_input_sha256'],
                    'Later rule, packet, and quote terms do not reconcile')
            leaf = Path(network_input['packet_path'])
            require(preflight['evidence_sha256'][str(leaf)] == packet['common_input_sha256'], 'Unbound later packet hash')
            TOOLS['tracked'](leaf, bindings, packet['common_input_sha256'])
        rows.append({'event_date_et': day, 'event_group': data['event_group'], 'rule_sha256': late_rule,
                     'cutoff_utc': data['cutoff_utc'], 'conditions': len(keys), 'rule_evidence_tier': data['rule_evidence_tier'],
                     'shared_market_input_verified': day in preflight_rows, 'paired_offline_development_outputs_attested': False,
                     'study_execution_evidence': 'assessed_and_no_qualified_quote' if day in audited else 'not_assessed',
                     'known_access': history[day]['strongest_attested_project_access'],
                     'public_result_context_access': history[day]['public_result_context_access'], 'holdout_eligibility': None})

    require(len(later_events) == later_receipt['gamma_exact_rule_date_groups']
            and sum(len(row['condition_ids']) for row in later_events.values()) == later_receipt['gamma_exact_rule_condition_identities']
            and terms_receipt['quote_coordinates_with_admissible_execution_parameters'] == 0, 'Later aggregate scope changed')
    first_rows = [row for row in rows if row['rule_sha256'] == early_rule]
    scope = {'state': 'historical_rule_rosters_and_evidence_linked_by_exact_event_and_condition',
             'recorded_at_utc': datetime.now(UTC).isoformat(),
             'v1_prior_development': {'first_date_et': min(v1_dates), 'last_date_et': max(v1_dates), 'dates': len(v1_dates),
                                      'conditions': len(v1_rows), 'valid_fills': v1_receipt['observed']['valid_fills']},
             'earlier_v2': {'date_span_et': [earlier_span[0], earlier_span[-1]], 'calendar_days': len(earlier_span),
                            'dates_with_rule_and_archive_counts': len(earlier_dates), 'conditions': total_contracts,
                            'rule_sha256': early_rule, 'dates_with_verified_original_shared_method_inputs': len(paired),
                            'dates_with_counts_only_relative_to_paired_development': len(earlier_dates - paired.keys()),
                            'event_days_every_condition_with_fill': sum(row['contracts_with_archive_fills'] == row['conditions'] for row in first_rows),
                            'event_days_every_condition_with_multiple_trade_seconds': sum(row['contracts_with_multiple_trade_seconds'] == row['conditions'] for row in first_rows),
                            'contracts_per_event_counts': dict(size_distribution), 'previous_slug_lookup_gaps': missing},
             'later_rule': {'date_span_et': [min(later_events), max(later_events)], 'rule_sha256': late_rule,
                            'dates_matching_gamma_catalogue_rule': len(later_events), 'conditions': later_receipt['gamma_exact_rule_condition_identities'],
                            'dates_with_original_on_chain_rule': len(chain), 'conditions_with_original_on_chain_rule': len(chain_rows),
                            'dates_assessed_for_execution': len(audited), 'quotes_assessed': terms_receipt['paired_archive_quote_coordinates'],
                            'qualified_quotes': terms_receipt['quote_coordinates_with_admissible_execution_parameters'],
                            'dates_not_assessed_for_execution': len(later_events.keys() - audited.keys()),
                            'dates_with_separately_attested_public_result_context': sorted(day for day in later_events
                                if history[day]['public_result_context_access'] != 'not_attested')},
             'all_rule_and_input_and_execution_evidence_joined_dates': 0, 'paired_early_and_late_development_overlapping_dates': 0,
             'formal_holdout_dates_selected': 0, 'formal_protocol_frozen': False, 'settlement_outcome_values_read': 0,
             'new_fits_or_inference_calls': 0, 'strategy_returns_calculated': 0, 'orders_sent': 0, 'network_requests': 0,
             'source_files_sha256': bindings, 'runner_sha256': digest(Path(__file__).read_bytes()),
             'limits': ['Fills and distinct seconds are timestamp projections, not displayed quotes or historical receipt proofs.',
                        'A lack of execution assessment on a date is unknown. A public result-context entry does not establish exact-label access.',
                        'The operative rule fingerprints and provenance tiers describe source evidence separately. They do not select a candle definition or an evaluation cohort.']}
    return scope, sorted(rows, key=lambda row: row['event_date_et'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    output = parser.parse_args().output
    if output.exists():
        raise FileExistsError(output)
    report, rows = run()
    payload = ''.join(json.dumps(row, sort_keys=True) + '\n' for row in rows).encode()
    report['files_sha256'] = {'event_crosswalk.jsonl': digest(payload)}
    with TemporaryDirectory(dir=output.parent) as temporary:
        stage = Path(temporary) / output.name
        stage.mkdir()
        (stage / 'event_crosswalk.jsonl').write_bytes(payload)
        (stage / 'completion.json').write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
        stage.rename(output)
    print(json.dumps({key: report[key] for key in ('v1_prior_development', 'earlier_v2', 'later_rule')}, sort_keys=True))


if __name__ == '__main__':
    main()
