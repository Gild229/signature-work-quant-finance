import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import runpy
import subprocess

import pyarrow as pa
import pyarrow.compute as pc


HERE = Path(__file__).resolve().parent
NOV21_RUNNER = HERE / '139_audit_polymarket_nov21_fee_book_witness.py'
NOV22_RUNNER = HERE / '141_audit_polymarket_nov22_23_fee_book_witness.py'
NOV24_RUNNER = HERE / '77_audit_polymarket_nov24_book_trade_interval.py'
NOV21 = runpy.run_path(str(NOV21_RUNNER))
NOV22 = runpy.run_path(str(NOV22_RUNNER))
PRIOR = runpy.run_path(str(NOV24_RUNNER))
ROOT, SOURCE, WITNESS = (NOV21[key] for key in ('ROOT', 'SOURCE', 'WITNESS'))
TYPES = PRIOR['EVENT_TYPES']
COLUMNS = PRIOR['COLUMNS']
PRIMARY = 'p'
TIMES = {
    '2026-11-21': ('05:00:08.539', '05:00:08.555', 16, 'crypto'),
    '2026-11-22': ('05:00:01.049', '05:00:01.069', 20, 'crypto.bitcoin'),
}
START_TIE = 'start_millisecond_tie'
END_TIE = 'end_millisecond_tie'
INTERIOR = 'strict_interior'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def bind_day(day, hashes):
    folder = ROOT / f'polymarket_nov{day[-2:]}_fee_book_witness_20261126'
    books = NOV21['bound'](folder.name, 'exact_prior_native_books.json', 'completed', hashes)
    book, = json.loads(books)
    receipt = json.loads((folder / 'completion.json').read_bytes())
    for name, expected in receipt['input_files_sha256'].items():
        require(SOURCE['digest'](Path(name).read_bytes()) == expected, 'Retained point dependency changed')
        hashes[name] = expected
    runner = NOV21_RUNNER if day == '2026-11-21' else NOV22_RUNNER
    require(SOURCE['digest'](runner.read_bytes()) == receipt['runner_sha256'], 'Retained runner changed')
    hashes[str(runner)] = receipt['runner_sha256']
    hashes[str(NOV24_RUNNER)] = SOURCE['digest'](NOV24_RUNNER.read_bytes())

    args = NOV21['inputs'](hashes) if day == '2026-11-21' else NOV22['inputs'](day, hashes)
    target, manifest, origin, lean, companion, projection = args[:6]
    book_proof, trade_proof = (book[key] for key in ('book_provenance', 'trade_provenance'))
    book_utc, trade_utc = map(datetime.fromisoformat, (book['received_at_utc'], target['archive_received_at_utc']))
    book_venue, trade_venue = map(datetime.fromisoformat, (book['venue_at_utc'], target['archive_venue_at_utc']))
    first, last, milliseconds, shard = TIMES[day]
    require(receipt['lean_projection_complete'] and receipt['exact_native_books'] == receipt['valid_native_books'] == 1 and
            receipt['strictly_earlier_same_retained_witness_books'] == 1 and receipt['exact_fee_print'] == target and
            receipt['manifest_generation'] == manifest['manifest_generation'] == projection['manifest_generation'] and
            receipt['manifest_sha256'] == manifest['manifest_sha256'] == projection['manifest_sha256'] and
            manifest['capture_metadata']['primary_witness'] == PRIMARY and
            book_utc.isoformat(timespec='milliseconds') == f'{day}T{first}+00:00' and
            trade_utc.isoformat(timespec='milliseconds') == f'{day}T{last}+00:00' and
            trade_utc - book_utc == timedelta(milliseconds=milliseconds) and book_venue < trade_venue and
            book_venue + timedelta(milliseconds=book['recv_lag_ms']) == book_utc and trade_venue <= trade_utc and
            book['same_retained_primary'] and book['same_retained_witness'] and book['earlier_on_both_clocks'] and
            (book_proof['row_ordinal'], trade_proof['row_ordinal']) == (book['book_row_ordinal'], target['archive_row_ordinal']) and
            book_proof['row_ordinal'] != trade_proof['row_ordinal'] and target['aggregate_cash_transfer_verified'] and
            all(proof['source_witness'] == PRIMARY and proof['is_primary_copy'] is True and
                PRIMARY in proof['witness_set'].strip('|').split('|') for proof in (book_proof, trade_proof)) and
            lean['file'] == f'{day}T05.{shard}.parquet' == target['source_archive_file'] and
            companion['file'] == f'{day}T05.{shard}.provenance.parquet', 'Prior book/print bracket or source changed')
    heads = {row['file']: row for row in receipt['head_attempts']}
    require(set(heads) == {lean['file'], companion['file']} and
            heads[lean['file']]['object_identity'] == projection['object_identity'], 'Retained source identities differ')
    for item in (lean, companion):
        head = heads[item['file']]
        require(head['url'] == f"{origin}/{item['file']}" and
                int(head['object_identity']['content-length']) == item['bytes'] and
                head['object_identity']['x-bz-info-sha256'] == item['sha256'], 'Retained part does not match the manifest')
    point = {'condition_id': target['condition_id'], 'asset_id': target['asset_id'],
             'start_book_ordinal': book_proof['row_ordinal'], 'end_trade_ordinal': trade_proof['row_ordinal'],
             'start_book_sequence': book_proof['sequence'], 'end_trade_sequence': trade_proof['sequence'],
             'book_venue_utc': book_venue.isoformat(), 'trade_venue_utc': trade_venue.isoformat()}
    return point, (book_utc, trade_utc), manifest, lean, companion, heads


