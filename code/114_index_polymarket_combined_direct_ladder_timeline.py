from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
LATE_RUNNER = HERE / '91_intake_polymarket_nov21_24_direct_ladders.py'
PRIOR = runpy.run_path(str(LATE_RUNNER))
ROOT, VALID, RAW_FILE = (PRIOR[key] for key in ('ROOT', 'VALID', 'RAW_FILE'))
EARLY = ROOT / 'polymarket_nov21_24_early_direct_ladders_20261126'
EARLY_SUMMARY = ROOT / 'polymarket_nov21_24_v31_depth_20261126'
WITNESS = ROOT / 'polymarket_nov21_24_late_book_witnesses_20261126'
OUTPUT = ROOT / 'polymarket_nov21_24_combined_direct_ladder_timeline_20261126'
INDEX_FILE = 'source_key_index.jsonl'
DIGEST = PRIOR['digest']
KEY_FIELDS = PRIOR['KEY_FIELDS']
NOMINAL = 'archive_0_15min'
TAIL = 'archive_15_60min'
SIDES = ('yes', 'no')
CHECK_FIELDS = ('event_date_et', 'condition_id', 'asset_id', 'outcome_token_side', 'source_record_sha256',
                'venue_at_utc', 'received_at_utc', 'source_file', 'manifest_generation', 'row_ordinal')
TOUCH_FIELDS = ('bid_levels', 'ask_levels', 'best_bid', 'best_ask', 'best_bid_size', 'best_ask_size')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def clock(value):
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    require(isinstance(moment, datetime) and moment.utcoffset() == timedelta(0), 'Expected an explicit UTC clock')
    return moment.astimezone(UTC)


def window(cutoff, start, end, observed):
    split = cutoff + timedelta(minutes=15)
    require(cutoff < split < cutoff + timedelta(hours=1) and (start, end) in ((cutoff, split), (split, cutoff + timedelta(hours=1))),
            'Unsupported archive window')
    require(start <= observed < end, 'Snapshot clock outside its original archive window')
    return NOMINAL if start == cutoff else TAIL


def source_key(ref):
    return ref['manifest_generation'], ref['source_file'], ref['row_ordinal']


def exact_record_key(ref):
    return base_key(ref) + source_key(ref)


def base_key(ref):
    return tuple(ref[field] for field in ('event_date_et', 'condition_id', 'asset_id'))


def normalized_view(row):
    return {**row, **{side: sorted(row[side], key=lambda pair: Decimal(pair[0]), reverse=side == 'bids')
                      for side in ('bids', 'asks')}}


def source_lines(raw):
    offset = 0
    for number, line in enumerate(raw.splitlines(keepends=True), start=1):
        yield number, offset, line, json.loads(line)
        offset += len(line)
    require(offset == len(raw), 'Source JSONL byte traversal incomplete')


