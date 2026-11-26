import argparse
from datetime import UTC, datetime
from pathlib import Path
import json
import os
import runpy
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic_ns
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


HERE = Path(__file__).resolve().parent
INPUT_PATH = HERE / '177_prepare_polymarket_shared_development_inputs.py'
API_PATH = HERE / '38_run_polymarket_agent_development.py'
HANDOFF_PATH = HERE / '173_validate_polymarket_paired_execution_handoff.py'
INPUT = runpy.run_path(str(INPUT_PATH))
API = runpy.run_path(str(API_PATH))
HANDOFF = runpy.run_path(str(HANDOFF_PATH))
BRIDGE, TERM, ACTION = (HANDOFF[key] for key in ('BRIDGE', 'TERM', 'ACTION'))
require, compact, sha = (INPUT[key] for key in ('require', 'compact', 'sha'))
PROJECT, EVIDENCE = (INPUT[key] for key in ('PROJECT', 'EVIDENCE'))
OUTPUT = 'polymarket_local_api_action_handoff_20261126'
MODEL = 'sw-synthetic-action-transport'
FORMAT = 'Transcribe the supplied fictional action exactly into the JSON response. Copy every field including null.'
REVIEW = 'Compare expected and received in this fictional transport check. Return equal true only when every field matches.'
STRINGS = ('condition_id', 'status', 'asset_id', 'requested_shares', 'limit_price')
ACTION_SCHEMA = {'type': 'object', 'properties': {**{field: {'type': 'string'} for field in STRINGS},
                                                   'reason_code': {'type': 'null'}},
                 'required': sorted(ACTION['ACTION']), 'additionalProperties': False}
REVIEW_SCHEMA = {'type': 'object', 'properties': {'equal': {'type': 'boolean'}},
                 'required': ['equal'], 'additionalProperties': False}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def call(origin, key, instruction, data, schema, directory, role):
    body = {
        'model': MODEL, 'seed': 17, 'temperature': 0, 'max_tokens': 192, 'cache_prompt': False,
        'chat_template_kwargs': {'enable_thinking': False},
        'response_format': {'type': 'json_schema', 'schema': schema},
        'messages': [{'role': 'system', 'content': instruction}, {'role': 'user', 'content': compact(data).decode()}],
    }
    wire = API['canonical'](body)
    (directory / f'{role}_api_request.json').write_bytes(wire)
    request = Request(origin + '/v1/chat/completions', data=wire,
                      headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    started_at, start = datetime.now(UTC), monotonic_ns()
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=90) as response:
        raw = response.read(64 * 1024 + 1)
    first_end, ended_at = monotonic_ns(), datetime.now(UTC)
    (directory / f'{role}_api_response.json').write_bytes(raw)
    require(len(raw) <= 64 * 1024, 'Local API response exceeds the fixture transport bound')
    response = API['strict_json'](raw)
    choice, = response['choices']
    require(response['model'] == MODEL and choice['finish_reason'] == 'stop' and not choice['message'].get('tool_calls')
            and not choice['message'].get('reasoning_content'), 'Local API model, completion or scoped response differs')
    value = API['strict_json'](choice['message']['content'])
    receipt = {'request_sha256': sha(wire), 'raw_response_sha256': sha(raw),
               'model_alias': response['model'], 'response_id': response['id'], 'usage': response['usage'],
               'request_utc': started_at.isoformat(), 'response_utc': ended_at.isoformat(),
               'elapsed_ns': first_end - start, 'elapsed_through_parse_ns': monotonic_ns() - start}
    require(first_end > start, 'Invalid measured transport clock')
    (directory / f'{role}_api_receipt.json').write_bytes(compact(receipt))
    return value, receipt


