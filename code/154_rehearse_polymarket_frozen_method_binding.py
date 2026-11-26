import argparse
from datetime import UTC, datetime
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
OUTPUT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009/polymarket_frozen_method_binding_rehearsal_20261126'
SOURCES = tuple(HERE / name for name in ('30_prepare_polymarket_agent_contract.py',
                                        '24_prepare_polymarket_v2_evaluation.py',
                                        '16_validate_polymarket_pairing.py'))
CONTRACT = runpy.run_path(str(SOURCES[0]))
canonical, digest, strict_json, valid_hash = (CONTRACT[key] for key in
                                              ('canonical_json', 'digest', 'strict_json', 'valid_hash'))
SCOPE = 'artificial_frozen_method_binding_v1'
IDENTITY = {'model_repo', 'model_revision', 'weights_sha256', 'runtime_sha256'}
FILES = {'prompt', 'raw_response', 'artifact', 'execution_config', 'adapter', 'generation'}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def file_digests(files):
    return {name: digest(body) for name, body in files.items()}


def verify_frozen_method(manifest_bytes, pinned_sha256, files):
    require(valid_hash(pinned_sha256) and digest(manifest_bytes) == pinned_sha256, 'registered_manifest_digest_mismatch')
    manifest = strict_json(manifest_bytes)
    require(isinstance(manifest, dict) and set(manifest) == {'scope', 'method_id', 'method_version', 'files_sha256'}
            and manifest['scope'] == SCOPE and isinstance(manifest['files_sha256'], dict)
            and all(isinstance(manifest[key], str) and manifest[key].strip() for key in ('method_id', 'method_version')),
            'unexpected_artificial_method_manifest')
    require(isinstance(files, dict) and set(files) == FILES
            and all(isinstance(body, bytes) and body for body in files.values()),
            'missing_exact_artifact_bytes')
    for name, actual in file_digests(files).items():
        require(manifest['files_sha256'].get(name) == actual, f'frozen_{name}_digest_mismatch')
    require(set(manifest['files_sha256']) == FILES, 'unexpected_bound_artifact_roles')

    capture = strict_json(files['generation'])
    require(isinstance(capture, dict) and set(capture) == IDENTITY | {'scope', 'prompt_sha256', 'raw_response_sha256'},
            'unexpected_generation_capture_fields')
    attribution = {name: capture[name] for name in IDENTITY}
    require(isinstance(attribution['model_repo'], str) and attribution['model_repo'].strip()
            and valid_hash(attribution['model_revision'], CONTRACT['HEX_40'])
            and all(valid_hash(attribution[key]) for key in ('weights_sha256', 'runtime_sha256')),
            'missing_generation_identity')
    require(capture == {'scope': SCOPE, **attribution, 'prompt_sha256': digest(files['prompt']),
                        'raw_response_sha256': digest(files['raw_response'])}, 'generation_capture_digest_mismatch')
    response = strict_json(files['raw_response'])
    require(isinstance(response, dict) and set(response) == {'model_repo', 'strategy_artifact_utf8'}
            and response['model_repo'] == attribution['model_repo']
            and isinstance(response['strategy_artifact_utf8'], str), 'ambiguous_or_wrong_generation_response')
    require(response['strategy_artifact_utf8'].encode('utf-8') == files['artifact'], 'generation_extraction_mismatch')
    return manifest


def request_body(event, common_packet, manifest, pinned_sha256):
    return {'scope': SCOPE, 'event': event, 'method_id': manifest['method_id'],
            'method_version': manifest['method_version'], 'method_manifest_sha256': pinned_sha256,
            'shared_packet_sha256': digest(common_packet)}


def verify_event(event, common_packet, submission, manifest, pinned_sha256):
    request, response, commitment = (submission[key] for key in ('request', 'response', 'commitment'))
    expected_request = request_body(event, common_packet, manifest, pinned_sha256)
    require(strict_json(request) == expected_request, 'event_request_not_bound_to_pinned_method_and_shared_packet')
    request_sha, response_sha = digest(request), digest(response)
    require(strict_json(response) == {**expected_request, 'request_sha256': request_sha, 'status': 'artificial_only'},
            'event_response_not_bound_to_request')
    require(strict_json(commitment) == {'scope': SCOPE, 'event': event, 'request_sha256': request_sha,
                                         'response_sha256': response_sha}, 'event_commitment_digest_mismatch')
    return {'event': event, 'method_manifest_sha256': pinned_sha256, 'shared_packet_sha256': digest(common_packet),
            'request_sha256': request_sha, 'response_sha256': response_sha, 'commitment_sha256': digest(commitment)}


def rehearse(manifest_bytes, pinned_sha256, artifacts, common_packets, submissions):
    method = verify_frozen_method(manifest_bytes, pinned_sha256, artifacts)
    require(len(common_packets) == 2 and common_packets.keys() == submissions.keys(), 'incomplete_artificial_event_roster')
    return [verify_event(event, packet, submissions[event], method, pinned_sha256)
            for event, packet in sorted(common_packets.items())]


def fixture_artifacts():
    prompt = 'Artificial prompt marker for provenance checking.\n'.encode('utf-8')
    artifact = 'Artificial artifact marker. Kept byte-for-byte.\n'.encode('utf-8')
    attribution = {'model_repo': 'fixture/artificial-agent', 'model_revision': '1' * 40,
                   'weights_sha256': '2' * 64, 'runtime_sha256': '3' * 64}
    raw_response = canonical({'model_repo': attribution['model_repo'], 'strategy_artifact_utf8': artifact.decode('utf-8')}) + b'\n'
    generation = canonical({'scope': SCOPE, **attribution,
                            'prompt_sha256': digest(prompt), 'raw_response_sha256': digest(raw_response)})
    return {'prompt': prompt, 'raw_response': raw_response, 'artifact': artifact, 'generation': generation,
            'execution_config': b'artificial config marker\n', 'adapter': b'artificial adapter marker\n'}