def bind_inputs():
    later_raw, tokens, dates, later_capture, hashes = PRIOR['inputs']()
    earlier_raw, earlier_capture = PRIOR['bound'](EARLY, RAW_FILE, hashes)
    earlier_coverage, _ = PRIOR['bound'](EARLY, 'coverage_by_event.json', hashes)
    earlier_summaries, previous_66 = PRIOR['bound'](EARLY_SUMMARY, 'snapshot_depth_summary.json', hashes)
    earlier_day_summaries, _ = PRIOR['bound'](EARLY_SUMMARY, 'date_depth_summary.json', hashes)
    later_index, later_intake = PRIOR['bound'](PRIOR['OUTPUT'], PRIOR['INDEX_FILE'], hashes)
    prior_pairs, witness_receipt = PRIOR['bound'](WITNESS, 'same_archive_ms_pairs.jsonl', hashes)
    captures = {NOMINAL: earlier_capture, TAIL: later_capture}
    require(earlier_capture['event_windows_fully_reconciled'] == len(dates)
            and earlier_capture['verifiable_earlier_rows_missing_in_this_projection'] == 0
            and earlier_capture['settlement_outcomes_read'] is False and not earlier_capture['continuous_book_verified']
            and not earlier_capture['order_arrival_state_verified'], 'Incompatible early source readiness')
    require(later_intake['raw_ledger_sha256'] == DIGEST(later_raw)
            and later_intake['runner_sha256'] == DIGEST(LATE_RUNNER.read_bytes())
            and not later_intake['archive_arrival_book_verified'] and not later_intake['capture_continuity_verified'],
            'Incompatible 91 ladder intake')
    require(witness_receipt['capture_continuity_verified'] is False and witness_receipt['arrival_state_verified'] is False,
            'Unexpected upstream witness state')
    for capture in (earlier_capture, witness_receipt):
        for path, expected in capture['input_files_sha256'].items():
            require(DIGEST(Path(path).read_bytes()) == expected and hashes.get(path, expected) == expected,
                    f'Upstream source digest mismatch: {path}')
            hashes[path] = expected
    previous_hash = hashes[str(EARLY_SUMMARY / 'snapshot_depth_summary.json')]
    require(earlier_capture['input_files_sha256'][str(EARLY_SUMMARY / 'snapshot_depth_summary.json')] == previous_hash
            and earlier_capture['input_files_sha256'][str(EARLY_SUMMARY / 'completion.json')]
            == hashes[str(EARLY_SUMMARY / 'completion.json')]
            and previous_66['settlement_labels_read'] is False, 'Early point values do not bind to 66')
    hashes[str(LATE_RUNNER)] = later_intake['runner_sha256']
    for key, path in (('intake_47_sha256', PRIOR['BOOK_CODE']), ('paper_structure_45_sha256', PRIOR['PAPER_CODE']),
                      ('runner_sha256', Path(earlier_capture['runner']))):
        expected = (earlier_capture if key == 'runner_sha256' else later_intake)[key]
        require(DIGEST(path.read_bytes()) == expected, f'Changed retained intake code: {path}')
        hashes[str(path)] = expected
    raw = {NOMINAL: earlier_raw, TAIL: later_raw}
    return (raw, tokens, dates, captures, hashes, json.loads(earlier_coverage), json.loads(earlier_summaries),
            json.loads(earlier_day_summaries), [json.loads(line) for line in later_index.splitlines()],
            [json.loads(line) for line in prior_pairs.splitlines()])


def verify_early(row, line, number, offset, dates, tokens, previous):
    converted = normalized_view(row) if row['state'] == VALID else {key: val for key, val in row.items() if key not in ('bids', 'asks')}
    index = PRIOR['index_record'](converted, line, number, offset, tokens, dates)
    source = previous[row['prior_66_zero_based_record_index']]
    require(all(source[field] == row[field] for field in ('event_date_et', 'condition_id', 'asset_id', 'outcome_token_side'))
            and source['archive_partition'] == row['source_file'] and source['result'] == row['state']
            and clock(source['venue_time_utc']) == clock(row['venue_at_utc'])
            and clock(source['collector_time_utc']) == clock(row['received_at_utc']), 'Early source identity differs from 66')
    for field in TOUCH_FIELDS:
        require(source.get(field) == index.get(field), f'Early source touch or level count differs from 66: {field}')
    for array, count in (('bids', 'bid_levels'), ('asks', 'ask_levels')):
        require(len(row[array] or []) == source[count], 'Early native side count differs from 66')
    return {**index, 'prior_66_zero_based_record_index': row['prior_66_zero_based_record_index']}


