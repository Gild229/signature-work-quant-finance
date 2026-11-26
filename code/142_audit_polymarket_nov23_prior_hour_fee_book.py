from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import runpy
from subprocess import CalledProcessError


HERE = Path(__file__).resolve().parent
PREFIX_RUNNER = HERE / '141_audit_polymarket_nov22_23_fee_book_witness.py'
MANIFEST_RUNNER = HERE / '72_audit_polymarket_nov24_precutoff_manifests.py'
PREFIX = runpy.run_path(str(PREFIX_RUNNER))
MANIFEST = runpy.run_path(str(MANIFEST_RUNNER))
BASE = PREFIX['BASE']
SOURCE = PREFIX['SOURCE']
ROOT = PREFIX['ROOT']
OUTPUT = ROOT / 'polymarket_nov23_prior_hour_fee_book_20261126'
DAY = '2026-11-23'
HOUR = datetime(2026, 11, 23, 4, tzinfo=UTC)
END = HOUR + timedelta(hours=1)
START = END - timedelta(seconds=10)
DEPTH_OK = 'valid_uncrossed_two_sided'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def exact_scope(bindings):
    folder = ROOT / 'polymarket_nov23_fee_book_witness_20261126'
    prefix_bytes = (folder / 'completion.json').read_bytes()
    prefix = json.loads(prefix_bytes)
    empty = BASE['bound'](folder.name, 'exact_prior_native_books.json', 'completed', bindings)
    target, manifest, origin, _, companion, _, start, end = PREFIX['inputs'](DAY, bindings)
    require(prefix['runner_sha256'] == SOURCE['digest'](PREFIX_RUNNER.read_bytes()) and
            prefix['status'] == 'completed' and prefix['finding'] == 'no_earlier_direct_native_row_in_scope' and
            prefix['lean_projection_complete'] and prefix['exact_native_books'] == prefix['valid_native_books'] == 0 and
            json.loads(empty) == [] and prefix['exact_fee_print'] == target and start == END and
            end == datetime.fromisoformat('2026-11-23T05:00:01.145000+00:00') and
            prefix['manifest_generation'] == manifest['manifest_generation'] and
            prefix['manifest_sha256'] == manifest['manifest_sha256'] and
            prefix['lean_file'] == target['source_archive_file'] and prefix['companion_file'] == companion['file'],
            'The Nov23 tagged T05 miss does not authorize the exact preceding-hour search')
    bindings[str(PREFIX_RUNNER)] = SOURCE['digest'](PREFIX_RUNNER.read_bytes())
    bindings[str(MANIFEST_RUNNER)] = SOURCE['digest'](MANIFEST_RUNNER.read_bytes())
    return target, manifest, origin, companion, SOURCE['digest'](prefix_bytes)


def paired_units(manifest):
    pairs = {}
    for entry in manifest['crypto_files']:
        key = entry['sub_tag'], entry['part']
        pair = pairs.setdefault(key, {})
        require(entry['role'] not in pair, 'Ambiguous role in a candidate source pair')
        pair[entry['role']] = entry
    require(bool(pairs) and all(set(pair) == {'lean', 'provenance'} for pair in pairs.values()),
            'Published candidate units do not bind lean and provenance files')
    return sorted(pairs.values(), key=lambda part: part['lean']['file'])


def read_witness(budget, origin, companion, ordinals):
    filename = companion['file']
    url = f'{origin}/{filename}'
    head = budget.open(filename, url, companion)
    rows, groups = BASE['WITNESS']['provenance_by_ordinal'](budget, url, head, ordinals)
    return rows, groups


def witness_code(row, primary):
    witness = row['source_witness']
    members = (row['witness_set'] or '').strip('|').split('|')
    if (not isinstance(primary, str) or not primary or not isinstance(witness, str) or not witness or
            witness not in members or type(row['is_primary_copy']) is not bool or
            row['is_primary_copy'] != (witness == primary) or type(row['sequence']) is not int or row['sequence'] < 0):
        return None
    return witness


def keep_point_facts(books, target, lean, manifest):
    venue_trade = datetime.fromisoformat(target['archive_venue_at_utc'])
    receipt_trade = datetime.fromisoformat(target['archive_received_at_utc'])
    milliseconds = timedelta(milliseconds=1)
    ordinals = {row['book_row_ordinal'] for row in books}
    require(len(ordinals) == len(books) and all(type(ordinal) is int and ordinal >= 0 for ordinal in ordinals),
            'Unusable or ambiguous lean ordinals in an exact candidate unit')
    for row in books:
        venue = datetime.fromisoformat(row['venue_at_utc'])
        receipt = datetime.fromisoformat(row['received_at_utc'])
        row.update(book_lean_file=lean['file'], manifest_generation=manifest['manifest_generation'],
                   collector_lead_ms=(receipt_trade - receipt) // milliseconds,
                   venue_lead_ms=(venue_trade - venue) // milliseconds,
                   eligible_prior_native_point=(row['depth_status'] == DEPTH_OK
                       and type(row['recv_lag_ms']) is int and row['recv_lag_ms'] >= 0
                       and START <= receipt < END and venue < venue_trade and receipt < receipt_trade))
        for side in ('bids', 'asks'):
            if side in row:
                row[f'{side}_levels'] = len(row.pop(side))


