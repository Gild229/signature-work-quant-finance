from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from time import sleep

import pyarrow as pa
import pyarrow.parquet as pq


HERE = Path(__file__).resolve().parent
LATER_RUNNER = HERE / '88_capture_polymarket_later_direct_book_ladders.py'
LATER = runpy.run_path(str(LATER_RUNNER))
ROOT, SCAN, ARCHIVE, LEVELS, WITNESS = (LATER[key] for key in ('ROOT', 'SCAN', 'ARCHIVE', 'LEVELS', 'WITNESS'))
EARLY = ROOT / 'polymarket_nov21_24_v31_depth_20261126'
LATE = LATER['OUTPUT']
OUTPUT = ROOT / 'polymarket_nov21_24_early_direct_ladders_20261126'
IDENTITY_COLUMNS = LATER['IDENTITY_COLUMNS']
DURATION = timedelta(minutes=15)
VALID = 'valid_uncrossed_two_sided_depth'
EXPECTED = {'2026-11-21': 24, '2026-11-22': 48, '2026-11-23': 69, '2026-11-24': 71}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(content):
    return sha256(content).hexdigest()


def utc_string(value):
    utc = datetime.fromisoformat(value)
    require(utc.utcoffset() == timedelta(0) and utc.microsecond % 1000 == 0, 'Not a UTC millisecond archive clock')
    return utc.isoformat(timespec='milliseconds')


def key_from_previous(row):
    return (row['condition_id'], row['asset_id'], utc_string(row['venue_time_utc']), utc_string(row['collector_time_utc']))


def key_from_projection(row):
    return (row['condition_id'], row['asset_id'], utc_string(row['venue_at_utc']), utc_string(row['received_at_utc']))


def audit_preexisting():
    plans, hashes = LATER['bind_inputs']()
    depth = {row['event_date_et']: row for row in json.loads(SCAN['read_bound'](EARLY, 'date_depth_summary.json', hashes))}
    prior_rows = json.loads(SCAN['read_bound'](EARLY, 'snapshot_depth_summary.json', hashes))
    later_rows = SCAN['read_bound'](LATE, 'direct_ladders.jsonl', hashes)
    later_keys = set()
    for line in later_rows.splitlines():
        row = json.loads(line)
        later_keys.add((row['event_date_et'], row['source_file'], row['row_ordinal']))
    late_receipt = json.loads((LATE / 'completion.json').read_bytes())
    early_receipt = json.loads((EARLY / 'completion.json').read_bytes())
    require(digest(LATER_RUNNER.read_bytes()) == late_receipt['runner_sha256'], 'Pinned full-ladder method changed')
    require(early_receipt['runner_sha256'] == late_receipt['code_dependencies_sha256'][str(LATER['PARTITION_CODE'])],
            'Prior early summary and late projection use different recorded scan versions')
    allowed = {str(LATER_RUNNER): late_receipt['runner_sha256'], **late_receipt['code_dependencies_sha256']}
    require(all(digest(Path(path).read_bytes()) == expected for path, expected in allowed.items()), 'Pinned import code changed')
    partition_index = defaultdict(dict)
    for offset, row in enumerate(prior_rows):
        day, part = row['event_date_et'], row['archive_partition']
        key = key_from_previous(row)
        require(key not in partition_index[day, part], 'Prior identity is ambiguous without ordinals')
        partition_index[day, part][key] = (offset, row)
    require(len(prior_rows) == sum(EXPECTED.values()) and set(depth) == set(EXPECTED), 'Unexpected early audit scope')
    return plans, depth, partition_index, later_keys, hashes, allowed


def select_exact(rows, tokens, start, end, prior):
    selected, excluded = LATER['exact_books'](rows, tokens, start, end)
    require(not excluded, 'Earlier verified scope now has excluded archive clocks or ordinals')
    for _, identity in selected:
        require(datetime.fromisoformat(identity['venue_at_utc']) >= start, 'Venue timestamp precedes 66 window')
        key = key_from_projection(identity)
        require(key in prior, 'New projection has an identity outside the fixed 66 set')
        require(prior[key][1]['outcome_token_side'] == identity['outcome_token_side'], 'Token side changed')
    return selected


