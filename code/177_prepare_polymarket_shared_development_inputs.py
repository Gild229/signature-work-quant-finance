import argparse
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
import json
import re
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
CODEC_PATH = HERE / '158_check_polymarket_reversible_packet_capacity.py'
CODEC = runpy.run_path(str(CODEC_PATH))
BASE = CODEC['PRIOR']
compact, sha, require = (BASE[key] for key in ('compact', 'sha', 'require'))
PROJECT = BASE['PROJECT']
EVIDENCE = 'evidence/restart_20261009'
OUTPUT = 'polymarket_shared_development_inputs_20261126'
SCHEMA = 'btc_polymarket_shared_development_v1'
PLAIN = 'polymarket_common_market_spot_capacity_20261126'
ENCODED = 'polymarket_reversible_market_spot_capacity_20261126'
DAILY = 'btc_daily_source_factor_components_november_complete_20261126'
EARLY = 'polymarket_shared_benchmark_inputs_20261125'
PINS = {
    PLAIN: 'dd365f216b3252043560dc0b20878cb3dd265b1dbcbef3a3d75c828e041ec5e3',
    ENCODED: '3de3079dfaab649f7a72251acb10f79c4addd86b5880649eebf67b7243c711db',
    DAILY: 'a119d0949ba3fa1217c2000e1859d4622c888265a81112b4f9e36c38a214dd9b',
    EARLY: '9c40b5834fca23cecfb6744a3d3af2b74e75e6bde0494deba565f8bc55c1f41a',
}
BINDING_SHA = '5e0c6c8dd973a992cd3eb51f5cc3770a8d18c47cf3c1c8f9055f811035a290b5'
CONDITION = re.compile(r'0x[0-9a-f]{64}')
DIGEST = re.compile(r'[0-9a-f]{64}')


def read(path, expected, bindings=None):
    raw = path.read_bytes()
    require(sha(raw) == expected, f'File digest differs: {path.name}')
    if bindings is not None:
        bindings[str(path)] = expected
    return raw


def index(rows, field):
    indexed = {row[field]: row for row in rows}
    require(len(indexed) == len(rows), f'Duplicate rows for {field}')
    return indexed


def condition_roster(root, row, market, early, bindings):
    group, cutoff, day = (row[key] for key in ('event_group', 'cutoff_utc', 'event_date_et'))
    path = Path(row['source_market_path']).resolve()
    require(path.is_relative_to(root.resolve()), 'Market source falls outside development evidence')
    source = json.loads(read(path, row['market_file_sha256'], bindings))
    if market['schema'] == 'polymarket_v2_common_inputs_v1':
        entry = early[group]
        require(entry['event_date_et'] == day and entry['decision_time_utc'] == cutoff
                and entry['file_sha256'] == row['market_file_sha256'] and source == market,
                'Early market packet or identity differs from the case ledger')
        roster = [{'case_id': case['case_id'], 'condition_id': entry['case_to_condition'][case['case_id']]}
                  for case in market['cases']]
        require({item['case_id'] for item in roster} == entry['case_to_condition'].keys()
                and all(-21600 <= observation[0] < 0 for case in market['cases']
                        for observation in case['observations']), 'Early clock or case mapping differs')
    else:
        require(market['schema'] == source['schema_version'] == 'polymarket_shared_market_transport_v1'
                and source['event_group'] == group and source['event_date_et'] == day
                and source['cutoff_exclusive_utc'] == cutoff and source['trade_rows'] == market['trade_rows']
                and [item['strike_usdt'] for item in source['conditions']] == [item['strike_usdt'] for item in market['conditions']]
                and all(0 <= lag <= received < 21600000 for _, received, lag, *_ in market['trade_rows']),
                'Later clock, strike order, or archived market bytes differ')
        roster = [{'condition_index': slot, 'condition_id': item['condition_id'],
                   'yes_asset_id': item['yes_asset_id'], 'no_asset_id': item['no_asset_id']}
                  for slot, item in enumerate(source['conditions'])]
    require(len(roster) == row['condition_count']
            and len({item['condition_id'] for item in roster if CONDITION.fullmatch(item['condition_id'])}) == len(roster),
            'Invalid or repeated condition identity')
    return roster