class NoPotentialGroup(ValueError):
    pass


def bracket_groups(metadata, condition, asset, start, end):
    selected = []
    for index in range(metadata.num_row_groups):
        group = metadata.row_group(index)
        columns = {column.path_in_schema: column for column in (group.column(i) for i in range(group.num_columns))}
        if not PRIOR['includes'](columns['market'].statistics, condition) or not PRIOR['includes'](columns['asset_id'].statistics, asset):
            continue
        clocks, lags = (columns[name].statistics for name in ('timestamp', 'recv_lag_ms'))
        kind = columns['event_type'].statistics
        lower = end if kind is not None and kind.has_min_max and kind.min == kind.max == 'book' else start
        if clocks is not None and clocks.has_min_max and lags is not None and lags.has_min_max:
            earliest = clocks.min + timedelta(milliseconds=lags.min)
            latest = clocks.max + timedelta(milliseconds=lags.max)
            if earliest > end or latest < lower:
                continue
        require(kind is not None and kind.has_min_max, f'Candidate row group {index} lacks event-type statistics')
        if not any(kind.min <= name <= kind.max for name in TYPES):
            continue
        require(kind.min == kind.max and kind.min in TYPES, f'Candidate row group {index} mixes potentially relevant event types')
        selected.append(index)
    if not selected:
        raise NoPotentialGroup('Pinned object metadata excludes the relevant event groups')
    return selected


def classify_rows(table, condition, asset, start, end, anchor_ordinals):
    same_key = pc.and_(pc.equal(table['market'].cast(pa.binary()), pa.scalar(condition, type=pa.binary())),
                      pc.equal(table['asset_id'].cast(pa.binary()), pa.scalar(asset, type=pa.binary())))
    observations, faults = {}, Counter()
    for row in table.filter(same_key).to_pylist():
        event_type, ordinal = row['event_type'], row['row_ordinal']
        require(event_type in TYPES and type(ordinal) is int and ordinal >= 0, 'Invalid update identity or ordinal')
        if ordinal in anchor_ordinals:
            continue
        venue, lag = row['timestamp'], row['recv_lag_ms']
        if venue is None or type(lag) is not int:
            faults['unplaceable_exact_token_rows'] += 1
            continue
        received = venue + timedelta(milliseconds=lag)
        if not start <= received <= end:
            continue
        require(event_type != 'book' or received == end, 'A pre-trade direct book disagrees with the retained exact-book check')
        require(ordinal not in observations, 'Duplicate row ordinal in the candidate bracket')
        boundary = START_TIE if received == start else END_TIE if received == end else INTERIOR
        observations[ordinal] = {'row_ordinal': ordinal, 'event_type': event_type,
                                 'update_side': PRIOR['side_label'](event_type, row['side']),
                                 'venue_at_utc': venue.isoformat(timespec='milliseconds'),
                                 'collector_received_at_utc': received.isoformat(timespec='milliseconds'),
                                 'clock_window': boundary, 'nonnegative_collector_lag': lag >= 0}
        if lag < 0:
            faults['negative_collector_lag_in_interval'] += 1
    return observations, dict(faults)


def scan(point, times, lean, companion, heads, report, budget):
    first, last = times
    condition = bytes.fromhex(point['condition_id'][2:])
    asset = int(point['asset_id']).to_bytes(32, 'big')
    lean_source = heads[lean['file']]
    lean_url = lean_source['url']
    identity = budget.open(lean['file'], lean_url, lean, lean_source['object_identity'])
    try:
        table, groups = WITNESS['projection'](budget, lean['file'], lean_url, identity, COLUMNS,
            lambda metadata: bracket_groups(metadata, condition, asset, first, last))
    except NoPotentialGroup:
        updates, issues, groups = {}, {}, []
    else:
        updates, issues = classify_rows(table, condition, asset, first, last,
                                       {point['start_book_ordinal'], point['end_trade_ordinal']})
    report.update(lean_row_groups=groups, timing_rejects=issues, ordinal_candidates=len(updates),
                  lean_projection_complete=True)
    if not updates:
        return []
    source = heads[companion['file']]
    url = source['url']
    proof_identity = budget.open(companion['file'], url, companion, source['object_identity'])
    provenance, groups = WITNESS['provenance_by_ordinal'](budget, url, proof_identity, set(updates))
    require(all(type(row['sequence']) is int and row['sequence'] >= 0 for row in provenance.values()),
            'Invalid provenance sequence metadata')
    report['provenance_row_groups'] = groups
    return PRIOR['join_witness'](updates, provenance)


