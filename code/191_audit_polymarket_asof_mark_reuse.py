import argparse
from bisect import bisect_left
from datetime import UTC, datetime
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
GRID_RUNNER = HERE / '190_audit_polymarket_common_horizon_coverage.py'
GRID = runpy.run_path(str(GRID_RUNNER))
EVIDENCE, INPUTS, INPUT_SHA, HORIZONS, EARLY, LATE = (GRID[key] for key in (
    'EVIDENCE', 'INPUTS', 'INPUT_SHA', 'HORIZONS', 'EARLY', 'LATE'))
bound, encode, digest, require = (GRID[key] for key in ('bound', 'encode', 'digest', 'require'))
OUTPUT = EVIDENCE / 'polymarket_asof_mark_reuse_20261126'
PRIOR = GRID['OUTPUT'] / 'completion.json'
PRIOR_SHA = '1706f9c2a4490e4e259c346befb3da673e8585f78bd3be0e8e849c39780c9000'
MAX_AGE_SECONDS = (60, 300, 900, 1800, 3600, 7200)
COUNTS = ('candidate_contract_origins', 'without_prior_timestamp', 'over_age_limit', 'reused_timestamp', 'refreshed_timestamp',
          'candidate_event_origins', 'whole_roster_covered_origins', 'whole_roster_refreshed_origins')