def unpack(payload, expected, feature_order):
    require(sha(payload) == expected['payload_sha256'], 'Shared development payload digest differs')
    packet = json.loads(payload)
    require(set(packet) == {'schema', 'market_spot', 'btc_daily_context'} and packet['schema'] == SCHEMA,
            'Unexpected shared development payload schema')
    transport = compact(packet['market_spot'])
    require(sha(transport) == expected['reversible_market_spot_sha256'], 'Market and minute transport differs')
    plain = CODEC['decode'](transport)
    require(sha(plain) == expected['plain_market_spot_sha256'], 'Restored market and minute bytes differ')
    daily = packet['btc_daily_context']
    require(set(daily) == {'feature_names', 'values', 'bar_end_seconds_from_nominal_cutoff', 'receipt_time_attested'}
            and daily['feature_names'] == feature_order and len(daily['values']) == len(feature_order)
            and all(type(value) is float and isfinite(value) for value in daily['values'])
            and type(daily['bar_end_seconds_from_nominal_cutoff']) is int
            and daily['bar_end_seconds_from_nominal_cutoff'] < 0 and daily['receipt_time_attested'] is False,
            'Daily feature order, values, or clock differs')
    return plain, daily


def prepare(project):
    root = project / EVIDENCE
    bindings = {}
    receipts = {name: json.loads(read(root / name / 'completion.json', digest, bindings)) for name, digest in PINS.items()}

    def leaf(folder, name):
        return read(root / folder / name, receipts[folder]['files_sha256'][name], bindings)

    plain_ledger = json.loads(leaf(PLAIN, 'capacity_by_event.json'))
    encoded_ledger = index(json.loads(leaf(ENCODED, 'reversible_capacity_by_event.json')), 'event_group')
    daily_raw = leaf(DAILY, 'daily_components_by_development_event.jsonl').splitlines(keepends=True)
    daily_rows = {json.loads(raw)['event_group']: raw for raw in daily_raw}
    bound = json.loads(read(root / DAILY / 'joint_candidate_input_binding.json', BINDING_SHA, bindings))
    joined = index(bound['bindings'], 'event_group')
    early = index(json.loads(leaf(EARLY, 'local_pairing_manifest.json'))['events'], 'event_group')
    feature_order = receipts[DAILY]['original_baseline_feature_order_reused']
    require(len(feature_order) == len(set(feature_order)) == 14
            and len({row['event_date_et'] for row in plain_ledger}) == 18
            and len({row['event_group'] for row in plain_ledger}) == len(plain_ledger) == 18
            and {row['event_group'] for row in plain_ledger} == encoded_ledger.keys() == joined.keys() == daily_rows.keys()
            and len(daily_rows) == len(daily_raw) == len(bound['bindings']) == bound['available_event_candidates']
            and bound['formal_method_input_admissions'] == 0
            and all(bound['source_receipts_sha256'][f'{EVIDENCE}/{folder}/completion.json'] == PINS[folder]
                    for folder in (DAILY, PLAIN)),
            'Source cohorts or development scope differ')
    events = []
    for row in plain_ledger:
        day, group, cutoff = (row[key] for key in ('event_date_et', 'event_group', 'cutoff_utc'))
        encoded, daily_line, join = encoded_ledger[group], daily_rows[group], joined[group]
        daily = json.loads(daily_line)
        original = leaf(PLAIN, row['derived_packet'])
        transport = leaf(ENCODED, encoded['reversible_packet'])
        require(row['formal_input_eligible'] is False and encoded['event_date_et'] == day
                and sha(original) == row['common_packet_sha256'] == join['shared_market_spot_packet_sha256']
                == encoded['source_packet_sha256'] == encoded['restored_packet_sha256']
                and sha(transport) == encoded['reversible_packet_sha256']
                and cutoff == daily['decision_cutoff_utc'] == join['cutoff_utc']
                and sha(daily_line) == join['separate_candidate_daily_component_row_sha256']
                and join['actual_historical_daily_row_availability_utc'] is None
                and daily['actual_historical_available_at_utc'] is None and daily['admitted_to_common_method_input'] is False,
                'Common sources differ by event, cutoff, raw bytes, or historical availability')
        decision, bar_end = map(datetime.fromisoformat, (cutoff, daily['source_bar_end_utc']))
        require(decision.utcoffset() == bar_end.utcoffset() == timedelta(0)
                and bar_end == decision.replace(hour=0, minute=0, second=0, microsecond=0) < decision
                and daily['required_previous_utc_day'] == (bar_end - timedelta(days=1)).date().isoformat(),
                'Daily bar does not close on the expected UTC boundary before cutoff')
        source = json.loads(original)
        spot = source['btc_spot']
        require(spot['available_at_cutoff_attested'] is False and spot['native_bar_interval_seconds'] == 60
                and [value[0] for value in spot['rows']] == list(range(-21600, -60, 60)),
                'Spot minutes or strict completion window differ')
        roster = condition_roster(root, row, source['market'], early, bindings)
        context = {'feature_names': feature_order, 'values': daily['source_components_in_original_order'],
                   'bar_end_seconds_from_nominal_cutoff': int((bar_end - decision).total_seconds()),
                   'receipt_time_attested': False}
        payload = compact({'schema': SCHEMA, 'market_spot': json.loads(transport), 'btc_daily_context': context})
        record = {key: row[key] for key in ('event_date_et', 'event_group', 'cutoff_utc', 'market_clock_basis', 'condition_count', 'spot_minutes')}
        record.update(file=f'{day}_shared_input.json', conditions=roster, payload_sha256=sha(payload),
                      plain_market_spot_sha256=sha(original), reversible_market_spot_sha256=sha(transport),
                      daily_source_row_sha256=sha(daily_line), daily_bar_end_utc=daily['source_bar_end_utc'],
                      daily_historical_receipt_utc=None, spot_historical_receipt_utc=None,
                      formal_input_eligible=False, prior_neutral_prompt=encoded['neutral_prompt'])
        restored, view = unpack(payload, record, feature_order)
        require(restored == original and compact(view['values']) == compact(daily['source_components_in_original_order']),
                'Common development transport changed the source bytes or numeric features')
        events.append((record, payload))
    conditions = [item['condition_id'] for record, _ in events for item in record['conditions']]
    require(len(set(conditions)) == len(conditions) == 198,
            'Development contract roster has a cross-event collision or omission')
    return events, feature_order, bindings