def read_ladders(reader, metadata, source, url, prior, groups, roster, start, end):
    part = metadata['file']
    identity = ARCHIVE['archive_head'](url, {'size': metadata['bytes'], 'sha256': metadata['sha256']})
    require(identity == source, 'Current archive object identity differs from 66')
    size = int(source['content-length'])

    def read(offset, length, purpose):
        return reader.read(part, url, source, offset, length, purpose)

    trailer = read(size - 8, 8, 'Parquet trailer')
    footer_size = int.from_bytes(trailer[:4], 'little')
    footer_at = size - 8 - footer_size
    require(trailer[4:] == b'PAR1' and 0 < footer_size <= 1024 * 1024 and footer_at >= 4, 'Unsafe Parquet footer')
    tokens = {(bytes.fromhex(condition[2:]), int(asset).to_bytes(32, 'big')): (condition, asset, side)
              for condition, ids in roster.items() for side, asset in ids.items()}
    results = []
    with TemporaryFile() as handle:
        handle.write(b'PAR1')
        handle.seek(footer_at)
        handle.write(read(footer_at, footer_size, 'Parquet footer') + trailer)
        handle.flush()
        parquet = pq.ParquetFile(handle, pre_buffer=False)
        actual_groups = [group for group, _ in ARCHIVE['find_book_groups'](parquet.metadata, [token[0] for token in tokens])]
        require(groups == actual_groups, 'Previously pinned book-only groups changed')
        for group in groups:
            metadata = parquet.metadata.row_group(group)
            columns = {metadata.column(i).path_in_schema: metadata.column(i) for i in range(metadata.num_columns)}

            def fetch(names):
                for name in names:
                    column = columns[name]
                    offset = column.dictionary_page_offset if column.has_dictionary_page else column.data_page_offset
                    length = column.total_compressed_size
                    require(4 <= offset < offset + length <= footer_at, 'Projected column exceeds Parquet data area')
                    handle.seek(offset)
                    handle.write(read(offset, length, f'book group {group} {name}'))
                handle.flush()

            fetch(IDENTITY_COLUMNS)
            identity_rows = parquet.read_row_group(group, columns=IDENTITY_COLUMNS, use_threads=False).to_pylist()
            selected = select_exact(identity_rows, tokens, start, end, prior)
            if not selected:
                continue
            fetch(LEVELS['DEPTH_PATHS'])
            levels = parquet.read_row_group(group, columns=LATER['LEVEL_COLUMNS'], use_threads=False)
            book_arrays = levels.take(pa.array([index for index, _ in selected])).to_pylist()
            results.extend((fields, arrays, group) for (_, fields), arrays in zip(selected, book_arrays, strict=True))
    require(Counter(key_from_projection(row) for row, _, _ in results) == Counter(prior.keys()),
            'Exact 66 identities fail multiplicity reconciliation')
    return results


def verify_and_export(day, entry, part, prior, triples, late_keys):
    sides = {(key[0], key[1]): prior_record['outcome_token_side'] for key, (_, prior_record) in prior.items()}
    verified, counts, _ = LEVELS['validate']([(key_from_projection(row), levels) for row, levels, _ in triples], sides)
    by_key = {key_from_previous(row): row for row in verified}
    require(len(by_key) == len(verified) == len(prior), 'Reprojected orderbook identities not unique')
    rows, ordinals = [], set()
    for identity, level_data, group in triples:
        key = key_from_projection(identity)
        prior_row_offset, expected = prior[key]
        observed = by_key[key]
        require({key: value for key, value in expected.items() if key not in ('event_date_et', 'archive_partition')}
                == observed, 'Reprojected orderbook differs from 66 level counts, status or touch')
        ordinal = identity['row_ordinal']
        require(ordinal not in ordinals and (day, part['file'], ordinal) not in late_keys,
                'Duplicate early source ordinal or overlap with 88')
        ordinals.add(ordinal)
        arrays = {name: None if level_data[name] is None else
                  [[str(level['price']), str(level['size'])] for level in level_data[name]] for name in LATER['LEVEL_COLUMNS']}
        rows.append({**identity, **arrays, 'record_type': 'direct_snapshot', 'state': observed['result'],
                     'bid_levels': observed['bid_levels'], 'ask_levels': observed['ask_levels'],
                     'source_file': part['file'], 'source_archive_sha256': part['sha256'], 'source_book_group': group,
                     'event_date_et': day, 'manifest_generation': entry['manifest_generation'],
                     'manifest_sha256': entry['manifest_sha256'], 'prior_66_zero_based_record_index': prior_row_offset})
    return rows, counts


