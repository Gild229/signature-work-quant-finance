import argparse
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import runpy
import subprocess
import tarfile
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
CAPACITY_SCRIPT = HERE / '84_check_polymarket_shared_input_token_capacity.py'
INTAKE_SCRIPT = HERE / '155_bind_btc_spot_quote_turnover_development.py'
CAPACITY = runpy.run_path(str(CAPACITY_SCRIPT))
SPOT = runpy.run_path(str(INTAKE_SCRIPT))
sha, digest_file, bound = (CAPACITY[key] for key in ('bytes_sha', 'digest_file', 'load_bound'))
DEFAULT = PROJECT / 'evidence/restart_20261009/polymarket_common_market_spot_capacity_20261126'
RULE = 'development_archive_format_only'
MINUTE_US = 60_000_000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def compact(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def local_file(project, member):
    path = Path(member['path']).resolve()
    require(path.is_relative_to(project) and path.stat().st_size == member['bytes']
            and digest_file(path) == member['sha256'], f'Preserved local runtime member differs: {path.name}')
    return path


def read_artifact(folder, name, bindings):
    return bound(folder / name, folder / 'completion.json', bindings)


def as_json(path, bindings, expected):
    raw = path.read_bytes()
    require(sha(raw) == expected, f'Bound bytes differ: {path.name}')
    bindings[str(path)] = expected
    return json.loads(raw)


def runtime(project, root, work, bindings):
    receipt_path = root / 'polymarket_smollm3_runtime_preservation_20261126/completion.json'
    raw = receipt_path.read_bytes()
    bindings[str(receipt_path)] = sha(raw)
    receipt = json.loads(raw)
    assets = {Path(row['preserved']['path']).suffix: local_file(project, row['preserved']) for row in receipt['assets']}
    model, archive = assets['.gguf'], assets['.gz']
    identity = Path(receipt['artifact_directory']) / 'identity'
    method_bytes = (identity / 'method_receipt.json').read_bytes()
    method = json.loads(method_bytes)
    template = identity / 'native_chat_template.jinja'
    require(sha(method_bytes) == CAPACITY['METHOD_SHA'] and not method['reasoning_enabled']
            and digest_file(model) == method['model']['sha256']
            and digest_file(template) == method['chat_template_sha256'] == CAPACITY['TEMPLATE_SHA'],
            'Model, method or template is inconsistent with the historical capacity probe')
    closure_path = local_file(project, receipt['runtime_identity']['archive_closure'])
    closure = json.loads(closure_path.read_bytes())
    for path in (identity / 'method_receipt.json', template, closure_path, model, archive):
        bindings[str(path)] = digest_file(path)
    with tarfile.open(archive, mode='r:gz') as stored:
        stored.extractall(work, filter='data')
    engine = (work / 'llama-b12721').resolve()
    found, resolved = [], []
    for row in closure['regular_files']:
        item = work / row['archive_member']
        require(item.is_file() and not item.is_symlink() and item.resolve().is_relative_to(engine)
                and digest_file(item) == row['sha256'], f'Fresh engine file differs: {item.name}')
        found.append(item)
    for row in closure['symbolic_links']:
        item = work / row['archive_member']
        target = item.resolve()
        require(item.is_symlink() and item.readlink().as_posix() == row['link_target']
                and target.is_relative_to(engine) and target == (work / row['resolved_member']).resolve()
                and digest_file(target) == row['resolved_sha256'], f'Fresh engine link differs: {item.name}')
        resolved.append(item)
    require(len(found) == 43 and len(resolved) == 18, 'Incomplete preserved distribution closure')
    tokenizer = engine / 'llama-tokenize'
    require(digest_file(tokenizer) == CAPACITY['TOKENIZER_SHA'], 'Unexpected native tokenizer executable')
    flags = method['engine_flags']
    context, reserve = int(flags[flags.index('--ctx-size') + 1]), method['max_tokens']
    return tokenizer, model, method, context, reserve


def native_tokens(tokenizer, model, payload):
    environment = {key: value for key, value in os.environ.items() if not key.startswith(('DYLD_', 'GGML_'))}
    result = subprocess.run([tokenizer, '--offline', '-m', model, '--stdin', '--ids', '--no-escape'], input=payload,
                            check=True, capture_output=True, timeout=45, env=environment)
    tokens = json.loads(result.stdout)
    require(type(tokens) is list and all(type(value) is int and value >= 0 for value in tokens), 'Invalid tokenizer response')
    return {'prompt_bytes': len(payload), 'prompt_sha256': sha(payload), 'prompt_tokens': len(tokens),
            'token_ids_sha256': sha(json.dumps(tokens, separators=(',', ':')).encode('ascii'))}


def source_cases(root, bindings):
    early_root = root / 'polymarket_shared_benchmark_inputs_20261125'
    early = json.loads(read_artifact(early_root, 'local_pairing_manifest.json', bindings))
    require(not early['outcome_files_read'] and not early['evaluation_split_selected'], 'Expected early label-free input ledger')
    for event in early['events']:
        name = f"inputs/{event['file']}"
        raw = read_artifact(early_root, name, bindings)
        require(sha(raw) == event['file_sha256'], 'Early packet identity differs from pairing ledger')
        packet = json.loads(raw)
        cutoff = datetime.fromisoformat(event['decision_time_utc'])
        starts = {Decimal(str(case['window_start_seconds_from_cutoff'])) for case in packet['cases']}
        require(packet['schema'] == 'polymarket_v2_common_inputs_v1' and starts == {Decimal(-21600)}
                and [case['case_id'] for case in packet['cases']] == list(event['case_to_condition'])
                and all(-21600 <= row[0] < 0 for case in packet['cases'] for row in case['observations']),
                'Early roster, relative times or market schema differ')
        yield {'date': event['event_date_et'], 'group': event['event_group'], 'start': cutoff - timedelta(hours=6),
               'cutoff': cutoff, 'market': packet, 'market_digest': sha(raw), 'source_file': str(early_root / name),
               'clock_basis': 'per_case_onchain_second_aggregated', 'conditions': len(packet['cases']),
               'observations': sum(len(case['observations']) for case in packet['cases']), 'anchor_raw': raw}
    late_root = root / 'polymarket_nov21_24_shared_market_transport_20261126'
    info = json.loads(read_artifact(late_root, 'transport_and_capacity_by_event.json', bindings))
    index_root = root / 'polymarket_nov21_24_shared_development_events_20261126'
    later = json.loads(read_artifact(index_root, 'event_index.json', bindings))
    require(later['development_only'], 'Expected later development index')
    for event, facts in zip(later['events'], info, strict=True):
        day = event['event_date_et']
        archive = Path(facts['transport_path'])
        require(day == facts['event_date_et'] and archive.resolve().is_relative_to(root.resolve())
                and event['packet_sha256'] == facts['source_packet_sha256'], 'Later archive provenance differs')
        packet = as_json(archive, bindings, facts['transport_sha256'])
        start, cutoff = map(datetime.fromisoformat, (packet['window_start_utc'], packet['cutoff_exclusive_utc']))
        require(packet['event_group'] == event['event_group'] and packet['event_date_et'] == day
                and start.isoformat() == event['start_inclusive_utc'] and cutoff.isoformat() == event['decision_time_utc']
                and cutoff - start == timedelta(hours=6), 'Later explicit dates or market clocks do not agree')
        trades, conditions = packet['trade_rows'], packet['conditions']
        require(len(trades) == event['observed_trade_rows'] and len(conditions) == event['condition_count']
                and all(0 <= row[0] < len(conditions) and 0 <= row[2] <= row[1] < 21_600_000 for row in trades),
                'Later compact event differs from observed counts or clocks')
        projected = {name: packet[name] for name in ('condition_index_base', 'token_index_order', 'trade_columns', 'trade_rows')}
        projected.update(schema=packet['schema_version'], window_start_seconds_from_cutoff=-21600,
                         conditions=[{'strike_usdt': row['strike_usdt']} for row in conditions])
        yield {'date': day, 'group': event['event_group'], 'start': start, 'cutoff': cutoff, 'market': projected,
               'market_digest': facts['transport_sha256'], 'source_file': str(archive),
               'initial_market_input_sha256': event['packet_sha256'], 'clock_basis': 'native_trade_archive_receipt_relative_ms',
               'conditions': len(conditions), 'observations': len(trades)}


def spot_block(packet, event):
    require(packet['event_group'] == event['group'] and packet['historical_available_at_utc'] is None
            and packet['decision_cutoff_utc'] == event['cutoff'].isoformat() and packet['window_start_utc'] == event['start'].isoformat()
            and packet['columns'] == list(SPOT['COLUMNS']), 'Spot and market event or clock differ')
    epoch_us = SPOT['SOURCE']['epoch_us']
    start_us, cutoff_us = (epoch_us(event[name]) for name in ('start', 'cutoff'))
    rows = []
    for index, row in enumerate(packet['rows']):
        opened = start_us + index * MINUTE_US
        require(len(row) == 8 and row[:2] == [opened, opened + MINUTE_US - 1]
                and opened + MINUTE_US < cutoff_us, 'Retained spot row crossed the exclusive completion bound')
        rows.append([(opened - cutoff_us) // 1_000_000, *row[2:]])
    require(len(rows) == 359 and rows[-1][0] == -120, 'Incomplete spot prefix')
    columns = ['open_seconds_from_nominal_cutoff', *SPOT['COLUMNS'][2:]]
    return {'asset': packet['asset'], 'column_order': columns, 'rows': rows, 'native_bar_interval_seconds': 60,
            'clock': 'nominal_archive_interval', 'available_at_cutoff_attested': False}


def save(path, raw, files):
    path.write_bytes(raw)
    files[path.name] = sha(raw)


def run(project, output):
    require(not output.exists(), 'Output already exists')
    root = project / 'evidence/restart_20261009'
    bindings = {str(path): digest_file(path) for path in (CAPACITY_SCRIPT, INTAKE_SCRIPT)}
    spot_source = root / 'polymarket_btc_spot_quote_turnover_20261126'
    notes = json.loads(read_artifact(spot_source, 'intake_by_event.json', bindings))
    notes = {note['window']['date']: note for note in notes if note['status'] == 'verified_projection'}
    events = list(source_cases(root, bindings))
    require(len(notes) == len(events) == 18 and set(notes) == {event['date'] for event in events}, 'Development cohorts differ')
    with TemporaryDirectory(prefix='sw-combined-capacity-', dir=output.parent) as scratch:
        work = Path(scratch).resolve()
        staging = work / output.name
        staging.mkdir()
        tokenizer, model, method, context, reserve = runtime(project, root, work, bindings)
        historical = project / 'work/polymarket_observed_development_20261126/agent/events/event_001/attempts/001/started.json'
        historical_bytes = historical.read_bytes()
        prior = json.loads(historical_bytes)
        bindings[str(historical)] = sha(historical_bytes)
        anchor = native_tokens(tokenizer, model, CAPACITY['rendered'](events[0]['anchor_raw'], method['system_prompt']))
        require(events[0]['market_digest'] == prior['input_sha256'] and method['method_version'] == prior['method_version']
                and all(anchor[key] == prior[old_key] for key, old_key in (('prompt_sha256', 'formatted_prompt_sha256'),
                    ('prompt_tokens', 'prompt_tokens'), ('token_ids_sha256', 'token_ids_sha256'))), 'Native tokenizer parity was not reproduced')
        cases, files = [], {}
        strict_cap = context - reserve - 1
        for event in events:
            day, group = event['date'], event['group']
            attachment = notes[day]
            spot_raw = read_artifact(spot_source, attachment['file'], bindings)
            require(attachment['window']['event_group'] == group and
                    ('initial_market_input_sha256' not in event or attachment['window']['polymarket_input_packet_sha256']
                     == event['initial_market_input_sha256']), 'Bound market input was not the source nominated alongside spot')
            spot = spot_block(json.loads(spot_raw), event)
            market_only = {'schema': 'common_market_spot_development_v1', 'role': RULE, 'market_clock': event['clock_basis'],
                           'market': event['market'], 'btc_spot': None}
            combined = compact({**market_only, 'btc_spot': spot})
            matched = json.loads(combined)
            require(matched['market'] == event['market'] and matched['btc_spot'] == spot, 'Serialization changed shared values')
            baseline = native_tokens(tokenizer, model, CAPACITY['rendered'](compact(market_only), CAPACITY['SYSTEM']))
            profile = native_tokens(tokenizer, model, CAPACITY['rendered'](combined, CAPACITY['SYSTEM']))
            filename = f'{day}_shared_development_candidate.json'
            save(staging / filename, combined, files)
            cases.append({'event_group': group, 'event_date_et': day, 'source_market_path': event['source_file'],
                          'cutoff_utc': event['cutoff'].isoformat(), 'market_file_sha256': event['market_digest'],
                          'spot_file_sha256': sha(spot_raw), 'condition_count': event['conditions'],
                          'market_observations': event['observations'], 'market_clock_basis': event['clock_basis'],
                          'spot_minutes': len(spot['rows']), 'derived_packet': filename, 'common_packet_sha256': sha(combined),
                          'market_only_neutral_prompt': baseline, 'combined_neutral_prompt': profile,
                          'spot_addition_tokens': profile['prompt_tokens'] - baseline['prompt_tokens'],
                          'tokens_remaining_after_reserve': strict_cap - profile['prompt_tokens'],
                          'combined_fits_historical_context_configuration': profile['prompt_tokens'] <= strict_cap,
                          'formal_input_eligible': False})
        save(staging / 'capacity_by_event.json', compact(cases), files)
        completion = {'state': 'historical_development_common_inputs_aligned_and_tokenized', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                      'formal_protocol_frozen': False, 'raw_archive_market_and_spot_events': len(cases),
                      'conditions': sum(item['condition_count'] for item in cases),
                      'spot_rows': sum(item['spot_minutes'] for item in cases), 'existing_context_tokens': context,
                      'existing_reserve_tokens': reserve, 'maximum_prompt_tokens_under_historical_budget': strict_cap,
                      'max_combined_neutral_prompt_tokens': max(item['combined_neutral_prompt']['prompt_tokens'] for item in cases),
                      'min_combined_neutral_prompt_tokens': min(item['combined_neutral_prompt']['prompt_tokens'] for item in cases),
                      'both_sources_fit_existing_context_count': sum(item['combined_fits_historical_context_configuration'] for item in cases),
                      'historical_template_parity_anchor': anchor, 'tokenizer_invocations': 2 * len(cases) + 1,
                      'network_requests': 0, 'inference_requests': 0, 'strategy_executions': 0, 'outcome_files_read': False,
                      'historical_spot_receipt_attested_events': 0, 'market_inputs_admitted_to_formal_runs': 0,
                      'files_sha256': files, 'source_files_sha256': bindings, 'runner_sha256': digest_file(Path(__file__)),
                      'limits': ['The market representations differ across archive cohorts. Early data remain per-case on-chain second aggregates, and later native rows retain archive-relative timestamp and lag semantics.',
                                 'Spot tags use nominal minute completion and earlier full-day ZIPs have no proved contemporaneous receipt. These packets are for offline development capacity only.',
                                 'Neutral fixed-date template. No estimate of generation, order timing, or final strategy prompt capacity.']}
        (staging / 'completion.json').write_bytes(compact(completion))
        require(not output.exists(), 'Output appeared during profiling')
        staging.rename(output)
    return completion


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path, default=DEFAULT)
    args = parser.parse_args()
    result = run(args.project.resolve(), args.output)
    print(result['state'], result['both_sources_fit_existing_context_count'], result['max_combined_neutral_prompt_tokens'])


if __name__ == '__main__':
    main()