def build_index(raw, tokens, dates, captures, early_days, previous, old_days, later_intake):
    old_days = PRIOR['keyed'](old_days, lambda row: row['event_date_et'])
    early_days = PRIOR['keyed'](early_days, lambda row: row['event_date_et'])
    require(set(early_days) == set(old_days) == set(dates), 'Earlier dates do not match the exact later cohort')
    early_links = {}
    for day, later in dates.items():
        early = early_days[day]
        prior = old_days[day]
        start, end = (clock(early[key]) for key in ('window_start_inclusive_utc', 'window_end_exclusive_utc'))
        require(early['projection_complete'] and start == later['cutoff'] and end == later['start']
                and early['reconciled_ladders'] == prior['counts']['matched_book_records']
                and early['record_status_counts'] == prior['counts']['records_by_status']
                and clock(prior['window_start_utc']) == start and clock(prior['window_end_utc']) == end
                and prior['manifest_generation'] == later['generation'], 'The paired archive window boundaries do not match')
        early_links[day] = {**later, 'start': start, 'end': end}
    joined, previous_refs, both_clock_keys, ordinal_in_hour = [], set(), set(), set()
    counts, states_by_segment = Counter(), defaultdict(Counter)
    later_records = PRIOR['keyed'](later_intake, lambda row: row['source_ledger_line_number'])
    for segment, body in raw.items():
        links = early_links if segment == NOMINAL else dates
        for number, offset, line, row in source_lines(body):
            day = row['event_date_et']
            link = links[day]
            row_window = window(link['cutoff'], link['start'], link['end'], clock(row['received_at_utc']))
            require(row_window == segment, 'Source row assigned to wrong archive segment')
            if segment == NOMINAL:
                own = verify_early(row, line, number, offset, links, tokens, previous)
                old_index = own['prior_66_zero_based_record_index']
                require(old_index not in previous_refs, 'Early source row repeated in 66 references')
                previous_refs.add(old_index)
            else:
                own = PRIOR['index_record'](row, line, number, offset, tokens, dates)
                require(own == later_records[number], 'Source row or normalized ladder changed versus 91 ledger')
            both_clocks = base_key(row) + (clock(row['received_at_utc']), clock(row['venue_at_utc']))
            event_ordinal = day, row['row_ordinal']
            require(both_clocks not in both_clock_keys and event_ordinal not in ordinal_in_hour,
                    'Duplicate archived condition/token clocks or duplicate hourly source ordinal')
            both_clock_keys.add(both_clocks)
            ordinal_in_hour.add(event_ordinal)
            joined.append({**own, 'segment': segment, 'event_group': link['event'],
                           'native_level_arrays_retained': all(field in row for field in ('bids', 'asks'))})
            counts[segment] += 1
            states_by_segment[segment, day][row['state']] += 1
    require(previous_refs == set(range(len(previous))) and counts[NOMINAL] == captures[NOMINAL]['reconciled_records']
            and counts[TAIL] == len(later_records) == captures[TAIL]['total_records'], 'Source records were silently omitted')
    for day in dates:
        observed_early = states_by_segment[NOMINAL, day]
        observed_late = states_by_segment[TAIL, day]
        late_cov = dates[day]['coverage']
        require(observed_early == early_days[day]['record_status_counts']
                and observed_late[VALID] == late_cov['valid_full_ladders']
                and sum(observed_late.values()) == late_cov['recorded_books'], 'Per-day snapshot counts changed')
    PRIOR['keyed'](joined, exact_record_key)
    return sorted(joined, key=lambda row: (row['event_date_et'], clock(row['received_at_utc']), row['row_ordinal']))


