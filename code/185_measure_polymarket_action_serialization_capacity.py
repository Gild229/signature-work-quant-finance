import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
import json
import os
import runpy
import subprocess
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PAIR_PATH = HERE / '180_bind_polymarket_development_pair_requests.py'
PAIR = runpy.run_path(str(PAIR_PATH))
INPUT, ACTION = PAIR['INPUT'], PAIR['ACTION']
BASE = INPUT['BASE']
PROJECT, EVIDENCE, compact, require, sha = (PAIR[key] for key in ('PROJECT', 'EVIDENCE', 'compact', 'require', 'sha'))
CROSSWALK_SHA = '6bad39a7d6e913f9e4eade7c39278181008b4f1c0962bdd5d637007ba7b832ef'
OUTPUT = 'polymarket_action_serialization_capacity_20261126'
FORMATS = ('native_object', 'indexed_tuple')
SCENARIOS = ('all_flat_fixture', 'all_buy_fixture')
SYSTEM = 'This is a JSON formatting and length check. It defines no trading strategy.'
CODEC = 'roster_indexed_action_tuples_v1'
MISSING = ACTION['UNAVAILABLE']


def row(instrument, status, asset=None, size=None, price=None, reason=None):
    return {'condition_id': instrument.condition_id, 'status': status, 'asset_id': asset,
            'requested_shares': size, 'limit_price': price, 'reason_code': reason}


def decode_indexed(raw, roster):
    response = PAIR['strict_object'](raw)
    require(response.keys() == {'a'} and type(response['a']) is list, 'Expected an exact indexed fixture envelope')
    decoded = {}
    for item in response['a']:
        require(type(item) is list and len(item) >= 2 and type(item[0]) is int and 0 <= item[0] < len(roster),
                'Indexed action does not name a valid condition slot')
        slot, tag, *properties = item
        instrument = roster[slot]
        require(slot not in decoded, 'Repeated condition slot')
        if tag in ('Y', 'N'):
            require(len(properties) == 2 and all(isinstance(value, str) for value in properties),
                    'Indexed buy requires an exact decimal size and limit')
            asset = instrument.yes_asset_id if tag == 'Y' else instrument.no_asset_id
            decoded[slot] = row(instrument, 'buy_intent', asset=asset, size=properties[0], price=properties[1])
        elif tag == 'F':
            require(not properties, 'Explicit flat action cannot carry buy fields')
            decoded[slot] = row(instrument, 'intentional_flat')
        else:
            require(isinstance(tag, str) and tag in MISSING and len(properties) == 1, 'Unexpected indexed status')
            decoded[slot] = row(instrument, tag, reason=properties[0])
    require(decoded.keys() == set(range(len(roster))), 'Indexed response must cover the exact roster')
    tokens = {instrument.condition_id: instrument.assets() for instrument in roster}
    ordered = [decoded[slot] for slot in range(len(roster))]
    for action in ordered:
        ACTION['verify_action'](action, tokens)
    return ordered


def payload_measure(tokenizer, model, raw):
    environment = {key: value for key, value in os.environ.items() if not key.startswith(('DYLD_', 'GGML_', 'LLAMA_'))}
    command = [tokenizer, '--offline', '-m', model, '--stdin', '--ids', '--no-escape', '--no-bos', '--no-parse-special']
    completed = subprocess.run(command, input=raw, capture_output=True, timeout=45, check=True, env=environment)
    tokens = json.loads(completed.stdout)
    require(type(tokens) is list and tokens and all(type(item) is int and item >= 0 for item in tokens), 'Bad literal token list')
    return {'bytes': len(raw), 'sha256': sha(raw), 'literal_tokens': len(tokens),
            'token_ids_sha256': sha(json.dumps(tokens, separators=(',', ':')).encode())}


