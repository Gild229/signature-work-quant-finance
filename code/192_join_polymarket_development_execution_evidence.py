import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
OUTPUT = ROOT / 'polymarket_exact_roster_execution_evidence_20261126'
PINS = {
    'roster': ('development_token_crosswalk_20261126', '6bad39a7d6e913f9e4eade7c39278181008b4f1c0962bdd5d637007ba7b832ef'),
    'rocklabs': ('l2_academic_request_scope_20261126', 'eee0bd700bc5796409d7ab5dacd4ca8219323f6cc4cc17d279c2695ca2703ad2'),
    'telonex': ('telonex_catalog_20261126', '0592cb9fe2e9c822e2b815ddda1215d8e912acdb0f4c4d5f13663664edc0ad4b'),
    'early_audit': ('execution_quote_audit_20261125', 'de6f13c8ea755b539cfbf6cfdb5ec5a46cc3e28badb9b9df0988e9065065cdaa'),
    'early_intake': ('direct_book_intake_20261126', 'efbb8e390666d28b2ed2d7655b47340aa89f64c524722ea45094ba469e5a472c'),
    'early_identity': ('remaining_depth_token_identity_20261126', 'f5d64fe4c55c3ddf38769ec2c2e5ba206086bd630bf8c43303f06d07f8907f78'),
    'later_ladders': ('nov21_24_combined_direct_ladder_timeline_20261126', '415d8cf58f97baf8a58c8f34b3718ee2081aa7d3fa322f3c502b61a1012c9278'),
    'later_terms': ('nov21_24_execution_parameter_units_20261126', 'cebab4e21f0889f135ffc06cd9c6cbad704d7a827037cc11bf0fc5a66b8fd668'),
    'alternative_l2': ('alternative_l2_repository_metadata_20261126', 'aa0b2250664b9940029091192b1b5a0aa22c9316372ad0fff9382862007bc478'),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def utc(value):
    clock = datetime.fromisoformat(value)
    require(clock.utcoffset() == timedelta(0), 'Expected an explicit archived UTC timestamp')
    return clock


def derive():
    roots, receipts, sources = {}, {}, {}

    def read(path, pin):
        body = path.read_bytes()
        require(digest(body) == pin, f'Unexpected source content: {path.name}')
        sources[str(path)] = pin
        return body

    def leaf(key, name):
        path = roots[key] / name
        source = receipts[key]
        pin = source['output_files_sha256'][str(path)] if key == 'rocklabs' else source['files_sha256'][name]
        raw = read(path, pin)
        return [json.loads(line) for line in raw.splitlines()] if name.endswith('.jsonl') else json.loads(raw)

    for key, (folder, pin) in PINS.items():
        roots[key] = ROOT / f'polymarket_{folder}'
        receipts[key] = json.loads(read(roots[key] / 'completion.json', pin))
    events = leaf('roster', 'token_crosswalk.json')
    tokens, conditions = {}, {}
    for event in events:
        day, group, cutoff = (event[key] for key in ('event_date_et', 'event_group', 'cutoff_utc'))
        require(len(event['conditions']) == 11, 'Unexpected roster size')
        for condition in event['conditions']:
            market = condition['condition_id']
            require((day, market) not in conditions, 'Repeated condition in development roster')
            conditions[day, market] = dict(condition, event_group=group, cutoff_utc=cutoff)
            for side in ('yes', 'no'):
                asset = condition[f'{side}_asset_id']
                require((day, asset) not in tokens, 'Repeated native token in development roster')
                tokens[day, asset] = {'event_date_et': day, 'event_group': group, 'condition_id': market, 'asset_id': asset,
                                      'native_side': side, 'rocklabs_in_prepared_scope': False, 'telonex_nominal_catalog_range': None,
                                      'pmxt_pre_cutoff_snapshot_reported_utc': None, 'pmxt_later_clocked_snapshot_count': 0,
                                      'pmxt_later_full_ladders_retained': 0, 'pendulum_retained_valid_ladder_count': 0}
    require(len(events) == 18 and len(conditions) == 198 and len(tokens) == 396, 'Shared roster changed')

    def exact(day, market, asset, side=None):
        token = tokens.get((day, asset))
        require(token is not None and token['condition_id'] == market and (side is None or token['native_side'] == side.lower()),
                'Source claims a token outside its exact event, condition or side')
        return token

    request = leaf('rocklabs', 'rocklabs_request_scope.json')
    for event in request['events']:
        day = event['event_date_et']
        for condition in event['conditions']:
            market = condition['condition_id']
            require(conditions[day, market]['event_group'] == event['event_slug']
                    and utc(conditions[day, market]['cutoff_utc']) == utc(event['candidate_cutoff_utc']), 'Request event or cutoff differs')
            for side in ('yes', 'no'):
                exact(day, market, condition[f'{side}_asset_id'], side)['rocklabs_in_prepared_scope'] = True
    require(not request['rocklabs_data_received'], 'New provider data needs a separate intake')
    for item in leaf('telonex', 'availability.jsonl'):
        day = item['event_date_et']
        token = exact(day, item['condition_id'], item['asset_id'], item['outcome_side'])
        require(token['rocklabs_in_prepared_scope'] and item['verified_identity'] and item['target_date_in_full_depth_range']
                and item['full_depth_from_date'] <= day <= item['full_depth_to_date'], 'Provider catalog attribution differs')
        token['telonex_nominal_catalog_range'] = [item['full_depth_from_date'], item['full_depth_to_date']]
    early_quote = leaf('early_audit', 'development_quote_coverage.json')
    early_pre_cutoff_days = {event['event_date_et'] for event in early_quote['observations']}
    for event in early_quote['observations']:
        day, cutoff = event['event_date_et'], utc(event['candidate_cutoff_utc'])
        for item in event['assets']:
            token = exact(day, item['condition_id'], item['asset_id'])
            timestamp = item['latest_two_sided_book_received_utc']
            if timestamp is not None:
                require(utc(timestamp) < cutoff and item['book_rows'] > 0, 'Early report timestamp is not pre-cutoff')
                token['pmxt_pre_cutoff_snapshot_reported_utc'] = timestamp

    def mark_early(item, day, at, side, retained=False):
        market = item['condition_id']
        require(utc(at) >= utc(conditions[day, market]['cutoff_utc']), 'Early snapshot is not in the checked post-cutoff window')
        token = exact(day, market, item['asset_id'], side)
        token['pmxt_later_clocked_snapshot_count'] += 1
        token['pmxt_later_full_ladders_retained'] += retained

    intake = leaf('early_intake', 'book_intake.json')
    require(not intake['continuity_certified'], 'A new archived continuity claim needs separate review')
    for item in intake['snapshots']:
        require(item['status'] == 'displayed_two_sided_depth', 'Unexpected retained early ladder state')
        mark_early(item, item['event_date_et'], item['captured_at_utc'], item['outcome'], retained=True)
    early_clocked_windows = leaf('early_identity', 'snapshot_token_identities.json')['results']
    for event in early_clocked_windows:
        for item in event['snapshots']:
            require(event['identity_status'] == 'all_snapshot_ids_verified', 'Unverified early token observation')
            mark_early(item, event['date_et'], item['collector_received_at_utc'], item['token_side'])

    later = leaf('later_ladders', 'source_key_index.jsonl')
    for item in later:
        day, market = item['event_date_et'], item['condition_id']
        token = exact(day, market, item['asset_id'], item['outcome_token_side'])
        require(utc(item['received_at_utc']) >= utc(conditions[day, market]['cutoff_utc']), 'Later observation timing differs')
        if item['intake_status'] == 'direct_ladder_converted':
            require(item['state'] == 'valid_uncrossed_two_sided_depth' and item['native_level_arrays_retained'] is True,
                    'Valid later snapshot lacks retained arrays')
            token['pendulum_retained_valid_ladder_count'] += 1

    pair_source = leaf('later_ladders', 'same_archive_millisecond_pairs.jsonl')
    coordinates = {(item['event_date_et'], item['condition_id'], utc(item['archive_received_millisecond_utc']), item['segment'])
                   for item in pair_source}
    term_source = leaf('later_terms', 'paired_quote_parameter_admission.jsonl')
    term_coordinates = {(item['event_date_et'], item['condition_id'], utc(item['archive_receive_time_utc']), item['segment'])
                        for item in term_source}
    require(len(coordinates) == len(pair_source) == len(term_source) == len(term_coordinates) and coordinates == term_coordinates,
            'Later execution terms must cover the exact paired observation coordinates')
    by_condition = Counter((day, market) for day, market, _, _ in coordinates)
    admitted = Counter((row['event_date_et'], row['condition_id']) for row in term_source if row['quote_parameters_admitted_for_execution'])
    term_conditions = set()
    for item in leaf('later_terms', 'condition_parameter_status.json'):
        day, market = item['event_date_et'], item['condition_id']
        require((day, market) not in term_conditions, 'Repeated execution term condition')
        term_conditions.add((day, market))
        for side in ('yes', 'no'):
            exact(day, market, item[f'{side}_asset_id'], side)
        require(by_condition[day, market] == item['paired_displayed_depth_coordinates']
                and admitted[day, market] == item['quote_parameters_admitted_for_execution'], 'Coordinate and condition term counts differ')
    require(by_condition.keys() <= term_conditions and set(admitted) <= term_conditions, 'Unlinked term coordinates')

    pmdata = leaf('early_audit', 'pmdata_public_catalog_scope.json')['catalog_counts_by_date']
    alternative = receipts['alternative_l2']
    alternative_days = {item['date_utc']: item['listed_file_count'] for item in alternative['checked_date_directory_classifications']
                        if item['group'] == 'crypto_all' and item['table'] == 'books'}
    early_window_status = {event['date_et']: event['archive_window_status'] for event in early_clocked_windows}
    later_snapshot_dates = {item['event_date_et'] for item in later}
    event_summary = []
    for event in events:
        day = event['event_date_et']
        roster = [token for key, token in tokens.items() if key[0] == day]
        event_summary.append({'event_date_et': day, 'event_group': event['event_group'], 'roster_tokens': len(roster),
                              'rocklabs_scope_tokens': sum(token['rocklabs_in_prepared_scope'] for token in roster),
                              'telonex_catalog_tokens': sum(token['telonex_nominal_catalog_range'] is not None for token in roster),
                              'pmdata_nominal_catalog_conditions': pmdata[day]['within_catalog_date_range'] if day in pmdata else None,
                              'pmxt_pre_cutoff_reported_tokens': sum(token['pmxt_pre_cutoff_snapshot_reported_utc'] is not None
                                                                    for token in roster) if day in early_pre_cutoff_days else None,
                              'pmxt_separate_post_cutoff_window_status': early_window_status.get(day),
                              'pmxt_post_cutoff_clocked_tokens': sum(token['pmxt_later_clocked_snapshot_count'] > 0 for token in roster),
                              'pendulum_valid_ladder_tokens': sum(token['pendulum_retained_valid_ladder_count'] > 0
                                                                  for token in roster) if day in later_snapshot_dates else None,
                              'later_dated_terms_assessed_conditions': sum(date == day for date, _ in term_conditions),
                              'paired_book_coordinates_with_terms_review': sum(n for (date, _), n in by_condition.items() if date == day),
                              'admitted_term_coordinates': sum(n for (date, _), n in admitted.items() if date == day),
                              'alternative_public_threshold_book_files_listed': alternative_days.get(day)})
    condition_rows = [{'event_date_et': day, 'condition_id': market, 'event_group': condition['event_group'],
                       'later_dated_terms_assessed': (day, market) in term_conditions,
                       'paired_book_coordinates_with_terms_review': by_condition[day, market] if (day, market) in term_conditions else None,
                       'admitted_term_coordinates': admitted[day, market] if (day, market) in term_conditions else None,
                       'continuity_certified_by_this_join': False} for (day, market), condition in conditions.items()]
    totals = {'events': len(events), 'conditions': len(conditions), 'native_tokens': len(tokens),
              'rocklabs_prepared_scope_tokens': sum(row['rocklabs_scope_tokens'] for row in event_summary),
              'telonex_catalog_range_tokens': sum(row['telonex_catalog_tokens'] for row in event_summary),
              'pmdata_nominal_catalog_conditions': sum(row['pmdata_nominal_catalog_conditions'] or 0 for row in event_summary),
              'pmxt_pre_cutoff_reported_tokens': sum(row['pmxt_pre_cutoff_reported_tokens'] or 0 for row in event_summary),
              'pmxt_post_cutoff_clocked_tokens': sum(row['pmxt_post_cutoff_clocked_tokens'] for row in event_summary),
              'tokens_with_early_post_cutoff_retained_full_ladder': sum(token['pmxt_later_full_ladders_retained'] > 0 for token in tokens.values()),
              'tokens_with_later_retained_valid_ladder': sum(row['pendulum_valid_ladder_tokens'] or 0 for row in event_summary),
              'later_valid_ladders': sum(token['pendulum_retained_valid_ladder_count'] for token in tokens.values()),
              'catalog_and_clocked_post_cutoff_pmxt_token_overlap': sum(token['telonex_nominal_catalog_range'] is not None
                                                                       and token['pmxt_later_clocked_snapshot_count'] > 0 for token in tokens.values()),
              'later_dated_terms_assessed_conditions': len(term_conditions), 'later_paired_coordinates_reviewed': len(coordinates),
              'later_admitted_term_coordinates': sum(admitted.values())}
    require(totals['later_valid_ladders'] == receipts['later_ladders']['valid_ladders_reloaded']
            and totals['later_paired_coordinates_reviewed'] == receipts['later_terms']['paired_archive_quote_coordinates']
            and totals['later_admitted_term_coordinates'] == receipts['later_terms']['quote_coordinates_with_admissible_execution_parameters'],
            'Source evidence totals do not reconcile')
    return {'events': event_summary, 'conditions': condition_rows, 'tokens': list(tokens.values())}, totals, sources


def run(output, verify):
    report, totals, sources = derive()
    leaf = 'exact_roster_execution_evidence.json'
    body = encode(report)
    status = {'state': 'development_roster_data_evidence_joined_by_native_identity_and_archived_time',
              'coverage_totals': totals, 'source_files_sha256': sources, 'runner_sha256': digest(Path(__file__).read_bytes()),
              'files_sha256': {leaf: digest(body)}, 'market_requests': 0, 'model_calls': 0, 'formal_scoring_runs': 0,
              'strategy_results': 0, 'new_execution_admissions': 0,
              'limits': ['Prepared request scope and catalog metadata establish neither delivery nor time-specific books.',
                         'The provider file checks are tied to retained revisions and exact development dates. Null fields represent no applicable documented assessment.',
                         'Snapshot identities and recorded terms were joined without determining continuous book state, order arrival, or execution.',
                         'Early PMXT timestamp-only records and full ladders are counted separately. No strategy method or return was read.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require((output / leaf).read_bytes() == body and saved == status | {'recorded_at_utc': saved['recorded_at_utc']},
                'Saved evidence join no longer reproduces')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-exact-roster-evidence-', dir=output.parent) as scratch:
        stage = Path(scratch) / output.name
        stage.mkdir()
        receipt = status | {'recorded_at_utc': datetime.now(UTC).isoformat()}
        (stage / leaf).write_bytes(body)
        (stage / 'completion.json').write_bytes(encode(receipt))
        require(not output.exists(), 'Output appeared during computation')
        stage.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    print(json.dumps(run(args.output, args.verify)['coverage_totals'], sort_keys=True, indent=2))