class ArchivedSnapshotLookup:
    def __init__(self, raw, joined, tokens):
        self._raw = raw
        self._tokens = tokens
        self._exact = PRIOR['keyed'](joined, exact_record_key)
        by_asset = defaultdict(list)
        for row in joined:
            by_asset[base_key(row)].append(row)
        self._timeline = {key: tuple(rows) for key, rows in by_asset.items()}
        self._clocks = {key: tuple(clock(row['received_at_utc']) for row in rows) for key, rows in by_asset.items()}

    def _asset_key(self, event_date_et, condition_id, asset_id):
        token = self._tokens.get((condition_id, asset_id))
        if token is None or token['event_date_et'] != event_date_et:
            raise KeyError((event_date_et, condition_id, asset_id))
        return event_date_et, condition_id, asset_id

    def timeline(self, event_date_et, condition_id, asset_id, *, start_inclusive_utc=None, end_exclusive_utc=None):
        key = self._asset_key(event_date_et, condition_id, asset_id)
        moments = self._clocks.get(key, ())
        start = clock(start_inclusive_utc) if start_inclusive_utc is not None else None
        end = clock(end_exclusive_utc) if end_exclusive_utc is not None else None
        require(start is None or end is None or start <= end, 'Interval end precedes start')
        first = 0 if start is None else bisect_left(moments, start)
        last = len(moments) if end is None else bisect_left(moments, end)
        return [dict(row) for row in self._timeline.get(key, ())[first:last]]

    def at_clock(self, event_date_et, condition_id, asset_id, received_at_utc, *, venue_at_utc=None):
        key = self._asset_key(event_date_et, condition_id, asset_id)
        instant = clock(received_at_utc)
        moments = self._clocks.get(key, ())
        rows = self._timeline.get(key, ())[bisect_left(moments, instant):bisect_right(moments, instant)]
        return [dict(row) for row in rows if venue_at_utc is None or clock(row['venue_at_utc']) == clock(venue_at_utc)]

    def by_source(self, event_date_et, condition_id, asset_id, manifest_generation, source_file, row_ordinal):
        key = self._asset_key(event_date_et, condition_id, asset_id)
        require(type(row_ordinal) is int and row_ordinal >= 0, 'Expected an exact nonnegative archive row ordinal')
        return dict(self._exact[key + (manifest_generation, source_file, row_ordinal)])

    def source_record(self, ref):
        retained = self._exact[exact_record_key(ref)]
        require(ref == retained, 'Snapshot reference differs from its bound index entry')
        raw = self._raw[retained['segment']]
        offset, length = (retained[key] for key in ('source_ledger_byte_offset', 'source_ledger_line_bytes'))
        line = raw[offset:offset + length]
        require(len(line) == length and DIGEST(line) == retained['source_record_sha256'], 'Source record digest mismatch')
        row = json.loads(line)
        require(all(row[field] == retained[field] for field in KEY_FIELDS), 'Source record exact identity mismatch')
        return row

    def paper_book(self, ref):
        row = self.source_record(ref)
        require(row['state'] == VALID and ref['intake_status'] == 'direct_ladder_converted',
                'Source record did not retain verified two-sided depth')
        book = PRIOR['convert'](normalized_view(row), ref['source_record_sha256'], self._tokens)
        require(all(ref[key] == value for key, value in PRIOR['touches'](book).items()), 'Ladder touch/size no longer matches')
        return book


def load_lookup(output=OUTPUT):
    output = Path(output)
    raw, tokens, _, _, hashes, *_ = bind_inputs()
    index, receipt = PRIOR['bound'](output, INDEX_FILE, {})
    require(receipt['runner_sha256'] == DIGEST(Path(__file__).read_bytes()) and receipt['input_files_sha256'] == hashes
            and receipt['source_ledgers_sha256'] == {segment: DIGEST(body) for segment, body in raw.items()},
            'Lookup receipt, code or bound source has changed')
    return ArchivedSnapshotLookup(raw, [json.loads(line) for line in index.splitlines()], tokens)