def exact_tracks(event, market):
    seconds = GRID['time_profiles'](event, market)
    if event['market_clock_basis'] == EARLY:
        return [sorted(offset * 1000 for offset in track) for track in seconds]
    tracks = [set() for _ in seconds]
    for slot, received_ms, *_ in market['trade_rows']:
        tracks[slot].add(received_ms - 21_600_000)
    require(all({value // 1000 for value in track} == old for track, old in zip(tracks, seconds, strict=True)),
            'Exact archive offsets disagree with the earlier whole-second buckets')
    return [sorted(track) for track in tracks]


def latest_before(track, clock):
    position = bisect_left(track, clock)
    return track[position - 1] if position else None


def endpoint_status(start, end, start_ms, end_ms):
    if start is None or end is None:
        return None
    require(start < start_ms and end < end_ms and start <= end, 'An endpoint escaped the strict source timestamp cutoff')
    return max(start_ms - start, end_ms - end), end > start


def count_quality(origins, cap_ms):
    counts = dict.fromkeys(COUNTS, 0)
    for statuses in origins:
        counts['candidate_event_origins'] += 1
        counts['candidate_contract_origins'] += len(statuses)
        missing = sum(row is None for row in statuses)
        covered = [row for row in statuses if row is not None and row[0] <= cap_ms]
        refreshed = sum(row[1] for row in covered)
        counts['without_prior_timestamp'] += missing
        counts['over_age_limit'] += len(statuses) - missing - len(covered)
        counts['reused_timestamp'] += len(covered) - refreshed
        counts['refreshed_timestamp'] += refreshed
        counts['whole_roster_covered_origins'] += len(covered) == len(statuses)
        counts['whole_roster_refreshed_origins'] += refreshed == len(statuses)
    return counts


def audit_event(event, packet):
    spot = packet['btc_spot']
    require(spot['available_at_cutoff_attested'] is False and spot['native_bar_interval_seconds'] == 60
            and spot['column_order'][0] == 'open_seconds_from_nominal_cutoff', 'Spot nominal interval or receipt scope differs')
    closes = [(row[0] + 60) * 1000 for row in spot['rows']]
    require(closes == sorted(close * 1000 for close in GRID['MINUTE_CLOSES']), 'Nominal BTC bar grid changed')
    tracks = exact_tracks(event, packet['market'])
    marks = [[latest_before(track, close) for track in tracks] for close in closes]
    horizon_results = {}
    for horizon in HORIZONS:
        step = horizon // 60
        rows = []
        for i, (start, end) in enumerate(zip(marks, marks[step:])):
            left, right = closes[i], closes[i + step]
            rows.append([endpoint_status(earlier, later, left, right) for earlier, later in zip(start, end, strict=True)])
        horizon_results[str(horizon)] = {str(cap): count_quality(rows, cap * 1000) for cap in MAX_AGE_SECONDS}
    return {key: event[key] for key in ('event_group', 'event_date_et', 'market_clock_basis', 'cutoff_utc')} | {
        'nominal_btc_historical_receipt_attested': False, 'conditions': len(tracks), 'horizon_by_max_age': horizon_results}


def summarize(events, prior):
    summary = {}
    for clock in (EARLY, LATE):
        cohort = [event for event in events if event['market_clock_basis'] == clock]
        baseline = prior['clock_separated_cohorts'][clock]
        require(len(cohort) == baseline['event_groups'] and sum(event['conditions'] for event in cohort) == baseline['conditions'],
                'Event group or condition population differs from the earlier timestamp audit')
        levels = {}
        for horizon in HORIZONS:
            h = str(horizon)
            by_age = {}
            for cap in MAX_AGE_SECONDS:
                k = str(cap)
                rows = [event['horizon_by_max_age'][h][k] for event in cohort]
                counts = {name: sum(row[name] for row in rows) for name in COUNTS}
                require(counts['candidate_contract_origins'] == sum(counts[name] for name in COUNTS[1:5])
                        and counts['whole_roster_refreshed_origins'] <= counts['whole_roster_covered_origins']
                        and (cap > horizon or counts['reused_timestamp'] == 0), 'Category balance or strict endpoint constraint failed')
                counts['event_groups_with_whole_roster_covered_origin'] = sum(row['whole_roster_covered_origins'] > 0 for row in rows)
                by_age[k] = counts
            previous = baseline['fixed_horizon_support'][h]
            first = by_age['60']
            require((first['candidate_contract_origins'], first['refreshed_timestamp'], first['whole_roster_covered_origins'])
                    == (previous['possible_contract_grid_origins'], previous['contract_grid_origins_with_both_marks'],
                        previous['whole_roster_grid_origins_with_both_marks']), 'One-minute age case must reproduce the previous minute-pair counts')
            for field in ('refreshed_timestamp', 'reused_timestamp', 'whole_roster_covered_origins', 'whole_roster_refreshed_origins'):
                values = [counts[field] for counts in by_age.values()]
                require(values == sorted(values), f'Coverage decreased as the age restriction relaxed: {field}')
            levels[h] = by_age
        summary[clock] = {'events': len(cohort), 'conditions': baseline['conditions'], 'horizon_by_max_age': levels}
    return summary


def verify_boundaries():
    require(latest_before([-61_000, -60_000, -59_999], -60_000) == -61_000
            and latest_before([-60_000, -59_999], -60_000) is None, 'An endpoint timestamp tied at the cutoff was admitted')
    marks = [endpoint_status(-1, -1, 0, 300_000), endpoint_status(-1, 299_999, 0, 300_000),
             endpoint_status(-300_000, 0, 0, 300_000), endpoint_status(None, 299_999, 0, 300_000)]
    exact = count_quality([marks], 300_000)
    loose = count_quality([marks], 300_001)
    require((exact['refreshed_timestamp'], exact['reused_timestamp'], exact['over_age_limit'], exact['without_prior_timestamp'])
            == (2, 0, 1, 1) and loose['reused_timestamp'] == 1, 'Inclusive cap, recency or missingness classification failed')


def run(output, verify):
    prior = json.loads(bound(PRIOR, PRIOR_SHA))
    bound(GRID_RUNNER, prior['runner_sha256'])
    shared = json.loads(bound(INPUTS / 'completion.json', INPUT_SHA))
    reader = GRID['READER']
    bound(reader, shared['runner_sha256'])
    bound(HERE / '158_check_polymarket_reversible_packet_capacity.py', shared['codec_sha256'])
    read_event = runpy.run_path(str(reader))['read_event']
    roster = json.loads(bound(INPUTS / 'events.json', shared['files_sha256']['events.json']))
    require(len({row['event_group'] for row in roster}) == len(roster) == 18 and shared['formal_input_admissions'] == 0,
            'Expected the same inspected event population')
    verify_boundaries()
    events = []
    for row in roster:
        event, _, packet, _ = read_event(INPUTS, row['event_group'], INPUT_SHA)
        events.append(audit_event(event, packet))
    coverage = summarize(events, prior)
    leaf = 'asof_coverage_by_event.json'
    payload = encode({'hypothetical_horizons_seconds': HORIZONS, 'hypothetical_age_limits_seconds': MAX_AGE_SECONDS, 'events': events})
    status = {'state': 'development_asof_timestamp_reuse_measured', 'clock_separated_cohorts': coverage,
              'source_receipts_sha256': {str(INPUTS / 'completion.json'): INPUT_SHA, str(PRIOR): PRIOR_SHA},
              'runner_sha256': digest(Path(__file__).read_bytes()), 'files_sha256': {leaf: digest(payload)},
              'age_or_horizon_selected': False, 'settlement_labels_opened': 0, 'formal_scoring_runs': 0,
              'new_market_requests': 0, 'model_calls': 0, 'strategy_results': 0,
              'limits': ['Counts describe the latest retained timestamp strictly before each nominal BTC minute close, with an inclusive age limit on both endpoints.',
                         'Early observations are on-chain second aggregates. Later observations use exact archived receiver millisecond offsets on any native token.',
                         'Same timestamp refers to the same latest observed time bucket. A changed bucket does not require a price change or establish a common-token quote or executable price.',
                         'Only previously inspected pre-cutoff inputs were used. Pair counts overlap and are not independent. No prediction or realized return was calculated.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require((output / leaf).read_bytes() == payload and saved == status | {'recorded_at_utc': saved['recorded_at_utc']},
                'Saved coverage no longer reproduces')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-asof-mark-reuse-', dir=output.parent) as scratch:
        staging = Path(scratch) / output.name
        staging.mkdir()
        receipt = status | {'recorded_at_utc': datetime.now(UTC).isoformat()}
        (staging / leaf).write_bytes(payload)
        (staging / 'completion.json').write_bytes(encode(receipt))
        require(not output.exists(), 'Output appeared during computation')
        staging.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    result = run(args.output, args.verify)
    print(json.dumps({clock: cohort['horizon_by_max_age']['300'] for clock, cohort in result['clock_separated_cohorts'].items()},
                     sort_keys=True, indent=2))