def format_instruction(event, encoding):
    if encoding == 'native_object':
        roster = [{'slot': slot, 'condition_id': item.condition_id, 'yes_asset_id': item.yes_asset_id,
                   'no_asset_id': item.no_asset_id} for slot, item in enumerate(event.roster)]
        shape = {'field': 'condition_actions', 'row': sorted(ACTION['ACTION']), 'roster': roster}
    else:
        shape = {'field': 'a', 'schema': CODEC,
                 'order': 'Use the existing market case order and include each zero-based slot once.',
                 'buy': ['slot', 'Y or N', 'decimal size as text', 'decimal price ceiling as text'],
                 'flat': ['slot', 'F'], 'unavailable': ['slot', 'one of ' + ', '.join(sorted(MISSING)), 'one reason code']}
    return {'format_only': shape, 'shared_data': json.loads(event.same_payload)}


def serializations(event, scenario):
    large = '12345.678901'
    limit = '0.4321'
    native, indexed = [], []
    for slot, instrument in enumerate(event.roster):
        if scenario == 'all_buy_fixture':
            is_yes = slot % 2 == 0
            asset = instrument.yes_asset_id if is_yes else instrument.no_asset_id
            native.append(row(instrument, 'buy_intent', asset, large, limit))
            indexed.append([slot, 'Y' if is_yes else 'N', large, limit])
        else:
            native.append(row(instrument, 'intentional_flat'))
            indexed.append([slot, 'F'])
    native_json = compact({'condition_actions': native}).rstrip(b'\n')
    indexed_json = compact({'a': indexed}).rstrip(b'\n')
    require(decode_indexed(indexed_json, event.roster) == native, 'Indexed representation changed a native order field')
    return {'native_object': native_json, 'indexed_tuple': indexed_json}


def exercise_codec(event):
    scenario = serializations(event, 'all_buy_fixture')
    raw = PAIR['strict_object'](scenario['indexed_tuple'])
    original = raw['a']
    cases = {
        'duplicate_slot': original[:-1] + [original[0]],
        'missing_slot': original[:-1],
        'out_of_roster_slot': [[len(event.roster), *original[0][1:]], *original[1:]],
        'partial_buy_terms': [original[0][:-1], *original[1:]],
    }
    for name, rows in cases.items():
        try:
            decode_indexed(compact({'a': rows}), event.roster)
        except ValueError:
            continue
        raise ValueError(f'Incorrect fixture accepted: {name}')
    unavailable = [[0, 'abstained', 'fixture_missing'], *original[1:]]
    checked = decode_indexed(compact({'a': unavailable}), event.roster)
    require(checked[0]['status'] == 'abstained' and checked[0]['asset_id'] is None, 'Abstention was recoded as an action')
    return [*cases, 'explicit_abstention_preserved']


def stage_event(event, tokenizer, model, context, reserve):
    responses = {scenario: serializations(event, scenario) for scenario in SCENARIOS}
    measurements = {}
    for encoding in FORMATS:
        content = compact(format_instruction(event, encoding))
        prompt = BASE['CAPACITY']['rendered'](content, SYSTEM)
        measured_prompt = BASE['native_tokens'](tokenizer, model, prompt)
        variants = {}
        for scenario, bodies in responses.items():
            result = payload_measure(tokenizer, model, bodies[encoding])
            size = result['literal_tokens']
            variants[scenario] = {**result, 'fits_original_reply_reserve_with_one_stop_token': size + 1 <= reserve,
                                  'remaining_context_with_fixture_and_one_stop_token': context - measured_prompt['prompt_tokens'] - size - 1}
        measurements[encoding] = {'formatting_probe_prompt': measured_prompt, 'fixture_replies': variants}
    return {'event_group': event.event_group, 'event_date_et': event.event_date_et, 'native_condition_count': len(event.roster),
            'measurements': measurements}


def summarize(records):
    summary = {}
    for encoding in FORMATS:
        summary[encoding] = {}
        for scenario in SCENARIOS:
            outputs = [item['measurements'][encoding]['fixture_replies'][scenario] for item in records]
            summary[encoding][scenario] = {
                'min_literal_reply_tokens': min(item['literal_tokens'] for item in outputs),
                'max_literal_reply_tokens': max(item['literal_tokens'] for item in outputs),
                'events_within_original_reply_reserve': sum(item['fits_original_reply_reserve_with_one_stop_token'] for item in outputs),
                'minimum_context_remaining_with_measured_fixture': min(item['remaining_context_with_fixture_and_one_stop_token'] for item in outputs),
            }
    return summary