def pair_diagnostics(joined, prior_pairs):
    recorded_pairs = PRIOR['keyed'](prior_pairs, lambda row: (row['event_date_et'], row['condition_id'],
                                                              clock(row['archive_millisecond_utc'])))
    by_clock = defaultdict(lambda: defaultdict(list))
    for row in joined:
        received = clock(row['received_at_utc'])
        require(received.microsecond % 1000 == 0 and clock(row['venue_at_utc']).microsecond % 1000 == 0,
                'Source precision does not support exact archive millisecond comparisons')
        if row['state'] == VALID:
            by_clock[row['event_date_et'], row['condition_id'], received][row['outcome_token_side']].append(row)
    results, checked = [], set()
    for (day, condition, received), sides in sorted(by_clock.items()):
        if set(sides) != set(SIDES):
            continue
        segment, = {row['segment'] for side in SIDES for row in sides[side]}
        pair = {side: [{field: row[field] for field in CHECK_FIELDS} for row in sides[side]] for side in SIDES}
        pair_count = len(pair['yes']) * len(pair['no'])
        identical_venue = sum(clock(yes['venue_at_utc']) == clock(no['venue_at_utc']) for yes in pair['yes'] for no in pair['no'])
        witness_status = 'early_witness_not_checked_here'
        if segment == TAIL:
            key = day, condition, received
            source = recorded_pairs[key]
            witness_fields = tuple(field for field in CHECK_FIELDS[2:] if field != 'outcome_token_side')
            for side in SIDES:
                require(Counter(tuple(row[field] for field in witness_fields) for row in pair[side])
                        == Counter(tuple(row[field] for field in witness_fields) for row in source['snapshots'][side]),
                        'Recomputed late same-time pair differs from 92 source identity')
            witness_status = source['witness_pair_status']
            checked.add(key)
        results.append({'event_date_et': day, 'condition_id': condition, 'segment': segment,
                        'archive_received_millisecond_utc': received.isoformat(timespec='milliseconds'),
                        'yes_no_same_received_clock_combinations': pair_count,
                        'yes_no_same_received_and_venue_clock_combinations': identical_venue,
                        'source_snapshot_refs_by_side': pair, 'witness_pair_status': witness_status})
    require(checked == set(recorded_pairs), 'Some bound late witness pairs were not reconciled')
    return results


def verify_lookup(lookup, rows, dates):
    for ref in rows:
        literal = lookup.by_source(*exact_record_key(ref))
        require(literal == ref and ref in lookup.at_clock(*base_key(ref), ref['received_at_utc'], venue_at_utc=ref['venue_at_utc'])
                and ref in lookup.timeline(*base_key(ref)), 'Exact or chronological lookup differs from build input')
        if ref['state'] == VALID:
            lookup.paper_book(literal)
        else:
            require(lookup.source_record(literal)['state'] == ref['state'], 'Invalid original state was lost')
            try:
                lookup.paper_book(literal)
            except ValueError as exc:
                require(str(exc) == 'Source record did not retain verified two-sided depth', 'Unexpected invalid-book refusal')
            else:
                raise ValueError('Invalid book was treated as an intake book')
    anchor = dates[rows[0]['event_date_et']]
    first, split, last = (anchor[field] for field in ('cutoff', 'start', 'end'))
    require(window(first, first, split, first) == NOMINAL and window(first, split, last, split) == TAIL,
            'Boundary 15 minutes was assigned to the wrong source')
    for start, end, time in ((first, split, split), (split, last, last)):
        try:
            window(first, start, end, time)
        except ValueError:
            continue
        raise ValueError('Archive end was treated as inclusive')
    return ['all_exact_source_clock_and_timeline_lookups', 'all_valid_books_reconverted',
            'all_invalid_states_remain_addressable_and_ineligible_for_book_conversion', '15_minute_boundary_no_overlap',
            '60_minute_end_excluded']


