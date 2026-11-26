import argparse
from contextlib import contextmanager
from datetime import UTC, datetime
from http.client import HTTPConnection
from pathlib import Path
import json
import os
import random
import runpy
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic_ns


HERE = Path(__file__).resolve().parent
FIXTURE_PATH = HERE / '186_check_polymarket_indexed_action_api.py'
FIXTURE = runpy.run_path(str(FIXTURE_PATH))
FORMAT, BASE, API = (FIXTURE[key] for key in ('FORMAT', 'BASE', 'API'))
PROJECT, EVIDENCE, compact, require, sha = (FIXTURE[key] for key in ('PROJECT', 'EVIDENCE', 'compact', 'require', 'sha'))
SOURCE = 'polymarket_action_serialization_capacity_20261126'
SOURCE_SHA = '079efb0b0ee4e7554d7ac75c56758a1136a9db039a7bba0c5425b8375ce26979'
OUTPUT = 'polymarket_full_context_action_runtime_20261126'
ALIAS = 'sw-artificial-long-indexed-response'
TOLERANCE = 160
TIMEOUT = 720
SYSTEM = ('This is a fictional JSON formatting test. The invented arrays are irrelevant filler. '
          'Return the supplied fictional response exactly. Preserve every integer slot, tag and decimal string.')


@contextmanager
def runtime(project, scratch, bindings):
    tokenizer, model, method, context, reserve = BASE['runtime'](project, project / EVIDENCE, scratch, bindings)
    server = tokenizer.with_name('llama-server')
    require(context == 57344 and reserve == 384 and BASE['digest_file'](server) == method['server_sha256'],
            'Pinned full-context runtime identity differs')
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listening:
        listening.bind(('127.0.0.1', 0))
        port = listening.getsockname()[1]
    origin, key = f'http://127.0.0.1:{port}', secrets.token_urlsafe(24)
    configuration = [*API['runtime_arguments']('metal'), '--verbosity', '5']
    flags = ['--host', '127.0.0.1', '--port', str(port), '--model', str(model), '--alias', ALIAS, *configuration]
    environment = {name: value for name, value in os.environ.items() if not name.startswith(('DYLD_', 'GGML_', 'LLAMA_'))}
    log = scratch / 'server.log'
    with log.open('wb') as stream:
        process = subprocess.Popen([str(server), *flags, '--api-key', key], stdout=stream, stderr=subprocess.STDOUT, env=environment)
        try:
            API['native']['wait_ready'](origin, key, process)
            properties = API['native']['api'](origin, key, '/props')
            require(properties['default_generation_settings']['n_ctx'] == context
                    and sha(properties['chat_template'].encode()) == method['chat_template_sha256'],
                    'Measured full-context model or native template differs')
            device = [line for line in log.read_text(errors='replace').splitlines()
                      if ('offload' in line.lower() and 'gpu' in line.lower()) or 'using device MTL0' in line]
            require(any('offload' in line.lower() for line in device), 'Metal layer-offload evidence is absent')
            yield port, key, context, reserve, {'configuration': configuration, 'configured_backend': 'metal',
                                                'device_log': device, 'server_sha256': method['server_sha256'],
                                                'weights_sha256': method['model']['sha256'],
                                                'chat_template_sha256': method['chat_template_sha256']}
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def artificial_rows():
    rng = random.Random(3718)
    return [[position, rng.randrange(0, 100000), rng.randrange(0, 100000), rng.randrange(0, 100000),
             f'{rng.randrange(0, 1000000):06d}'] for position in range(5000)]


