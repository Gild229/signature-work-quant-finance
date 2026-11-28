import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from getpass import getpass
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
from time import monotonic


HERE = Path(__file__).resolve().parent
API = 'https://openrouter.ai/api/v1'
MODELS = {
    'ernie': ('baidu/ernie-5.5-flash-preview:free', 'baidu', 'baidu/ernie-5.5-flash-preview-20261110'),
    'particle': ('particle-ai/particle-1:free', 'particle-ai/us', 'particle-ai/particle-1-20261027'),
}
REQUIRED_PARAMETERS = {'temperature', 'max_tokens', 'response_format', 'structured_outputs'}
INPUT_SHA = '27dffc00aa526c4f1c0e3496cd2d814b3898c5c7dc26b6cb3a7af3ff9ae250ef'
SOURCES = [
    'Time Seventeen Polymarket v2 (CC BY 4.0): https://huggingface.co/datasets/TimeSeventeen/Polymarket-v2',
    'Binance Vision public market data (CC BY-NC-SA 4.0 and dataset terms): '
    'https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md',
]
SYSTEM = (
    'Use only the supplied anonymized features and earlier examples, in a noncommercial research rehearsal. '
    'Estimate YES token price at exit minus at entry, in absolute price basis points, with an entry-to-exit holding period '
    'of 3600 seconds. An earlier example is [features, YES trade-mark change in basis points]. '
    'For each required slot keyed by its string index, output an integer change_bps between -10000 and 10000 '
    'and a null abstain_reason, or null change_bps and a specific, brief reason in abstain_reason. '
    'A zero estimate is valid. Do not skip any required slot or invent observations. '
    'Return only the JSON object. Input attribution: ' + ' '.join(SOURCES)
)


def strict_json(raw):
    def object_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('duplicate_json_keys')
        return result

    def constant(_):
        raise ValueError('invalid_json_constant')

    return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=constant)