def summarize(rows, pairs, dates):
    out = []
    for day, date_info in sorted(dates.items()):
        source = [row for row in rows if row['event_date_et'] == day]
        by_segment = {segment: dict(Counter(row['state'] for row in source if row['segment'] == segment))
                      for segment in (NOMINAL, TAIL)}
        same = [row for row in pairs if row['event_date_et'] == day]
        valid = [row for row in source if row['state'] == VALID]
        out.append({'event_date_et': day, 'event_group': date_info['event'],
                    'combined_window_start_inclusive_utc': date_info['cutoff'].isoformat(),
                    'archive_split_utc': date_info['start'].isoformat(), 'combined_window_end_exclusive_utc': date_info['end'].isoformat(),
                    'source_records': len(source), 'valid_full_ladders': len(valid), 'invalid_source_states': len(source) - len(valid),
                    'records_by_segment_and_state': by_segment,
                    'condition_received_clock_groups_with_valid_both_tokens': len(same),
                    'condition_received_and_venue_clock_groups_with_valid_both_tokens':
                        sum(row['yes_no_same_received_and_venue_clock_combinations'] > 0 for row in same),
                    'same_clock_group_counts_by_segment': dict(Counter(row['segment'] for row in same)),
                    'same_clock_witness_status_counts': dict(Counter(row['witness_pair_status'] for row in same))})
    return out


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    raw, tokens, dates, captures, hashes, early_days, previous, old_days, later_intake, prior_pairs = bind_inputs()
    rows = build_index(raw, tokens, dates, captures, early_days, previous, old_days, later_intake)
    checks = verify_lookup(ArchivedSnapshotLookup(raw, rows, tokens), rows, dates)
    pairs = pair_diagnostics(rows, prior_pairs)
    daily = summarize(rows, pairs, dates)
    with TemporaryDirectory(dir=ROOT) as stage:
        out = Path(stage) / OUTPUT.name
        out.mkdir()
        files = {}
        for name, objects in ((INDEX_FILE, rows), ('same_archive_millisecond_pairs.jsonl', pairs), ('snapshot_counts_by_date.json', daily)):
            payload = (''.join(json.dumps(row, sort_keys=True) + '\n' for row in objects) if name.endswith('.jsonl')
                       else json.dumps(objects, indent=2, sort_keys=True) + '\n').encode()
            (out / name).write_bytes(payload)
            files[name] = DIGEST(payload)
        receipt = {'status': 'combined_offline_direct_ladder_lookup_verified', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'runner': str(Path(__file__).resolve()), 'runner_sha256': DIGEST(Path(__file__).read_bytes()),
                   'input_files_sha256': hashes, 'files_sha256': files,
                   'source_ledgers_sha256': {segment: DIGEST(body) for segment, body in raw.items()},
                   'source_records_indexed': len(rows), 'valid_ladders_reloaded': sum(row['valid_full_ladders'] for row in daily),
                   'invalid_source_states_indexed': sum(row['invalid_source_states'] for row in daily),
                   'same_archive_received_clock_pair_groups': len(pairs),
                   'same_archive_received_and_venue_clock_pair_groups': sum(
                       row['yes_no_same_received_and_venue_clock_combinations'] > 0 for row in pairs),
                   'pair_groups_by_known_witness_status': dict(Counter(row['witness_pair_status'] for row in pairs)),
                   'lookup_checks': checks, 'network_calls': 0, 'model_calls': 0, 'orders_simulated': 0,
                   'continuity_verified': False, 'order_arrival_state_verified': False,
                   'settlement_outcomes_read': False, 'strategy_returns_calculated': False,
                   'limits': ['Index references the existing 111/88 immutable JSONL lines without copying ladders. Raw early arrays retain native ordering. Existing 47/45 conversion orders valid levels for its validated structure.',
                              'Timeline order is nominal archive receive UTC with deterministic source-ordinal order within ties. It is not a venue or matching sequence. Invalid point records remain available as source records.',
                              'Equal archive clocks do not prove synchronized venue receipt, persistent depth or strategy arrival. Later witness evidence is independently bound to 92. No early witness claim is made here.']}
        (out / 'completion.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
        out.rename(OUTPUT)
    print(f"indexed={len(rows)} valid={receipt['valid_ladders_reloaded']} same_archive_clock_groups={len(pairs)}", flush=True)


if __name__ == '__main__':
    main()