def run(project, output):
    require(not output.exists(), 'Output already exists')
    events = list(PAIR['load_events'](project, CROSSWALK_SHA))
    require(len(events) == 18 and all(len(event.roster) == 11 and all(item.assets() for item in event.roster) for event in events),
            'Native and indexed fixtures must cover the same 18 complete condition rosters')
    checks = exercise_codec(events[0])
    with TemporaryDirectory(prefix='sw-action-capacity-', dir=output.parent) as temporary:
        work = Path(temporary).resolve()
        staging = work / output.name
        staging.mkdir()
        assets = {}
        tokenizer, model, method, context, reserve = BASE['runtime'](project, project / EVIDENCE, work, assets)
        require(context == 57344 and reserve == 384, 'Preserved context or output reserve changed')
        neutral_path = project / EVIDENCE / INPUT['OUTPUT']
        _, example, _, _ = INPUT['read_event'](neutral_path, events[0].event_group, PAIR['INPUT_SHA'])
        stored = json.loads((neutral_path / 'events.json').read_bytes())
        expected = next(item for item in stored if item['event_group'] == events[0].event_group)['neutral_prompt']
        actual = BASE['native_tokens'](tokenizer, model, INPUT['neutral_prompt'](example))
        require(actual == expected, 'Archived neutral prompt tokenization did not reproduce')
        with ThreadPoolExecutor(max_workers=2) as executor:
            records = list(executor.map(lambda event: stage_event(event, tokenizer, model, context, reserve), events))
        leaf = 'capacity_by_event.json'
        body = compact(records)
        (staging / leaf).write_bytes(body)
        summary = summarize(records)
        receipt = {'state': 'fixture_action_serialization_measured_without_generation', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'development_rosters_checked': len(events), 'native_conditions_checked': sum(len(event.roster) for event in events),
                   'strict_codec_checks': checks, 'fits_by_serialization_and_fixture': summary,
                   'tokenizer_invocations': 1 + len(events) * len(FORMATS) * (1 + len(SCENARIOS)),
                   'pinned_context_tokens': context, 'original_reply_reserve_tokens': reserve,
                   'weights_sha256': method['model']['sha256'], 'tokenizer_sha256': BASE['digest_file'](tokenizer),
                   'input_receipt_sha256': PAIR['INPUT_SHA'], 'crosswalk_receipt_sha256': CROSSWALK_SHA,
                   'source_files_sha256': assets, 'runner_sha256': BASE['digest_file'](Path(__file__)),
                   'pair_reader_sha256': BASE['digest_file'](PAIR_PATH), 'files_sha256': {leaf: sha(body)},
                   'model_inference_requests': 0, 'strategy_outputs_created': 0, 'formal_scoring_runs': 0,
                   'network_requests': 0, 'brokerage_orders': 0, 'action_serialization_adopted': False,
                   'limits': ['All measured buy and flat strings are manually set fixture content and are never retained as orders.',
                              'Reply measures are standalone literal tokenization, with one stop-token allowance; actual generation and whitespace may differ.',
                              'The prompt is a formatting probe with no final strategy, risk parameters, action contract or budget selected.']}
        (staging / 'completion.json').write_bytes(compact(receipt))
        require(not output.exists(), 'Output appeared during the capacity run')
        staging.rename(output)
    return receipt


def verify(output):
    receipt = json.loads((output / 'completion.json').read_bytes())
    leaf = 'capacity_by_event.json'
    data = INPUT['read'](output / leaf, receipt['files_sha256'][leaf])
    records = json.loads(data)
    require(receipt['runner_sha256'] == BASE['digest_file'](Path(__file__))
            and receipt['pair_reader_sha256'] == BASE['digest_file'](PAIR_PATH)
            and receipt['fits_by_serialization_and_fixture'] == summarize(records)
            and len(records) == receipt['development_rosters_checked'] == 18, 'Recorded capacity metadata did not reproduce')
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    project = args.project.resolve()
    output = (args.output or project / EVIDENCE / OUTPUT).resolve()
    receipt = verify(output) if args.verify else run(project, output)
    print(json.dumps(receipt['fits_by_serialization_and_fixture'], sort_keys=True))


if __name__ == '__main__':
    main()
