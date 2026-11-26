import argparse
from contextlib import contextmanager
from datetime import UTC, datetime
from http.client import HTTPConnection
from pathlib import Path
import json
import os
import runpy
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic_ns


HERE = Path(__file__).resolve().parent
FORMAT_PATH = HERE / '185_measure_polymarket_action_serialization_capacity.py'
FORMAT = runpy.run_path(str(FORMAT_PATH))
INPUT, PAIR, BASE = (FORMAT[key] for key in ('INPUT', 'PAIR', 'BASE'))
PROJECT, EVIDENCE, compact, require, sha = (FORMAT[key] for key in ('PROJECT', 'EVIDENCE', 'compact', 'require', 'sha'))
API_PATH = HERE / '38_run_polymarket_agent_development.py'
API = runpy.run_path(str(API_PATH))
SOURCE_SHA = '079efb0b0ee4e7554d7ac75c56758a1136a9db039a7bba0c5425b8375ce26979'
OUTPUT = 'polymarket_indexed_action_api_20261126'
ALIAS = 'sw-indexed-fictional-format'
CONTEXT = 4096
REPLY_RESERVE = 384
MODEL_SYSTEM = 'Transcribe the supplied fictional response exactly. Preserve all slots, codes, and decimal strings. Return only JSON.'


def available_statuses():
    return sorted(FORMAT['MISSING'])


def schema():
    shares = {'type': 'string', 'pattern': r'^(0|[1-9][0-9]{0,4})(\.[0-9]{1,6})?$'}
    limit = {'type': 'string', 'pattern': r'^0\.[0-9]{1,4}$'}
    reason = {'type': 'string', 'pattern': r'^[A-Za-z][A-Za-z0-9_]{0,19}$'}

    def tuple_shape(slot, *fields):
        return {'type': 'array', 'prefixItems': [{'const': slot}, *fields]}

    ordering = [{'anyOf': [tuple_shape(slot, {'enum': ['Y', 'N']}, shares, limit), tuple_shape(slot, {'const': 'F'}),
                           tuple_shape(slot, {'enum': available_statuses()}, reason)]} for slot in range(11)]
    return {'type': 'object', 'properties': {'a': {'type': 'array', 'prefixItems': ordering}},
            'required': ['a'], 'additionalProperties': False}


def fixture():
    roster = tuple(PAIR['Instrument']('0x' + f'{slot + 1000:064x}', slot, str(2 * slot + 12001), str(2 * slot + 12002))
                   for slot in range(11))
    content = {'scope': 'invented response-format exercise', 'number_of_slots': len(roster)}
    event = PAIR['Event']('fictional_format_only', '2000-01-01', '2000-01-01T00:00:00+00:00', 'fictional_clock',
                          compact(content), roster, 'a' * 64, 'b' * 64)
    buys = [[slot, 'Y' if slot % 2 else 'N', f'{17 + slot}.{10 + slot:06}', f'0.{4211 + slot}'] for slot in range(11)]
    varied = [*buys[:4], *[[slot, 'F'] for slot in range(4, 7)],
              *[[slot, status, 'fictional_case'] for slot, status in enumerate(available_statuses(), 7)]]
    require(len(varied) == 11, 'Artificial status roster differs')
    return event, {'all_buys': {'a': buys}, 'mixed_statuses': {'a': varied}}