def read_event(directory, event_group, expected_receipt_sha256):
    receipt = json.loads(read(directory / 'completion.json', expected_receipt_sha256))
    records = json.loads(read(directory / 'events.json', receipt['files_sha256']['events.json']))
    row = index(records, 'event_group')[event_group]
    require(receipt['formal_input_admissions'] == 0 and row['formal_input_eligible'] is False
            and row['daily_historical_receipt_utc'] is None and row['spot_historical_receipt_utc'] is None,
            'This reader accepts only development input without attested historical spot delivery')
    payload = read(directory / row['file'], receipt['files_sha256'][row['file']])
    plain, daily = unpack(payload, row, receipt['daily_feature_names'])
    return row, payload, json.loads(plain), daily


def neutral_prompt(payload):
    return BASE['CAPACITY']['rendered'](payload, BASE['CAPACITY']['SYSTEM'])


def capacity_summary(records, cap):
    return {
        'strict_neutral_prompt_budget': cap,
        'minimum_neutral_prompt_margin': min(row['remaining_neutral_prompt_tokens'] for row in records),
        'events_within_neutral_prompt_budget': sum(row['remaining_neutral_prompt_tokens'] >= 0 for row in records),
    }


def build(project, output):
    require(not output.exists(), 'Output already exists')
    events, features, bindings = prepare(project)
    with TemporaryDirectory(prefix='sw-shared-development-', dir=output.parent) as scratch:
        staging = Path(scratch) / output.name
        staging.mkdir()
        tokenizer, model, _, context, reserve = BASE['runtime'](project, project / EVIDENCE, Path(scratch), bindings)
        cap = context - reserve - 1
        anchor_record, anchor_payload = events[0]
        original = json.loads(anchor_payload)['market_spot']
        anchor = BASE['native_tokens'](tokenizer, model, neutral_prompt(compact(original)))
        require(anchor == anchor_record['prior_neutral_prompt'],
                'Native tokenizer differs from the previously measured market/spot transport')
        files, records = {}, []
        for record, payload in events:
            measure = BASE['native_tokens'](tokenizer, model, neutral_prompt(payload))
            record.update(neutral_prompt=measure, remaining_neutral_prompt_tokens=cap - measure['prompt_tokens'])
            BASE['save'](staging / record['file'], payload, files)
            records.append(record)
        BASE['save'](staging / 'events.json', compact(records), files)
        binding = {'state': 'common_data_reader_verified_on_development_sample', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'events': len(records), 'conditions': sum(row['condition_count'] for row in records),
                   'reconstructed_minute_rows': sum(row['spot_minutes'] for row in records), 'daily_feature_names': features,
                   'byte_identical_market_spot_roundtrips': len(records), **capacity_summary(records, cap),
                   'tokenizer_invocations': len(records) + 1, 'formal_input_admissions': 0, 'outcomes_read': 0,
                   'model_inference_requests': 0, 'strategy_scoring_runs': 0, 'network_requests': 0,
                   'files_sha256': files, 'source_files_sha256': bindings,
                   'runner_sha256': BASE['digest_file'](Path(__file__)), 'codec_sha256': BASE['digest_file'](CODEC_PATH),
                   'limits': ['Absolute event identifiers and source seals are in the local index outside the shared payload.',
                              'Both market input schemas retain their own clocks and underlying archive limits.',
                              'The neutral template measures capacity only. This is not a selected representation or a benchmark strategy.']}
        raw = compact(binding)
        (staging / 'completion.json').write_bytes(raw)
        for record, original in events:
            _, actual, _, _ = read_event(staging, record['event_group'], sha(raw))
            require(actual == original, 'Generated packets do not round-trip through the shared reader')
        require(not output.exists(), 'Output appeared during preparation')
        staging.rename(output)
    return binding