def run_checks():
    source_market = b'\x02' * 32
    source_token = b'\x04' * 32
    condition, token = '0x' + source_market.hex(), str(int.from_bytes(source_token, 'big'))
    tokens = {(source_market, source_token): (condition, token, 'yes')}
    first = datetime(2000, 1, 1, tzinfo=UTC)
    last = first + DURATION
    row = {'event_type': 'book', 'market': source_market, 'asset_id': source_token, 'row_ordinal': 1,
           'timestamp': first, 'recv_lag_ms': 0}
    mintime = first.isoformat(timespec='milliseconds')
    prior = {(condition, token, mintime, mintime): (0, {'outcome_token_side': 'yes'})}
    selected = select_exact([row, {**row, 'timestamp': last}], tokens, first, last, prior)
    require(len(selected) == 1 and selected[0][1]['row_ordinal'] == 1, 'Window boundaries not enforced')
    for changed in ({'timestamp': first - timedelta(milliseconds=1), 'recv_lag_ms': 1},
                    {'timestamp': first + timedelta(milliseconds=1)}):
        try:
            select_exact([{**row, **changed}], tokens, first, last, prior)
        except ValueError:
            continue
        raise ValueError('Accepted an in-window receipt with an unbound venue/key')
    return ['inclusive_start_exclusive_end', 'precutoff_venue_rejected', 'inwindow_unbound_identity_rejected']