def run():
    bindings, results = {}, []
    budget = BASE['ScanBudget']()
    target, current, current_origin, current_companion, prefix_sha = exact_scope(bindings)
    report = {'status': 'manifest_unverified', 'development_only': True, 'event_date_et': DAY,
              'nominal_receive_start_utc_inclusive': START.isoformat(),
              'nominal_receive_end_utc_exclusive': END.isoformat(), 'prior_t05_prefix_receipt_sha256': prefix_sha,
              'source_parts': results, 'range_byte_cap': BASE['CAP'], 'manifest_requests': 0, 'retries': 0,
              'exact_retained_fee_trade': target, 'input_files_sha256': bindings,
              't05_trade_provenance_requested': False, 't05_book_rescan_requested': False,
              'same_recorder_session_verified': False, 'cross_hour_sequence_order_verified': False,
              'capture_continuity_verified': False, 'execution_verified': False, 'outcomes_read': False,
              'orders_submitted_or_simulated': 0, 'model_runs': 0,
              'limits': ['This is an independent, restricted earlier-hour search for a direct native observation.',
                         'The preceding T05 miss was only for the tagged BTC object and the first 1.145 seconds.',
                         'No global nearest quote, continuous depth, fee quote, order arrival or executable fill is inferred.',
                         'A matched published source-witness code does not identify the same recorder connection or sequence namespace.']}
    OUTPUT.mkdir(exist_ok=False)
    try:
        spec = MANIFEST['base_row'](HOUR)
        spec['event_date_et'] = DAY
        spec['diagnostic_cutoff_utc'] = current['diagnostic_cutoff_utc']
        spec['diagnostic_cutoff_et'] = current['diagnostic_cutoff_et']
        expected_url = f'https://dl.pendulumflow.com/v3.1/{DAY}/04/{DAY}T04.manifest.json'
        require(spec['manifest_url'] == expected_url, 'Unexpected date, hour or host for the one manifest request')
        report['manifest_requests'] = 1
        manifest, _ = MANIFEST['retrieve'](spec)
        report['manifest'] = manifest
        report['status'] = manifest['manifest_state']
        if report['status'] == 'published_crypto_pair':
            report['status'] = 'projection_unverified'
            origin = expected_url.rsplit('/', 1)[0]
            prior_primary = manifest['capture_metadata']['primary_witness']
            current_primary = current['capture_metadata']['primary_witness']
            potentials = []
            for unit in paired_units(manifest):
                lean, companion = unit['lean'], unit['provenance']
                diagnostics, books = [], []
                part = {'lean_file': lean['file'], 'companion_file': companion['file'], 'projected_groups': diagnostics,
                        'books': books, 'status': 'lean_projection_pending'}
                results.append(part)
                PREFIX['lean_scan'](budget, target, origin, lean, None, START, END, diagnostics, books)
                keep_point_facts(books, target, lean, manifest)
                part['status'] = 'lean_projection_complete'
                eligible = {row['book_row_ordinal']: row for row in books if row['eligible_prior_native_point']}
                if eligible:
                    rows, groups = read_witness(budget, origin, companion, set(eligible))
                    part['provenance_groups'] = groups
                    for ordinal, point in eligible.items():
                        point['book_provenance'] = rows[ordinal]
                        point['same_published_witness_code_as_t05_trade'] = None
                        code = witness_code(rows[ordinal], prior_primary)
                        if code and code == current_primary:
                            potentials.append((point, code))
            clock_nulls = sum(group['exact_token_clock_nulls'] for part in results for group in part['projected_groups'])
            report['exact_token_clock_nulls'] = clock_nulls
            report['status'] = 'projection_complete_with_unplaceable_clocks' if clock_nulls else 'projection_complete'
            if potentials:
                report['t05_trade_provenance_requested'] = True
                trade_ordinal = target['archive_row_ordinal']
                rows, groups = read_witness(budget, current_origin, current_companion, {trade_ordinal})
                trade = rows[trade_ordinal]
                trade_code = witness_code(trade, current_primary)
                report['t05_trade_provenance'] = {'source_file': current_companion['file'], 'record': trade,
                                                  'provenance_groups': groups, 'validated_source_witness': trade_code}
                for point, code in potentials:
                    if trade_code is not None:
                        point['same_published_witness_code_as_t05_trade'] = code == trade_code
    except CalledProcessError as exc:
        report.update(status='source_request_failed', failure=exc.stderr.decode('utf-8', errors='replace').strip())
    except (ValueError, OSError, KeyError, TypeError) as exc:
        explanation = f'{type(exc).__name__}: {exc}'
        report.update(status='range_cap_or_source_unverified' if 'budget' in str(exc) else 'projection_unverified',
                      failure=explanation)
    points = [row for part in results for row in part['books']]
    report.update(recorded_at_utc=datetime.now(UTC).isoformat(),
                  runner_sha256=SOURCE['digest'](Path(__file__).read_bytes()), head_attempts=budget.headers,
                  range_bytes_requested=budget.bytes_requested,
                  range_reads=[row for reader in budget.parts.values() for row in reader.reads],
                  exact_book_observations=len(points), prior_eligible_book_points=sum(
                      bool(row.get('eligible_prior_native_point')) for row in points),
                  same_published_witness_book_trade_points=sum(
                      row.get('same_published_witness_code_as_t05_trade') is True for row in points))
    name = OUTPUT / 'book_points_and_source_coverage.json'
    SOURCE['write_json'](name, results)
    report['files_sha256'] = {name.name: SOURCE['digest'](name.read_bytes())}
    del report['source_parts']
    SOURCE['write_json'](OUTPUT / 'completion.json', report)
    print(json.dumps({key: report[key] for key in ('status', 'manifest_requests', 'range_bytes_requested',
          'exact_book_observations', 'prior_eligible_book_points', 'same_published_witness_book_trade_points')}, indent=2))


if __name__ == '__main__':
    run()