def local_calls(project, scratch, directory, expected):
    source_files = {}
    binary, weights, method, _, _ = INPUT['BASE']['runtime'](project, project / EVIDENCE, scratch, source_files)
    server = binary.with_name('llama-server')
    require(INPUT['BASE']['digest_file'](server) == method['server_sha256'], 'Local server differs from the preserved method')
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    origin, key = f'http://127.0.0.1:{port}', secrets.token_urlsafe(24)
    flags = ['--host', '127.0.0.1', '--port', str(port), '--model', str(weights), '--alias', MODEL,
             '--ctx-size', '4096', '--parallel', '1', '--n-gpu-layers', '0', '--jinja', '--offline', '--no-webui',
             '--no-warmup', '--fit', 'off', '--threads', '4']
    environment = {key: value for key, value in os.environ.items() if not key.startswith(('DYLD_', 'GGML_', 'LLAMA_'))}
    with (scratch / 'local_api.log').open('wb') as log:
        process = subprocess.Popen([str(server), *flags, '--api-key', key], stdout=log, stderr=subprocess.STDOUT, env=environment)
        try:
            API['native']['wait_ready'](origin, key, process)
            api = API['native']['api']
            properties = api(origin, key, '/props')
            require(sha(properties['chat_template'].encode()) == method['chat_template_sha256'], 'Local chat template differs')
            require(properties['default_generation_settings']['n_ctx'] == 4096, 'Local context differs')
            first = call(origin, key, FORMAT, expected, ACTION_SCHEMA, directory, 'transcriber')
            require(first[0] == expected, 'Local formatter altered the fictional action data')
            second = call(origin, key, REVIEW, {'expected': expected, 'received': first[0]}, REVIEW_SCHEMA, directory, 'reviewer')
            require(second[0] == {'equal': True} and second[0]['equal'] is True, 'Local reviewer did not affirm exact matching')
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    runtime = {'backend': 'CPU', 'server_sha256': method['server_sha256'], 'weights_sha256': method['model']['sha256'],
               'chat_template_sha256': method['chat_template_sha256'], 'context_tokens': 4096,
               'authorization': 'ephemeral local key not recorded', 'source_files_sha256': source_files}
    return first, second, runtime


def fixture_journal(path, rows, session, epoch):
    BRIDGE['fixture_journal'](path, rows, session)
    screens = list(HANDOFF['OBSERVER']['load_capture'](path))
    previous = HANDOFF['OBSERVER']['HASH_ZERO']
    with path.open('wb') as handle:
        for source in screens:
            row = {name: value for name, value in source.items() if name != 'sha256'}
            row.update(utc_epoch_ns=epoch + 1000 * row['monotonic_ns'], previous_sha256=previous)
            previous = sha(BRIDGE['canonical'](row))
            handle.write(BRIDGE['canonical'](row | {'sha256': previous}) + b'\n')
    return sha(path.read_bytes())


def replay_fixture(directory, agent_action, api_wire, runtime):
    session, event, conditions, clock = (BRIDGE[key] for key in ('SESSION', 'EVENT', 'CONDITIONS', 'TIMES'))
    identity = {'session_id': session, 'event_group': event}
    condition, = conditions
    asset, _ = conditions[condition]
    journal = directory / 'fixture_journal.jsonl'
    epoch = 946684800_000_000_000
    event_rows = [(40, 'received_text', BRIDGE['snapshot'](200, '0.40')), (50, 'predictor_cutoff', identity),
                  (85, 'received_text', BRIDGE['snapshot'](201, '0.60')), (100, 'modeled_arrival', identity)]
    fixture_journal(journal, event_rows, session, epoch)
    packet = BRIDGE['canonical']({'schema': 'artificial_shared_market_packet_v1', 'scope': BRIDGE['SCOPE'], **identity,
                                  'exclusive_cutoff_monotonic_ns': clock['cutoff'], 'conditions': conditions})
    view = BRIDGE['book_view'](journal, session, BRIDGE['asset_roster'](conditions), clock['cutoff'], 59, 60)
    bindings = BRIDGE['prediction_input'](packet, view, session, event, conditions, clock['cutoff'])
    submitted = BRIDGE['fixture_submissions'](identity, bindings)
    action = ACTION['verify_action'](agent_action, conditions)
    require(action['explicit_size_and_limit_present'], 'API result has no explicit size and limit')
    provenance = {'role': 'synthetic action transcription', 'weights_sha256': runtime['weights_sha256'],
                  'server_sha256': runtime['server_sha256'], 'chat_template_sha256': runtime['chat_template_sha256'],
                  'fixture_api_request_sha256': api_wire[0], 'fixture_api_response_sha256': api_wire[1]}
    method = sha(compact(provenance))
    request, response = map(json.loads, submitted['agent'])
    request['method_manifest_sha256'] = method
    request_bytes = BRIDGE['canonical'](request)
    response.update(request_sha256=sha(request_bytes), method_manifest_sha256=method, condition_actions=[agent_action])
    submitted['agent'] = request_bytes, BRIDGE['canonical'](response)
    approved = {arm: json.loads(raw[0])['method_manifest_sha256'] for arm, raw in submitted.items()}
    _, terms = TERM['fixture']()
    record, = terms['records']
    record.update(condition_id=condition, asset_id=asset)
    for term in record['terms'].values():
        term['source'].update(available_at_utc='1999-12-31T23:59:59+00:00', effective_from_utc='1999-12-31T23:59:59+00:00')
    terms_bytes = compact(terms)
    trusted = {sha(terms_bytes): {key: terms[key] for key in ('issuer', 'purpose')}}
    scope = {'session': session, 'event': event, 'conditions': conditions, 'times': clock, 'side_age': 59, 'silence': 60}
    marks = []
    for arm, start, stop in (('agent', 60, 75), ('kalman', 61, 90)):
        request_sha, response_sha = map(sha, submitted[arm])
        marker = identity | {'arm': arm, 'request_sha256': request_sha}
        marks.extend(((start, 'method_request', marker), (stop, 'method_finalized', marker | {'response_sha256': response_sha})))
    journal_sha = fixture_journal(journal, event_rows + marks, session, epoch)

    def handoff(submissions):
        return HANDOFF['observer_handoff'](journal, journal_sha, packet, submissions, scope=scope, approved_method_hashes=approved,
                                           exchange_route='artificial.route', time_in_force='FAK', terms_receipt=terms_bytes,
                                           trusted_admissions=trusted)

    result = handoff(submitted)
    require(result['actions']['agent'][0]['intent'] == 'buy_intent'
            and result['actions']['kalman'][0]['intent'] == 'intentional_flat'
            and result['orders_simulated'] == 0 and result['strategy_returns'] is None, 'Unexpected artificial handoff')
    changed = dict(submitted)
    edited = json.loads(changed['agent'][1])
    edited['condition_actions'][0]['limit_price'] = '0.74'
    changed['agent'] = changed['agent'][0], BRIDGE['canonical'](edited)
    try:
        handoff(changed)
    except ValueError as error:
        require(str(error) == 'committed_artifact_digest_mismatch', f'Wrong response rejection: {error}')
    else:
        raise ValueError('An altered API output passed the committed-artifact gate')
    files = {'fictional_market_packet.json': packet, 'fictional_execution_terms.json': terms_bytes,
             'api_fixture_method.json': compact(provenance), 'paired_action_handoff.json': compact(result)}
    for arm, (request, response) in submitted.items():
        files[f'{arm}_fixture_request.json'] = request
        files[f'{arm}_fixture_response.json'] = response
    return files