def gather(plans, depth, prior_index, late_keys):
    rows, events = [], []
    halt = False
    for day, roster, start, entry, origin, parts, groups in plans:
        earlier = depth[day]
        end = start + DURATION
        require(earlier['window_start_utc'] == start.isoformat() and earlier['window_end_utc'] == end.isoformat(),
                'Prior 66 window mismatch')
        part_summaries = {row['file']: row for row in earlier['archive_partition_summaries']}
        require(set(part_summaries) == {part['file'] for part in parts}
                and sum(len(prior_index[day, part['file']]) for part in parts) == EXPECTED[day]
                and EXPECTED[day] == earlier['counts']['matched_book_records'], 'Prior 66 partition scope mismatch')
        retained = []
        checks = []
        for part in parts:
            name = part['file']
            source = part_summaries[name]
            indexed = prior_index[day, name]
            require(source['counts']['matched_book_records'] == len(indexed)
                    and source['archive_url'] == f'{origin}/{name}', 'Prior 66 indexed part mismatch')
            check = {'source_file': name, 'bound_prior_rows': len(indexed), 'book_groups': groups[name]}
            if not indexed:
                checks.append({**check, 'state': 'retained_66_empty_window_no_request', 'new_range_reads': []})
                continue
            if halt:
                checks.append({**check, 'state': 'not_attempted_after_access_limit', 'new_range_reads': []})
                continue
            reader = WITNESS['BoundedRanges']()
            try:
                projected = read_ladders(reader, part, source['source_object_metadata'], source['archive_url'],
                                         indexed, groups[name], roster, start, end)
                reconciled, counts = verify_and_export(day, entry, part, indexed, projected, late_keys)
                require(counts == source['counts'], 'Prior 66 grouped orderbook counts changed')
                retained.extend(reconciled)
                check.update(state='fully_reconciled', valid_full_ladders=counts['records_by_status'].get(VALID, 0),
                             source_object_metadata=source['source_object_metadata'])
            except (ValueError, KeyError, RuntimeError, OSError, subprocess.SubprocessError, pa.ArrowException) as exc:
                stderr = getattr(exc, 'stderr', None)
                detail = stderr.decode(errors='replace').strip() if isinstance(stderr, bytes) else str(exc)
                halt = bool(re.search(r'\b(?:HTTP|error|status)\D{0,18}(?:401|403|429)\b', detail, re.I))
                check.update(state='unverified', reason=detail[:500])
            check['new_range_reads'] = reader.reads
            check['new_range_bytes_requested'] = reader.bytes_requested
            checks.append(check)
            sleep(0.45)
        require(len({row['row_ordinal'] for row in retained}) == len(retained), 'Duplicate early ordinal in the archive hour')
        rows.extend(sorted(retained, key=lambda row: (row['received_at_utc'], row['row_ordinal'])))
        events.append({'event_date_et': day, 'window_start_inclusive_utc': start.isoformat(),
                       'window_end_exclusive_utc': end.isoformat(), 'projection_complete': len(retained) == EXPECTED[day],
                       'expected_prior_records': EXPECTED[day], 'reconciled_ladders': len(retained),
                       'record_status_counts': dict(Counter(row['state'] for row in retained)), 'parts': checks})
        print(f"{day} reconciled={len(retained)}/{EXPECTED[day]} states={events[-1]['record_status_counts']}", flush=True)
    return rows, events


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    checks = run_checks()
    plans, depth, indexed, late_keys, hashes, code_hashes = audit_preexisting()
    rows, days = gather(plans, depth, indexed, late_keys)
    fully_reconciled = all(day['projection_complete'] for day in days)
    with TemporaryDirectory(dir=ROOT) as stage:
        target = Path(stage) / OUTPUT.name
        target.mkdir()
        ledger = target / 'direct_ladders.jsonl'
        ledger.write_text(''.join(json.dumps(row, sort_keys=True) + '\n' for row in rows))
        coverage = target / 'coverage_by_event.json'
        coverage.write_text(json.dumps(days, indent=2, sort_keys=True) + '\n')
        receipt = {'status': 'early_ladders_fully_reconciled' if fully_reconciled else 'early_ladders_partially_unverified',
                   'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                   'runner_sha256': digest(Path(__file__).read_bytes()), 'input_files_sha256': hashes,
                   'code_dependencies_sha256': code_hashes, 'files_sha256': {p.name: digest(p.read_bytes()) for p in (ledger, coverage)},
                   'fixed_dates_et': list(EXPECTED), 'prior_known_records': sum(EXPECTED.values()), 'reconciled_records': len(rows),
                   'valid_full_ladders': sum(row['state'] == VALID for row in rows),
                   'verifiable_earlier_rows_missing_in_this_projection': sum(EXPECTED.values()) - len(rows),
                   'event_windows_fully_reconciled': sum(row['projection_complete'] for row in days),
                   'bounded_range_cap_per_positive_part': WITNESS['RANGE_CAP'], 'bounded_byte_cap_per_positive_part': WITNESS['BYTE_CAP'],
                   'reused_no_record_parts_without_new_request': sum(check['state'] == 'retained_66_empty_window_no_request'
                                                                      for row in days for check in row['parts']),
                   'new_range_bytes_requested': sum(check.get('new_range_bytes_requested', 0) for row in days for check in row['parts']),
                   'artificial_checks': checks, 'provenance_sidecars_requested': 0, 'model_calls': 0, 'orders_simulated': 0,
                   'settlement_outcomes_read': False, 'continuous_book_verified': False, 'order_arrival_state_verified': False,
                   'limits': ['Reprojected exact retained snapshots within the four earlier 66 windows. Range compression may include other rows; only known identities are inspected for depth.',
                              'Native price/size strings preserve archived level order and precision. Empty and null arrays remain distinguishable. A one-sided row is not a valid two-sided book.',
                              'Missing provider projection is unverified, not an empty book. Verified snapshot evidence does not certify archive completeness, executable arrival or fills.']}
        (target / 'completion.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
        target.rename(OUTPUT)


if __name__ == '__main__':
    main()