def fixture_manifest(artifacts, version):
    return {'scope': SCOPE, 'method_id': 'artificial-agent', 'method_version': version,
            'files_sha256': file_digests(artifacts)}


def fixture_commitment(request, response):
    return canonical({'scope': SCOPE, 'event': strict_json(request)['event'], 'request_sha256': digest(request),
                      'response_sha256': digest(response)})


def fixture_submission(event, packet, manifest, pinned_sha256):
    body = request_body(event, packet, manifest, pinned_sha256)
    request = canonical(body)
    response = canonical({**body, 'request_sha256': digest(request), 'status': 'artificial_only'})
    return {'request': request, 'response': response, 'commitment': fixture_commitment(request, response)}


def rejects(reason, call):
    try:
        call()
    except ValueError as exc:
        require(str(exc) == reason, f'Wrong rejection for {reason}: {exc}')
        return True
    raise AssertionError(f'Accepted invalid fixture: {reason}')


def artificial_checks():
    artifacts = fixture_artifacts()
    method = fixture_manifest(artifacts, 'fixture-v1')
    original = canonical(method)
    pinned_sha256 = digest(original)
    packets = {'fixture-event-1': b'{"artificial_common_packet":1}', 'fixture-event-2': b'{"artificial_common_packet":2}'}
    submissions = {event: fixture_submission(event, packet, method, pinned_sha256) for event, packet in packets.items()}

    def run(manifest=original, files=artifacts, claimed=submissions, pin=pinned_sha256):
        return rehearse(manifest, pin, files, packets, claimed)

    admitted = run()
    event_1, event_2 = packets
    new_method = method | {'method_version': 'fixture-v2'}
    replaced_manifest = canonical(new_method)
    fresh_pin = digest(replaced_manifest)
    replaced = {event: fixture_submission(event, packet, new_method, fresh_pin) for event, packet in packets.items()}
    wrong_version = fixture_submission(event_1, packets[event_1], new_method, pinned_sha256)
    wrong_packet = fixture_submission(event_1, packets[event_2], method, pinned_sha256)
    response_swap = submissions[event_2]['response']
    current_request = submissions[event_1]['request']
    wrong_origin = artifacts | {'artifact': b'Alternative artifact with separate pin\n'}
    wrong_origin_manifest = canonical(fixture_manifest(wrong_origin, 'fixture-v1'))

    checks = {'one_pinned_method_for_two_independently_bound_events':
              len(admitted) == 2 and {row['method_manifest_sha256'] for row in admitted} == {pinned_sha256},
              'internally_rehashed_substitute_method_rejected': rejects('registered_manifest_digest_mismatch',
                  lambda: run(manifest=replaced_manifest, claimed=replaced)),
              'internally_rehashed_one_event_version_rejected': rejects('event_request_not_bound_to_pinned_method_and_shared_packet',
                  lambda: run(claimed=submissions | {event_1: wrong_version})),
              'internally_rehashed_other_packet_rejected': rejects('event_request_not_bound_to_pinned_method_and_shared_packet',
                  lambda: run(claimed=submissions | {event_1: wrong_packet})),
              'exact_output_extraction_under_a_separate_pin_required': rejects('generation_extraction_mismatch',
                  lambda: run(manifest=wrong_origin_manifest, files=wrong_origin, pin=digest(wrong_origin_manifest))),
              'cross_event_response_rejected_despite_updated_commitment': rejects('event_response_not_bound_to_request',
                  lambda: run(claimed=submissions | {event_1: {'request': current_request, 'response': response_swap,
                                          'commitment': fixture_commitment(current_request, response_swap)}})),
              'missing_event_rejected': rejects('incomplete_artificial_event_roster',
                  lambda: run(claimed={event_1: submissions[event_1]}))}
    for name in ('artifact', 'prompt', 'raw_response', 'adapter', 'execution_config'):
        checks[f'{name}_swap_rejected'] = rejects(f'frozen_{name}_digest_mismatch',
                                                 lambda: run(files=artifacts | {name: artifacts[name] + b'changed'}))
    require(all(checks.values()), 'artificial_method_binding_checks_failed')
    return checks, admitted, method, pinned_sha256


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    checks, admitted, method, pin = artificial_checks()
    receipt = {'state': 'frozen_method_binding_verified_artificial_only', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'checks': checks, 'artificial_checks_passed': len(checks), 'artificial_events': admitted,
               'prior_fixture_manifest_sha256': pin, 'fixture_manifest': method,
               'source_files_sha256': {str(path): digest(path.read_bytes()) for path in (Path(__file__).resolve(), *SOURCES)},
               'market_inputs_read': 0, 'market_labels_read': 0, 'model_calls': 0, 'strategy_executions': 0,
               'official_method_selected': False, 'formal_protocol_frozen': False,
               'limits': ['Only in-memory artificial bytes and two artificial event commitments were checked.',
                          'The caller must supply the prior pin independently. Matching a declared capture does not establish an authentic model run or external approval.',
                          'No native action schema, historical availability, trading behavior, or return was evaluated.']}
    args.output.mkdir(parents=False, exist_ok=False)
    path = args.output / 'completion.json'
    with path.open('xb') as stream:
        stream.write(canonical(receipt) + b'\n')
    print(f'Passed {len(checks)} artificial checks. Receipt: {path}')


if __name__ == '__main__':
    main()