def run(project, output):
    require(not output.exists(), 'Output already exists')
    condition, = BRIDGE['CONDITIONS']
    asset, _ = BRIDGE['CONDITIONS'][condition]
    expected = {'condition_id': condition, 'status': 'buy_intent', 'asset_id': asset, 'requested_shares': '2',
                'limit_price': '0.75', 'reason_code': None}
    with TemporaryDirectory(prefix='sw-local-action-', dir=output.parent) as temporary:
        scratch = Path(temporary)
        staging = scratch / output.name
        staging.mkdir()
        try:
            first, second, runtime = local_calls(project, scratch, staging, expected)
            require(first[1]['response_id'] != second[1]['response_id'], 'Local API response identity was reused')
            api_pins = [first[1]['request_sha256'], first[1]['raw_response_sha256']]
            files = replay_fixture(staging, first[0], api_pins, runtime)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            failure = {'state': 'synthetic_api_handoff_failed', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                       'failure_class': type(error).__name__, 'reason': str(error),
                       'files_sha256': {path.name: sha(path.read_bytes()) for path in staging.iterdir()},
                       'formal_scoring_runs': 0, 'brokerage_orders': 0}
            (staging / 'failure.json').write_bytes(compact(failure))
            require(not output.exists(), 'Output appeared during failed local API check')
            staging.rename(output)
            raise
        for filename, content in files.items():
            (staging / filename).write_bytes(content)
        result = {'state': 'real_loopback_api_outputs_pass_artificial_action_handoff', 'recorded_at_utc': datetime.now(UTC).isoformat(),
                  'runtime': runtime, 'loopback_completion_calls': 2, 'same_model_roles': 2,
                  'caller_provided_artificial_agent_intents': 1, 'caller_provided_artificial_quant_intents': 1,
                  'mutated_output_rejected': True, 'fixture_clock': 'scripted and distinct from measured local API durations',
                  'market_data_opened': False, 'external_network_requests': 0, 'paid_api_calls': 0,
                  'models_fit': 0, 'strategy_generation_runs': 0, 'formal_scoring_runs': 0, 'orders_simulated': 0,
                  'brokerage_orders': 0, 'source_code_sha256': {str(path): sha(path.read_bytes())
                      for path in (Path(__file__), INPUT_PATH, API_PATH, HANDOFF_PATH)},
                  'files_sha256': {path.name: sha(path.read_bytes()) for path in staging.iterdir()}}
        (staging / 'completion.json').write_bytes(compact(result))
        require(not output.exists(), 'Output appeared during local API check')
        staging.rename(output)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    project = args.project.resolve()
    output = (args.output or project / EVIDENCE / OUTPUT).resolve()
    result = run(project, output)
    print(result['state'], result['loopback_completion_calls'], result['orders_simulated'])


if __name__ == '__main__':
    main()