@contextmanager
def runtime(project, scratch, bindings):
    tokenizer, weights, method, _, history_reserve = BASE['runtime'](project, project / EVIDENCE, scratch, bindings)
    server = tokenizer.with_name('llama-server')
    require(BASE['digest_file'](server) == method['server_sha256'] and history_reserve == REPLY_RESERVE,
            'Unexpected pinned server or historical output reserve')
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    key = secrets.token_urlsafe(24)
    flags = ['--host', '127.0.0.1', '--port', str(port), '--model', str(weights), '--alias', ALIAS,
             '--ctx-size', str(CONTEXT), '--parallel', '1', '--n-gpu-layers', '0', '--threads', '4',
             '--jinja', '--offline', '--no-webui', '--no-warmup', '--fit', 'off']
    environment = {key: value for key, value in os.environ.items() if not key.startswith(('DYLD_', 'GGML_', 'LLAMA_'))}
    with (scratch / 'server.log').open('wb') as log:
        process = subprocess.Popen([str(server), *flags, '--api-key', key], stdout=log, stderr=subprocess.STDOUT, env=environment)
        try:
            origin = f'http://127.0.0.1:{port}'
            API['native']['wait_ready'](origin, key, process)
            props = API['native']['api'](origin, key, '/props')
            require(props['default_generation_settings']['n_ctx'] == CONTEXT
                    and sha(props['chat_template'].encode()) == method['chat_template_sha256'],
                    'Actual local capacity run uses another context or chat template')
            yield port, key, {'server_sha256': method['server_sha256'], 'weights_sha256': method['model']['sha256'],
                              'chat_template_sha256': method['chat_template_sha256'], 'scope': 'local CPU, short fictional input'}
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def api_call(port, key, name, expected, staging):
    request = {'model': ALIAS, 'temperature': 0, 'seed': 17, 'max_tokens': REPLY_RESERVE, 'cache_prompt': False,
               'chat_template_kwargs': {'enable_thinking': False},
               'response_format': {'type': 'json_schema', 'schema': schema()},
               'messages': [{'role': 'system', 'content': MODEL_SYSTEM},
                            {'role': 'user', 'content': compact(expected).decode()}]}
    wire = compact(request)
    (staging / f'{name}_request.json').write_bytes(wire)
    began, tick = datetime.now(UTC), monotonic_ns()
    connection = HTTPConnection('127.0.0.1', port, timeout=60)
    try:
        connection.request('POST', '/v1/chat/completions', body=wire,
                           headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
        response = connection.getresponse()
        raw = response.read(65537)
        status = response.status
    finally:
        connection.close()
    elapsed, end = monotonic_ns() - tick, datetime.now(UTC)
    (staging / f'{name}_response.json').write_bytes(raw)
    trace = {'http_status': status, 'request_sha256': sha(wire), 'response_sha256': sha(raw), 'request_at_utc': began.isoformat(),
             'received_at_utc': end.isoformat(), 'local_round_trip_ns': elapsed}
    (staging / f'{name}_transport.json').write_bytes(compact(trace))
    require(status == 200 and len(raw) <= 65536 and elapsed > 0, 'Local response exceeded the fixture transport contract')
    return raw, trace


def inspect_reply(event, expected, raw, trace):
    response = PAIR['strict_object'](raw)
    choice, = response['choices']
    usage = response['usage']
    require(response['model'] == ALIAS and choice['finish_reason'] == 'stop'
            and not choice['message'].get('reasoning_content') and not choice['message'].get('tool_calls')
            and type(usage['completion_tokens']) is int and 0 < usage['completion_tokens'] <= REPLY_RESERVE
            and type(usage['prompt_tokens']) is int and 0 < usage['prompt_tokens']
            and usage['total_tokens'] == usage['prompt_tokens'] + usage['completion_tokens']
            and usage['prompt_tokens'] + REPLY_RESERVE < CONTEXT,
            'Local response truncated, out of scope, or exceeds its reserve')
    content = choice['message']['content'].encode()
    actions = FORMAT['decode_indexed'](content, event.roster)
    oracle = FORMAT['decode_indexed'](compact(expected), event.roster)
    require(actions == oracle and PAIR['strict_object'](content) == expected, 'Complete reply changed the fictional action or slot')
    manifests = {arm: compact({'schema': 'development_method_version_v1', 'arm': arm, 'input_scope': PAIR['SCOPE'],
                               'method_id': f'fictional_{arm}', 'method_version': 'api-format-v1',
                               'artifact_sha256': 'c' * 64, 'config_sha256': 'd' * 64, 'decoder_sha256': 'e' * 64})
                 for arm in PAIR['ARMS']}
    pins = {arm: sha(value) for arm, value in manifests.items()}
    requests, payload = PAIR['paired_request'](event, manifests, pins)
    request = requests['agent']
    commit = compact({'schema': 'development_paired_method_response_v1', 'arm': 'agent', 'method_manifest_sha256': pins['agent'],
                      'request_sha256': sha(request), 'condition_actions': actions})
    admitted = PAIR['ingest_response'](event, 'agent', manifests, pins, request, commit,
                                        {'request_utc': trace['request_at_utc'], 'validated_utc': trace['received_at_utc']})
    require(admitted['actions'] == actions and admitted['payload_sha256'] == sha(payload)
            and admitted['formal_execution_eligible'] is False and admitted['historical_ready_at_utc'] is None,
            'Fictional paired intake mutated the output or changed eligibility')
    return {'response_id': response['id'], 'finish_reason': choice['finish_reason'], 'actual_usage': usage,
            'decoded_conditions': len(actions), 'action_status_counts': {status: sum(action['status'] == status for action in actions)
                                     for status in sorted({action['status'] for action in actions})},
            'content_sha256': sha(content), 'native_action_rows_sha256': sha(compact(actions)),
            'paired_intake_stayed_ineligible': True}


def run(project, output):
    require(not output.exists(), 'Output already exists')
    receipt_path = project / EVIDENCE / FORMAT['OUTPUT'] / 'completion.json'
    format_receipt = json.loads(INPUT['read'](receipt_path, SOURCE_SHA))
    require(not format_receipt['action_serialization_adopted'], 'Expected prior fixture-only scope')
    event, scenarios = fixture()
    bindings, records = {}, {}
    with TemporaryDirectory(prefix='sw-fictional-indexed-api-', dir=output.parent) as temporary:
        work = Path(temporary).resolve()
        staging = work / output.name
        staging.mkdir()
        try:
            with runtime(project, work, bindings) as (port, key, identity):
                for name, expected in scenarios.items():
                    raw, trace = api_call(port, key, name, expected, staging)
                    result = inspect_reply(event, expected, raw, trace)
                    records[name] = result
                    (staging / f'{name}_validation.json').write_bytes(compact(result))
            require(len({value['response_id'] for value in records.values()}) == len(scenarios),
                    'Two artificial calls share one response ID')
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            failure = {'state': 'indexed_action_format_check_failed', 'exception': type(error).__name__, 'detail': str(error),
                       'completed_fixture_validations': records, 'formal_scoring_runs': 0, 'brokerage_orders': 0,
                       'files_sha256': {path.name: sha(path.read_bytes()) for path in staging.iterdir()}}
            (staging / 'failure.json').write_bytes(compact(failure))
            require(not output.exists(), 'Output appeared during the failed fixture')
            staging.rename(output)
            raise
        receipt = {'state': 'real_indexed_api_replies_validate_on_two_fictional_cases', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                   'validated_api_completions': len(records), 'responses': records, 'reply_reserve_tokens': REPLY_RESERVE,
                   'short_fixture_context': CONTEXT, 'local_runtime_identity': identity, 'source_files_sha256': bindings,
                   'measured_serialization_receipt_sha256': SOURCE_SHA,
                   'runner_sha256': BASE['digest_file'](Path(__file__)), 'codec_runner_sha256': BASE['digest_file'](FORMAT_PATH),
                   'files_sha256': {path.name: sha(path.read_bytes()) for path in staging.iterdir()},
                   'real_market_inputs_read': 0, 'execution_eligible_outputs': 0, 'external_network_requests': 0,
                   'formal_scoring_runs': 0, 'strategy_outputs_generated': 0, 'brokerage_orders': 0,
                   'format_adopted': False,
                   'limits': ['The prompts ask for exact transcription of supplied fictional arrays and contain no trade data.',
                              'Measured generation tokens do not establish capacity or performance on a full research prompt.',
                              'Only the compact body is generated. Local wrapping binds and checks a fictional request.']}
        (staging / 'completion.json').write_bytes(compact(receipt))
        require(not output.exists(), 'Output appeared during the local API check')
        staging.rename(output)
    return receipt


def verify(output):
    receipt = json.loads((output / 'completion.json').read_bytes())
    event, scenarios = fixture()
    require(receipt['runner_sha256'] == BASE['digest_file'](Path(__file__))
            and receipt['codec_runner_sha256'] == BASE['digest_file'](FORMAT_PATH), 'Code closure differs')
    for filename, pin in receipt['files_sha256'].items():
        INPUT['read'](output / filename, pin)
    for name, expected in scenarios.items():
        raw = (output / f'{name}_response.json').read_bytes()
        trace = json.loads((output / f'{name}_transport.json').read_bytes())
        require(sha(raw) == trace['response_sha256']
                and BASE['digest_file'](output / f'{name}_request.json') == trace['request_sha256'],
                'Original request or response bytes differ')
        result = inspect_reply(event, expected, raw, trace)
        require(result == receipt['responses'][name], 'Stored artificial reply no longer verifies')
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
    print(json.dumps({name: result['actual_usage']['completion_tokens'] for name, result in receipt['responses'].items()}, sort_keys=True))


if __name__ == '__main__':
    main()