def request_body(model, provider, shared_input, slots):
    result = {'type': 'object', 'additionalProperties': False,
              'required': ['change_bps', 'abstain_reason'], 'properties': {
                  'change_bps': {'type': ['integer', 'null'], 'minimum': -10000, 'maximum': 10000},
                  'abstain_reason': {'type': ['string', 'null'], 'maxLength': 320},
              }}
    schema = {'type': 'object', 'additionalProperties': False,
              'required': slots, 'properties': {slot: result for slot in slots}}
    return {'model': model, 'temperature': 0, 'max_tokens': 1024, 'stream': False,
            'provider': {'only': [provider], 'allow_fallbacks': False, 'require_parameters': True,
                         'data_collection': 'deny', 'max_price': {'prompt': 0, 'completion': 0, 'request': 0}},
            'response_format': {'type': 'json_schema', 'json_schema': {
                'name': 'one_hour_development_forecasts', 'strict': True, 'schema': schema}},
            'messages': [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': shared_input.decode()}]}


def transport(path, key=None, request_path=None):
    command = ['/usr/bin/curl', '-q', '-sS', '--proto', '=https', '--connect-timeout', '15',
               '--max-time', '120', '--max-filesize', '524288', '--write-out', '\n%{http_code}']
    secret = None
    if request_path is not None:
        command.extend(['--config', '-', '--header', 'Content-Type: application/json',
                        '--data-binary', f'@{request_path}'])
        secret = f'header = "Authorization: Bearer {key}"\n'.encode()
    result = subprocess.run([*command, API + path], input=secret, capture_output=True,
                            check=False, timeout=125)
    if result.returncode:
        raise ValueError(f'curl_transport_exit_{result.returncode}')
    raw, status = result.stdout.rsplit(b'\n', 1)
    return int(status), raw


def catalog(model, provider):
    status, raw = transport(f'/models/{model}/endpoints')
    if status != 200:
        raise ValueError(f'catalog_http_{status}')
    data = strict_json(raw)['data']
    if data['id'] != model or not model.endswith(':free'):
        raise ValueError('model_identity_mismatch_in_catalog')
    for endpoint in data['endpoints']:
        prices = endpoint['pricing']
        if (endpoint.get('tag') == provider and endpoint.get('status') == 0
                and {'prompt', 'completion'} <= set(prices)
                and all(Decimal(str(price)).is_zero() for price in prices.values())
                and REQUIRED_PARAMETERS <= set(endpoint.get('supported_parameters', []))):
            return {'provider': endpoint['provider_name'], 'provider_tag': provider,
                    'prices': prices, 'structured_outputs': True}
    raise ValueError('no_verified_zero_price_structured_output_endpoint')


def forecasts_from_reply(raw, model, canonical, slots):
    reply = strict_json(raw)
    if reply['model'] not in {model, model.removesuffix(':free'), canonical} or not reply.get('provider'):
        raise ValueError('missing_or_unexpected_served_identity')
    usage = reply['usage']
    if not Decimal(str(usage['cost'])).is_zero():
        raise ValueError('response_cost_not_zero')
    choice, = reply['choices']
    if choice['finish_reason'] != 'stop':
        raise ValueError('generation_did_not_finish_normally')
    answers = strict_json(choice['message']['content'])
    if not isinstance(answers, dict) or set(answers) != set(slots):
        raise ValueError('missing_or_extra_slot')
    for answer in answers.values():
        if not isinstance(answer, dict) or set(answer) != {'change_bps', 'abstain_reason'}:
            raise ValueError('invalid_slot_fields')
        value, reason = answer['change_bps'], answer['abstain_reason']
        if value is None and isinstance(reason, str) and 0 < len(reason.strip()) <= 320:
            answer['abstain_reason'] = ' '.join(reason.split())
        elif type(value) is not int or not -10000 <= value <= 10000 or reason is not None:
            raise ValueError('slot_requires_forecast_or_explained_abstention')
    evidence = {'request_id': reply.get('id'), 'served_model': reply['model'],
                'served_provider': reply['provider'], 'usage': usage}
    return answers, evidence


def run_model(alias, settings, shared_input, slots, output, key, digest, compact):
    model, provider, canonical = settings
    receipt = {'requested_model': model, 'inference_attempted': False}
    request_path = output / f'{alias}_request.json'
    try:
        receipt['catalog'] = catalog(model, provider)
        if key is None:
            return receipt | {'state': 'preflight_only', 'answers': {}}
        wire = compact(request_body(model, provider, shared_input, slots))
        request_path.write_bytes(wire)
        receipt.update(request_sha256=digest(wire), inference_attempted=True)
        started = monotonic()
        status, raw = transport('/chat/completions', key, request_path)
        receipt.update(http_status=status, elapsed_seconds=round(monotonic() - started, 3),
                       response_sha256=digest(raw))
        (output / f'{alias}_response.json').write_bytes(raw)
        if status != 200:
            raise ValueError(f'inference_http_{status}')
        answers, evidence = forecasts_from_reply(raw, model, canonical, slots)
        return receipt | evidence | {'state': 'validated', 'answers': answers}
    except (KeyError, TypeError, ValueError, InvalidOperation, OSError, subprocess.TimeoutExpired) as error:
        reason = str(error) if type(error) is ValueError and re.fullmatch(r'[a-z0-9_]+', str(error)) else type(error).__name__
        return receipt | {'state': 'failed', 'failure': reason, 'answers': {}}


def main():
    local = runpy.run_path(str(HERE / '203_rehearse_polymarket_one_hour_methods.py'))
    parser = argparse.ArgumentParser(description='Compare two free OpenRouter models with the local one-hour Kalman rehearsal.')
    parser.add_argument('--project', type=Path, default=local['PROJECT'])
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    key = None
    if args.run:
        key = os.environ.get('OPENROUTER_API_KEY', '').strip()
        if not key and sys.stdin.isatty():
            key = getpass('OpenRouter API Key: ').strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]+', key):
            parser.error('Set OPENROUTER_API_KEY or enter a valid key at the prompt.')
    common, instruments, action, source_sha, clock = local['load_rehearsal'](args.project)
    digest, compact, write = (local[key] for key in ('digest', 'compact', 'write'))
    if digest(common) != INPUT_SHA:
        raise ValueError('The one-hour development input does not match the prior Kalman run.')
    slots = [str(slot['slot']) for slot in strict_json(common)['slots'] if local['admissible'](slot)]
    if len(slots) != 4:
        raise ValueError('Expected four previously eligible development slots.')
    kalman, _, _ = local['kalman_answers'](common, args.project)
    args.output.mkdir(mode=0o700)
    with ThreadPoolExecutor(max_workers=len(MODELS)) as pool:
        futures = {alias: pool.submit(run_model, alias, settings, common, slots, args.output, key,
                                          digest, compact) for alias, settings in MODELS.items()}
        models = {alias: result.result() for alias, result in futures.items()}
    rows = []
    for slot in slots:
        instrument = instruments[int(slot)]
        condition, yes, no = (instrument[key] for key in ('condition_id', 'yes_asset_id', 'no_asset_id'))
        estimates = {'kalman_online': {'state': 'validated', 'change_bps': kalman[int(slot)], 'abstain_reason': None}}
        for alias, model in models.items():
            estimates[alias] = {'state': model['state']} | (model['answers'].get(slot) or {})
        for estimate in estimates.values():
            if estimate['state'] == 'validated':
                intent = local['checked_action'](condition, yes, no, estimate['change_bps'])
                action['verify_action'](intent, {condition: {yes, no}})
                estimate['action'] = intent
        rows.append({'slot': int(slot), 'methods': estimates})
    comparison = {'event_group': local['EVENT'], 'holding_seconds': 3600, 'input_sha256': INPUT_SHA,
                  'source_archive_sha256': source_sha, 'illustrative_clock': clock,
                  'sources': SOURCES, 'models': models, 'rows': rows, 'action_schema': action['ACTION_CONTRACT'],
                  'recorded_at_utc': datetime.now(UTC).isoformat(), 'formal_evaluation': False,
                  'after_cost_profit_computed': False, 'orders_sent': 0}
    write(args.output / 'comparison.json', comparison)
    print(json.dumps({'output': str(args.output / 'comparison.json'),
                      'models': {alias: model['state'] for alias, model in models.items()},
                      'rows': [{'slot': row['slot'], 'methods': {
                          name: {key: value for key, value in estimate.items() if key != 'action'}
                          for name, estimate in row['methods'].items()}} for row in rows]},
                     ensure_ascii=False, indent=2))
    return 1 if any(model['state'] == 'failed' for model in models.values()) else 0


if __name__ == '__main__':
    raise SystemExit(main())