def summarize(rows):
    primary = [row for row in rows if row['source_witness'] == PRIMARY and row['is_primary_copy'] and row['nonnegative_collector_lag']]
    others = [row for row in rows if row['source_witness'] != PRIMARY and row['nonnegative_collector_lag']]
    interior = [row for row in primary if row['clock_window'] == INTERIOR]
    return {'all_joined_archive_candidates': len(rows), 'retained_p_strict_interior': len(interior),
            'retained_p_start_millisecond_ties': sum(row['clock_window'] == START_TIE for row in primary),
            'retained_p_end_millisecond_ties': sum(row['clock_window'] == END_TIE for row in primary),
            'other_retained_witness_candidates': len(others),
            'other_retained_witness_by_clock_window': dict(Counter(row['clock_window'] for row in others)),
            'retained_p_interior_by_type': dict(Counter(row['event_type'] for row in interior)),
            'retained_p_interior_by_side': dict(Counter(row['update_side'] for row in interior))}


def run(day):
    output = ROOT / f'polymarket_nov{day[-2:]}_book_trade_interval_20261126'
    hashes = {}
    point, times, manifest, lean, companion, heads = bind_day(day, hashes)
    output.mkdir(exist_ok=False)
    budget = NOV21['ScanBudget']()
    rows = []
    report = {'status': 'archive_interval_unverified', 'development_only': True, 'event_date_et': day,
              'interval_utc': [time.isoformat(timespec='milliseconds') for time in times],
              'anchors': point, 'input_files_sha256': hashes, 'manifest_sha256': manifest['manifest_sha256'],
              'manifest_generation': manifest['manifest_generation'], 'manifest_url': manifest['manifest_url'],
              'manifest_requests': 0, 'retries': 0, 'range_byte_cap': NOV21['CAP'],
              'range_requests_per_object_cap': WITNESS['RANGE_CAP'], 'source_data_projection': COLUMNS,
              'pinned_source_objects': heads, 'projection_complete': False, 'counts': None,
              'price_or_size_columns_read': False, 'settlement_fields_read': False, 'orders_simulated': 0,
              'fill_eligibility_verified': False, 'capture_continuity_verified': False,
              'limits': ['Only the prior matched archive part and exact condition/token are in scope.',
                         'Pre-trade direct-book identity is reused from 139 or 141. Only end-millisecond new book ties are sought.',
                         'Endpoint ties are separate from strict interior updates. Sequence values are witness provenance, not a continuity test.',
                         'Witness receipt times are not order arrival, continuous displayed depth, or executable prices.']}
    try:
        rows = scan(point, times, lean, companion, heads, report, budget)
        counts = summarize(rows)
        complete = not report['timing_rejects']
        status = ('retained_p_updates_observed' if counts['retained_p_strict_interior'] else
                  'no_observed_retained_p_interior_updates') if complete else 'projection_read_with_clock_ambiguities'
        report.update(status=status, counts=counts, projection_complete=complete)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, pa.ArrowException) as error:
        report['blocker'] = f'{type(error).__name__}: {error}'
    name = output / 'interval_updates.json'
    SOURCE['write_json'](name, rows)
    reads = [row for reader in budget.parts.values() for row in reader.reads]
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(), head_attempts=budget.headers,
                  range_reads=reads, range_bytes_requested=budget.bytes_requested,
                  parquet_bytes_received=sum(row.get('bytes_received', 0) for row in reads),
                  files_sha256={name.name: SOURCE['digest'](name.read_bytes())},
                  runner_sha256=SOURCE['digest'](Path(__file__).read_bytes()))
    SOURCE['write_json'](output / 'completion.json', report)
    print(json.dumps({key: report[key] for key in ('status', 'projection_complete', 'counts',
                                                   'range_bytes_requested')}, indent=2))
    return 0 if report['projection_complete'] else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('date', choices=TIMES)
    parser.add_argument('--local-preflight', action='store_true')
    args = parser.parse_args()
    if args.local_preflight:
        point, times, manifest, lean, companion, heads = bind_day(args.date, {})
        print(json.dumps({'anchors': point, 'interval_utc': [time.isoformat() for time in times],
                          'generation': manifest['manifest_generation'], 'lean': lean['file'],
                          'companion': companion['file']}, indent=2))
    else:
        raise SystemExit(run(args.date))