def body_for(count, rows, expected, reserve):
    user = {'scope': 'invented nonmarket input', 'irrelevant_fictional_rows': rows[:count], 'fictional_response_to_copy': expected}
    return {'model': ALIAS, 'temperature': 0, 'seed': 17, 'max_tokens': reserve, 'cache_prompt': False,
            'chat_template_kwargs': {'enable_thinking': False},
            'response_format': {'type': 'json_schema', 'schema': FIXTURE['schema']()},
            'messages': [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': compact(user).decode()}]}


def measured_request(port, key, expected, target, context, reserve):
    api = API['native']['api']
    origin = f'http://127.0.0.1:{port}'
    rows = artificial_rows()
    attempts = []
    low, high = 0, len(rows)
    while low <= high:
        count = (low + high) // 2
        body = body_for(count, rows, expected, reserve)
        prompt = api(origin, key, '/apply-template', body)['prompt']
        require(body['messages'][1]['content'] in prompt, 'Native template altered the fictional user payload')
        tokens = api(origin, key, '/tokenize', {'content': prompt, 'add_special': True, 'parse_special': True})['tokens']
        require(type(tokens) is list and all(type(token) is int and token >= 0 for token in tokens), 'Bad native token IDs')
        size = len(tokens)
        attempts.append({'artificial_filler_rows': count, 'prompt_tokens': size})
        if abs(size - target) <= TOLERANCE and size + reserve + 1 <= context:
            return body, {'target_prompt_tokens': target, 'prompt_tokens': size, 'prompt_sha256': sha(prompt.encode()),
                          'token_ids_sha256': sha(API['canonical'](tokens)), 'sizing_checks': attempts,
                          'artificial_filler_rows': count, 'matched_target_within_tokens': TOLERANCE}
        if size < target:
            low = count + 1
        else:
            high = count - 1
    raise ValueError('No artificial filler prefix matches the measured target band')


def completion(port, key, body, directory):
    wire = compact(body)
    (directory / 'request.json').write_bytes(wire)
    start, tick = datetime.now(UTC), monotonic_ns()
    (directory / 'started.json').write_bytes(compact({'request_at_utc': start.isoformat(), 'request_sha256': sha(wire),
                                                     'timeout_seconds': TIMEOUT}))
    print(f'Running one synthetic full-context API request at {start.isoformat()}', flush=True)
    connection = HTTPConnection('127.0.0.1', port, timeout=TIMEOUT)
    try:
        connection.request('POST', '/v1/chat/completions', body=wire,
                           headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
        reply = connection.getresponse()
        raw, status = reply.read(65537), reply.status
    finally:
        connection.close()
    trace = {'request_sha256': sha(wire), 'raw_response_sha256': sha(raw), 'http_status': status,
             'request_at_utc': start.isoformat(), 'received_at_utc': datetime.now(UTC).isoformat(),
             'measured_round_trip_ns': monotonic_ns() - tick}
    (directory / 'response.json').write_bytes(raw)
    (directory / 'transport.json').write_bytes(compact(trace))
    require(status == 200 and len(raw) <= 65536 and trace['measured_round_trip_ns'] > 0, 'Full-context completion transport failed')
    return raw


def validate_reply(event, expected, raw, measurement, context, reserve):
    response = FIXTURE['PAIR']['strict_object'](raw)
    choice, = response['choices']
    usage = response['usage']
    require(response['model'] == ALIAS and choice['finish_reason'] == 'stop'
            and not choice['message'].get('reasoning_content') and not choice['message'].get('tool_calls')
            and usage['prompt_tokens'] == measurement['prompt_tokens']
            and type(usage['completion_tokens']) is int and 0 < usage['completion_tokens'] <= reserve
            and usage['total_tokens'] == usage['prompt_tokens'] + usage['completion_tokens']
            and usage['prompt_tokens'] + reserve + 1 <= context, 'Full-context reply was truncated, out of scope, or miscounted')
    content = choice['message']['content'].encode()
    actions = FORMAT['decode_indexed'](content, event.roster)
    want = []
    for slot, tag, size, limit in expected['a']:
        instrument = event.roster[slot]
        want.append({'condition_id': instrument.condition_id, 'status': 'buy_intent',
                     'asset_id': instrument.yes_asset_id if tag == 'Y' else instrument.no_asset_id,
                     'requested_shares': size, 'limit_price': limit, 'reason_code': None})
    require(len(actions) == 11 and actions == want and FIXTURE['PAIR']['strict_object'](content) == expected,
            'Full-context reply changed the supplied fictional values')
    return {'actual_usage': usage, 'finish_reason': choice['finish_reason'], 'fictional_slots_exact': len(actions),
            'response_id': response['id'], 'native_action_rows_sha256': sha(compact(actions)),
            'runtime_timings': response['timings']}


def run(project, output):
    require(not output.exists(), 'Output already exists')
    evidence = project / EVIDENCE / SOURCE
    receipt = json.loads(FIXTURE['INPUT']['read'](evidence / 'completion.json', SOURCE_SHA))
    measured = json.loads(FIXTURE['INPUT']['read'](evidence / 'capacity_by_event.json', receipt['files_sha256']['capacity_by_event.json']))
    target = max(row['measurements']['indexed_tuple']['formatting_probe_prompt']['prompt_tokens'] for row in measured)
    event, scenarios = FIXTURE['fixture']()
    expected = scenarios['all_buys']
    bindings = {}
    with TemporaryDirectory(prefix='sw-full-context-api-', dir=output.parent) as temporary:
        work = Path(temporary).resolve()
        staging = work / output.name
        staging.mkdir()
        try:
            with runtime(project, work, bindings) as (port, key, context, reserve, identity):
                body, measurement = measured_request(port, key, expected, target, context, reserve)
                (staging / 'prepared_prompt_receipt.json').write_bytes(compact(measurement))
                print(f"Validated {measurement['prompt_tokens']} prompt tokens from invented data", flush=True)
                raw = completion(port, key, body, staging)
                result = validate_reply(event, expected, raw, measurement, context, reserve)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            failure = {'state': 'long_context_artificial_check_failed', 'reason': str(error), 'exception': type(error).__name__,
                       'files_sha256': {path.name: sha(path.read_bytes()) for path in staging.iterdir()},
                       'formal_scoring_runs': 0, 'brokerage_orders': 0}
            (staging / 'failure.json').write_bytes(compact(failure))
            require(not output.exists(), 'Output appeared during the failed fixture')
            staging.rename(output)
            raise
        trace = json.loads((staging / 'transport.json').read_bytes())
        completion_receipt = {'state': 'full_context_indexed_artificial_api_reply_verified', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                              'completed_requests': 1, 'measurement': measurement, 'validation': result,
                              'transport': trace, 'context_tokens': context, 'reply_reserve_tokens': reserve,
                              'runtime': identity, 'serialization_capacity_receipt_sha256': SOURCE_SHA,
                              'files_sha256': {path.name: sha(path.read_bytes()) for path in staging.iterdir()}, 'source_files_sha256': bindings,
                              'runner_sha256': BASE['digest_file'](Path(__file__)), 'fixture_runner_sha256': BASE['digest_file'](FIXTURE_PATH),
                              'new_market_data_reads': 0, 'external_network_requests': 0, 'strategy_outputs_generated': 0,
                              'formal_scoring_runs': 0, 'brokerage_orders': 0,
                              'limits': ['Exactly one synthetic transcription test on this local machine and recorded configuration.',
                                         'Timing excludes capture, input preparation and server startup.',
                                         'No execution deadline, evaluation cohort, strategy prompt, or output encoding was selected.']}
        (staging / 'completion.json').write_bytes(compact(completion_receipt))
        require(not output.exists(), 'Output appeared during the capacity check')
        staging.rename(output)
    return completion_receipt


def verify(output):
    receipt = json.loads((output / 'completion.json').read_bytes())
    require(receipt['runner_sha256'] == BASE['digest_file'](Path(__file__))
            and receipt['fixture_runner_sha256'] == BASE['digest_file'](FIXTURE_PATH), 'Source version changed')
    for leaf, pin in receipt['files_sha256'].items():
        FIXTURE['INPUT']['read'](output / leaf, pin)
    event, fixtures = FIXTURE['fixture']()
    body = json.loads((output / 'request.json').read_bytes())
    measurement = json.loads((output / 'prepared_prompt_receipt.json').read_bytes())
    require(body == body_for(measurement['artificial_filler_rows'], artificial_rows(), fixtures['all_buys'], receipt['reply_reserve_tokens'])
            and measurement == receipt['measurement'], 'The saved request does not reproduce from the fictional fixture')
    raw = (output / 'response.json').read_bytes()
    require(validate_reply(event, fixtures['all_buys'], raw, measurement, receipt['context_tokens'], receipt['reply_reserve_tokens'])
            == receipt['validation'], 'Saved long-context reply does not replay')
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
    print(json.dumps({'usage': receipt['validation']['actual_usage'],
                      'seconds': receipt['transport']['measured_round_trip_ns'] / 1e9}, sort_keys=True))


if __name__ == '__main__':
    main()