def verify(project, output, receipt_sha256):
    receipt_path = output / 'completion.json'
    receipt = json.loads(read(receipt_path, receipt_sha256))
    expected, features, source_bindings = prepare(project)
    cap = json.loads(read(project / EVIDENCE / ENCODED / 'completion.json',
                          PINS[ENCODED]))['strict_prompt_token_budget']
    roster = {'events.json', *(row['file'] for row, _ in expected)}
    require(receipt['runner_sha256'] == BASE['digest_file'](Path(__file__))
            and receipt['codec_sha256'] == BASE['digest_file'](CODEC_PATH)
            and receipt['daily_feature_names'] == features and receipt['files_sha256'].keys() == roster
            and {entry.name for entry in output.iterdir()} == roster | {'completion.json'}
            and all(receipt['source_files_sha256'].get(path) == digest
                    for path, digest in source_bindings.items()), 'Shared reader, source pins, or output inventory differ')
    records = []
    for record, content in expected:
        actual, packet, _, _ = read_event(output, record['event_group'], receipt_sha256)
        require(packet == content and all(actual[key] == value for key, value in record.items()),
                'Independent source reconciliation differs from the output')
        formatted, measured = neutral_prompt(packet), actual['neutral_prompt']
        require(measured['prompt_bytes'] == len(formatted) and measured['prompt_sha256'] == sha(formatted)
                and type(measured['prompt_tokens']) is int and measured['prompt_tokens'] > 0
                and DIGEST.fullmatch(measured['token_ids_sha256'])
                and actual['remaining_neutral_prompt_tokens'] == cap - measured['prompt_tokens'],
                'Recorded neutral tokenization receipt is inconsistent')
        records.append(actual)
    require(all(receipt[key] == value for key, value in capacity_summary(records, cap).items()),
            'Recorded neutral capacity aggregate is inconsistent')
    return len(expected)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--verify', action='store_true')
    parser.add_argument('--receipt-sha256')
    args = parser.parse_args()
    project = args.project.resolve()
    output = (args.output or project / EVIDENCE / OUTPUT).resolve()
    if args.verify:
        pin = args.receipt_sha256 or BASE['digest_file'](output / 'completion.json')
        print('verified inputs and recorded capacity metadata', verify(project, output, pin))
    else:
        result = build(project, output)
        print(result['state'], result['events'], result['conditions'], result['events_within_neutral_prompt_budget'])


if __name__ == '__main__':
    main()
