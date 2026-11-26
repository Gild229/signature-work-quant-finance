import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import runpy
from statistics import median
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
EVIDENCE = PROJECT / 'evidence/restart_20261009'
INPUTS = EVIDENCE / 'polymarket_shared_development_inputs_20261126'
INPUT_SHA = 'a40d971a122e126b583e82eea9641ec8e429f636d6af553678bc898025af7363'
REPRODUCTION = EVIDENCE / 'polymarket_development_reproduction_20261126/completion.json'
REPRODUCTION_SHA = '8d95deb4f311010df54c60f4612635319ceb62ba79d92e081c64131631be1dc2'
READER = HERE / '177_prepare_polymarket_shared_development_inputs.py'
OUTPUT = EVIDENCE / 'polymarket_common_horizon_coverage_20261126'
HORIZONS = (60, 300, 900)
MINUTE_CLOSES = set(range(-21540, 0, 60))
EARLY = 'per_case_onchain_second_aggregated'
LATE = 'native_trade_archive_receipt_relative_ms'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def bound(path, expected):
    raw = path.read_bytes()
    require(digest(raw) == expected, f'Source file changed: {path.name}')
    return raw


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def time_profiles(event, market):
    roster = event['conditions']
    size = event['condition_count']
    require(size == len(roster) == len({row['condition_id'] for row in roster}), 'Malformed event roster')
    if event['market_clock_basis'] == EARLY:
        require(market['schema'] == 'polymarket_v2_common_inputs_v1' and market['observation_columns'][0] == 'seconds_from_cutoff'
                and [row['case_id'] for row in roster] == [row['case_id'] for row in market['cases']], 'Early roster or clock changed')
        results = []
        for case in market['cases']:
            offsets = [row[0] for row in case['observations']]
            require(all(type(value) in (int, float) and -21600 <= value < 0 and value == int(value) for value in offsets)
                    and offsets == sorted(set(offsets)), 'Early observation seconds must be unique, ordered and pre-cutoff')
            results.append({int(value) for value in offsets})
        return results
    require(event['market_clock_basis'] == LATE and market['schema'] == 'polymarket_shared_market_transport_v1'
            and market['trade_columns'][:3] == ['condition_index', 'received_offset_ms', 'reported_receive_lag_ms']
            and market['condition_index_base'] == 0 and market['window_start_seconds_from_cutoff'] == -21600
            and len(market['conditions']) == size and [row['condition_index'] for row in roster] == list(range(size)),
            'Later roster or receipt clock changed')
    results = [set() for _ in roster]
    for slot, received_ms, lag_ms, *_ in market['trade_rows']:
        require(all(type(value) is int for value in (slot, received_ms, lag_ms)) and 0 <= slot < size
                and 0 <= lag_ms <= received_ms < 21_600_000, 'Later archive receipt offset outside the development window')
        results[slot].add((received_ms - 21_600_000) // 1000)
    return results


def minute_closes(offsets, grid):
    return {offset // 60 * 60 + 60 for offset in offsets} & grid


def pairs(marks, horizon):
    return sum(mark + horizon in marks for mark in marks)


def distribution(values):
    ordered = sorted(values)
    if not ordered:
        return None
    return {'count': len(ordered), 'min_seconds': ordered[0], 'median_seconds': median(ordered),
            'p90_nearest_rank_seconds': ordered[(9 * len(ordered) + 9) // 10 - 1], 'max_seconds': ordered[-1]}


def event_audit(event, packet):
    spot = packet['btc_spot']
    require(spot['available_at_cutoff_attested'] is False and spot['native_bar_interval_seconds'] == 60
            and spot['column_order'][0] == 'open_seconds_from_nominal_cutoff'
            and [row[0] for row in spot['rows']] == list(range(-21600, -60, 60)), 'Expected the exact strict pre-cutoff minute grid')
    profiles = time_profiles(event, packet['market'])
    marks = [minute_closes(offsets, MINUTE_CLOSES) for offsets in profiles]
    whole_event = set.intersection(*marks)
    rows, event_gaps = [], []
    for identity, offsets, observed in zip(event['conditions'], profiles, marks, strict=True):
        seconds = sorted(offsets)
        gaps = [later - earlier for earlier, later in zip(seconds, seconds[1:])]
        event_gaps.extend(gaps)
        rows.append({'condition_id': identity['condition_id'], 'seconds_with_observation': len(seconds),
                     'last_observation_age_at_cutoff_seconds': -seconds[-1] if seconds else None,
                     'successive_observed_second_gap': distribution(gaps), 'mark_minutes_on_btc_grid': len(observed),
                     'pairs_by_fixed_horizon_seconds': {str(h): pairs(observed, h) for h in HORIZONS}})
    return ({'event_group': event['event_group'], 'event_date_et': event['event_date_et'], 'cutoff_utc': event['cutoff_utc'],
             'market_clock_basis': event['market_clock_basis'], 'condition_count': len(rows),
             'conditions_with_observation': sum(bool(offsets) for offsets in profiles),
             'last_btc_close_offset_seconds': max(MINUTE_CLOSES), 'btc_historical_receipt_attested': False,
             'whole_roster_minutes': len(whole_event),
             'whole_roster_pairs_by_fixed_horizon_seconds': {str(h): pairs(whole_event, h) for h in HORIZONS},
             'conditions': rows}, event_gaps)


def cohort_report(events, gaps):
    conditions = [row for event in events for row in event['conditions']]
    fixed = {}
    for horizon in HORIZONS:
        key = str(horizon)
        pair_counts = [row['pairs_by_fixed_horizon_seconds'][key] for row in conditions]
        fixed[key] = {'possible_contract_grid_origins': len(conditions) * (len(MINUTE_CLOSES) - horizon // 60),
                      'contract_grid_origins_with_both_marks': sum(pair_counts),
                      'contracts_with_at_least_one_pair': sum(count > 0 for count in pair_counts),
                      'whole_roster_grid_origins_with_both_marks': sum(event['whole_roster_pairs_by_fixed_horizon_seconds'][key]
                                                                       for event in events)}
    return {'event_groups': len(events), 'conditions': len(conditions),
            'conditions_with_observation': sum(row['seconds_with_observation'] > 0 for row in conditions),
            'events_with_whole_roster_mark_on_btc_grid': sum(event['whole_roster_minutes'] > 0 for event in events),
            'longest_gap_and_distribution': distribution(gaps), 'fixed_horizon_support': fixed}


def derive():
    product = json.loads(bound(INPUTS / 'completion.json', INPUT_SHA))
    bound(READER, product['runner_sha256'])
    bound(HERE / '158_check_polymarket_reversible_packet_capacity.py', product['codec_sha256'])
    reader = runpy.run_path(str(READER))['read_event']
    prior = json.loads(bound(REPRODUCTION, REPRODUCTION_SHA))['historical_development_reconstruction']
    events = json.loads(bound(INPUTS / 'events.json', product['files_sha256']['events.json']))
    require(product['formal_input_admissions'] == 0 and len({event['event_group'] for event in events}) == len(events) == 18,
            'Expected 18 strictly development-only groups')
    audit, cohort_gaps = [], {EARLY: [], LATE: []}
    for source in events:
        event, _, packet, _ = reader(INPUTS, source['event_group'], INPUT_SHA)
        row, gaps = event_audit(event, packet)
        audit.append(row)
        cohort_gaps[event['market_clock_basis']].extend(gaps)
    cohorts = {clock: cohort_report([row for row in audit if row['market_clock_basis'] == clock], gaps)
               for clock, gaps in cohort_gaps.items()}
    require(cohorts[EARLY]['event_groups'] == prior['event_groups'] and cohorts[EARLY]['conditions'] == prior['paired_rows']
            and cohorts[EARLY]['longest_gap_and_distribution']['count'] == prior['quantitative_updates_reexecuted']
            and sum(row['conditions'] for row in cohorts.values()) == product['conditions'] == 198,
            'Timestamp-only reconstruction does not match the earlier numerical update count and exact rosters')
    require(minute_closes({-181, -180, -121, -120, -60}, {-120, -60}) == {-120, -60}
            and minute_closes({-60}, MINUTE_CLOSES) == set()
            and pairs({-180, -120, -60}, 60) == 2 and pairs({-180, -120, -60}, 300) == 0,
            'Grid edges or interval pairing are inconsistent')
    return {'hypothetical_horizons_seconds': HORIZONS, 'nominal_btc_minutes_per_event': len(MINUTE_CLOSES),
            'event_diagnostics': audit}, cohorts


def run(output, verify):
    report, cohorts = derive()
    leaf = 'coverage_by_event.json'
    body = encode(report)
    status = {'state': 'development_fixed_horizon_timestamp_support_checked', 'clock_separated_cohorts': cohorts,
              'input_receipt_sha256': INPUT_SHA, 'older_reproduction_receipt_sha256': REPRODUCTION_SHA,
              'runner_sha256': digest(Path(__file__).read_bytes()), 'files_sha256': {leaf: digest(body)},
              'model_calls': 0, 'formal_scoring_runs': 0, 'settlement_labels_opened': 0, 'new_market_requests': 0,
              'strategy_results': 0, 'fixed_horizon_adopted': False,
              'limits': ['Every observation is inside one of 18 previously inspected pre-cutoff inputs.',
                         'The early clock is archived on-chain sequence time; the later clock is archived receipt offsets. Later occupied seconds are descriptive and do not replicate an earlier Kalman fit.',
                         'A mark uses a trade timestamp in the preceding minute, never a carried-forward price. Both marks must have a nominal BTC close strictly before the original cutoff.',
                         'Minute marks are timestamp support only. Neither observed receipt for BTC nor executable quotes, settlements or forecasts were established.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require((output / leaf).read_bytes() == body and saved == status | {'recorded_at_utc': saved['recorded_at_utc']},
                'Coverage or source provenance did not reproduce')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-horizon-coverage-', dir=output.parent) as scratch:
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
    options = parser.parse_args()
    print(json.dumps(run(options.output, options.verify)['clock_separated_cohorts'], sort_keys=True, indent=2))
