import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
INPUT_PATH = HERE / '177_prepare_polymarket_shared_development_inputs.py'
ACTION_PATH = HERE / '99_gate_polymarket_method_action_commitments.py'
INPUT = runpy.run_path(str(INPUT_PATH))
ACTION = runpy.run_path(str(ACTION_PATH))
PROJECT, EVIDENCE, compact, sha, require = (INPUT[k] for k in ('PROJECT', 'EVIDENCE', 'compact', 'sha', 'require'))
ARMS = ACTION['ARMS']
INPUT_SHA = 'a40d971a122e126b583e82eea9641ec8e429f636d6af553678bc898025af7363'
CROSSWALK = 'polymarket_development_token_crosswalk_20261126'
OUTPUT = 'polymarket_bound_development_pair_requests_20261126'
SCOPE = 'shared_btc_polymarket_development_input_only'
UNAVAILABLE = ACTION['UNAVAILABLE']


def strict_object(raw):
    def reject_constant(value):
        raise ValueError(f'Unexpected JSON constant {value}')

    value = json.loads(raw, object_pairs_hook=ACTION['unique_dict'], parse_constant=reject_constant)
    require(type(value) is dict, 'Expected one JSON object')
    return value


def strict_clock(value):
    require(isinstance(value, str), 'Clock must be a UTC timestamp string')
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() == timedelta(0), 'Expected explicit UTC for a local process timestamp')
    return stamp


@dataclass(frozen=True)
class Instrument:
    condition_id: str
    source_case: str | int
    yes_asset_id: str | None
    no_asset_id: str | None

    def assets(self):
        return (self.yes_asset_id, self.no_asset_id) if self.yes_asset_id is not None else ()


@dataclass(frozen=True)
class Event:
    event_group: str
    event_date_et: str
    cutoff_utc: str
    market_clock: str
    same_payload: bytes
    roster: tuple[Instrument, ...]
    input_receipt_sha256: str
    crosswalk_receipt_sha256: str

    def identity(self):
        return {'event_group': self.event_group, 'event_date_et': self.event_date_et, 'cutoff_utc': self.cutoff_utc,
                'input_scope': SCOPE, 'market_clock': self.market_clock, 'payload_sha256': sha(self.same_payload),
                'input_receipt_sha256': self.input_receipt_sha256, 'crosswalk_receipt_sha256': self.crosswalk_receipt_sha256,
                'roster_sha256': sha(compact([vars(instrument) for instrument in self.roster])),
                'historical_spot_receipt_utc': None, 'formal_input_eligible': False}


def load_events(project, crosswalk_receipt_sha256):
    evidence = project / EVIDENCE
    input_dir, token_dir = evidence / INPUT['OUTPUT'], evidence / CROSSWALK
    read = INPUT['read']
    common = json.loads(read(input_dir / 'completion.json', INPUT_SHA))
    common_index = json.loads(read(input_dir / 'events.json', common['files_sha256']['events.json']))
    crosswalk = json.loads(read(token_dir / 'completion.json', crosswalk_receipt_sha256))
    rows = json.loads(read(token_dir / 'token_crosswalk.json', crosswalk['files_sha256']['token_crosswalk.json']))
    by_group = INPUT['index'](rows, 'event_group')
    require(len(common_index) == len(by_group) == 18
            and {row['event_group'] for row in common_index} == by_group.keys(), 'Event identities differ across sources')
    assets = set()
    for row in common_index:
        group = row['event_group']
        original, payload, _, _ = INPUT['read_event'](input_dir, group, INPUT_SHA)
        tokens = by_group[group]
        require(all(original[key] == tokens[key] for key in ('event_date_et', 'event_group', 'cutoff_utc')),
                'Token roster is bound to another event or cutoff')
        instruments = []
        for instrument, token in zip(original['conditions'], tokens['conditions'], strict=True):
            condition = instrument['condition_id']
            require(condition == token['condition_id'], 'Token roster has a missing or reordered condition')
            yes, no = (token[key] for key in ('yes_asset_id', 'no_asset_id'))
            if yes is not None or no is not None:
                require(all(isinstance(item, str) and 1 <= len(item) <= 78 and item.isascii() and item.isdecimal()
                            and item == str(int(item)) and 0 < int(item) < 2**256 for item in (yes, no))
                        and yes != no and yes not in assets and no not in assets, 'Token IDs are invalid or reused')
                assets.update((yes, no))
            require('yes_asset_id' not in instrument or (yes, no) == (instrument['yes_asset_id'], instrument['no_asset_id']),
                    'Native IDs differ from the original shared reader')
            alias = instrument['case_id'] if 'case_id' in instrument else instrument['condition_index']
            instruments.append(Instrument(condition, alias, yes, no))
        require(len(instruments) == original['condition_count'] == 11, 'Incomplete event family')
        yield Event(group, original['event_date_et'], original['cutoff_utc'], original['market_clock_basis'], payload,
                    tuple(instruments), INPUT_SHA, crosswalk_receipt_sha256)


def paired_request(event, manifests, pins):
    require(set(manifests) == set(pins) == set(ARMS), 'An independently pinned method manifest is required for each arm')
    require(len(set(pins.values())) == len(ARMS), 'Each arm requires its own manifest')
    result = {}
    for arm in ARMS:
        manifest_raw = manifests[arm]
        require(ACTION['valid_hash'](pins[arm]) and sha(manifest_raw) == pins[arm], 'Method manifest pin differs')
        manifest = strict_object(manifest_raw)
        names = {'method_id', 'method_version'}
        digests = {'artifact_sha256', 'config_sha256', 'decoder_sha256'}
        require(manifest.keys() == {'arm', 'input_scope', 'schema'} | names | digests
                and manifest['schema'] == 'development_method_version_v1' and manifest['arm'] == arm
                and manifest['input_scope'] == SCOPE
                and all(isinstance(manifest[name], str) and ACTION['NAME'].fullmatch(manifest[name]) for name in names)
                and all(ACTION['valid_hash'](manifest[key]) for key in digests), 'Invalid bounded method manifest')
        result[arm] = compact({'schema': 'development_paired_method_request_v1', 'arm': arm, **event.identity(),
                               'method_manifest_sha256': pins[arm], 'method_id': manifest['method_id'],
                               'method_version': manifest['method_version'], 'outside_context_enabled': False})
    return result, event.same_payload


def ingest_response(event, arm, manifests, pins, request_raw, response_raw, local_clock):
    requests, payload = paired_request(event, manifests, pins)
    require(arm in ARMS and request_raw == requests[arm], 'Request differs from the expected event, method or payload')
    if response_raw is None:
        require(local_clock is None, 'A missing response cannot claim a validated clock')
        return {'arm': arm, 'status': 'no_response', 'valid_intent_shapes': 0, 'formal_execution_eligible': False}
    require(type(local_clock) is dict and local_clock.keys() == {'request_utc', 'validated_utc'}
            and strict_clock(local_clock['validated_utc']) >= strict_clock(local_clock['request_utc'])
            >= strict_clock(event.cutoff_utc), 'Inconsistent local validation clock')
    response = strict_object(response_raw)
    keys = {'schema', 'arm', 'request_sha256', 'method_manifest_sha256', 'condition_actions'}
    require(response.keys() == keys and response['schema'] == 'development_paired_method_response_v1'
            and response['arm'] == arm and response['request_sha256'] == sha(request_raw)
            and response['method_manifest_sha256'] == pins[arm] and type(response['condition_actions']) is list,
            'Response identity, pinned request or method does not match')
    tokens = {instrument.condition_id: instrument.assets() for instrument in event.roster}
    checked = [ACTION['verify_action'](row, tokens) for row in response['condition_actions']]
    roster = ACTION['unique_index'](checked, 'condition_id')
    require(roster.keys() == tokens.keys(), 'Response must cover every condition exactly once')
    require(all(row['status'] != 'buy_intent' or row['explicit_size_and_limit_present'] for row in checked),
            'Buy intent lacks explicit size or limit')
    return {'arm': arm, 'status': 'development_response_shape_checked', 'request_sha256': sha(request_raw),
            'response_sha256': sha(response_raw), 'payload_sha256': sha(payload), 'declared_local_clock': local_clock,
            'local_clock_measured_by_recorder': False,
            'historical_ready_at_utc': None, 'formal_execution_eligible': False,
            'valid_intent_shapes': sum(row['status'] not in UNAVAILABLE for row in checked),
            'actions': [{field: roster[instrument.condition_id][field] for field in ACTION['ACTION']}
                        for instrument in event.roster]}


def status_rows(event):
    shared = event.identity()
    return [{**shared, 'condition_id': instrument.condition_id, 'source_case': instrument.source_case, 'arm': arm,
             'native_pair_bound': bool(instrument.assets()), 'status': 'not_run', 'method_manifest_sha256': None,
             'request_sha256': None, 'response_sha256': None, 'declared_local_clock': None, 'historical_ready_at_utc': None,
             'execution_ready': False, 'action': None}
            for arm in ARMS for instrument in event.roster]


def fixture_checks():
    conditions = tuple(Instrument('0x' + f'{number:064x}', index, str(2 * number), str(2 * number + 1))
                       for index, number in enumerate((1, 2)))
    event = Event('fictional_fixture', '2000-01-01', '2000-01-01T00:00:00+00:00', 'fictional_clock',
                  b'fictional shared payload', conditions, 'a' * 64, 'b' * 64)
    manifests = {arm: compact({'schema': 'development_method_version_v1', 'arm': arm, 'input_scope': SCOPE,
                               'method_id': f'{arm}_fixture', 'method_version': 'fixture-v1', 'artifact_sha256': 'c' * 64,
                               'config_sha256': 'd' * 64, 'decoder_sha256': 'e' * 64}) for arm in ARMS}
    pins = {arm: sha(raw) for arm, raw in manifests.items()}
    requests, payload = paired_request(event, manifests, pins)
    expected = json.loads(requests['agent'])
    require(payload == event.same_payload and expected['payload_sha256'] == json.loads(requests['kalman'])['payload_sha256'],
            'Fictional method requests did not bind identical content')
    buy = {'condition_id': conditions[0].condition_id, 'status': 'buy_intent', 'asset_id': conditions[0].yes_asset_id,
           'requested_shares': '2', 'limit_price': '0.45', 'reason_code': None}
    abstain = {'condition_id': conditions[1].condition_id, 'status': 'abstained', 'asset_id': None,
               'requested_shares': None, 'limit_price': None, 'reason_code': 'fixture_reason'}
    reply = {'schema': 'development_paired_method_response_v1', 'arm': 'agent', 'request_sha256': sha(requests['agent']),
             'method_manifest_sha256': pins['agent'], 'condition_actions': [buy, abstain]}
    clock = {'request_utc': '2000-01-01T00:00:01+00:00', 'validated_utc': '2000-01-01T00:00:02+00:00'}

    def check(body, request=requests['agent'], timing=clock):
        return ingest_response(event, 'agent', manifests, pins, request, body, timing)

    valid = check(compact(reply))
    require([row['status'] for row in valid['actions']] == ['buy_intent', 'abstained']
            and not valid['formal_execution_eligible'] and valid['historical_ready_at_utc'] is None,
            'Fictional output was changed or made eligible for execution')
    require(check(None, timing=None)['status'] == 'no_response', 'Missing response was relabeled')
    failures = {
        'different_arm_request': (compact(reply), requests['kalman'], clock),
        'wrong_request_digest': (compact(reply | {'request_sha256': '0' * 64}), requests['agent'], clock),
        'missing_condition': (compact(reply | {'condition_actions': [buy]}), requests['agent'], clock),
        'duplicate_condition': (compact(reply | {'condition_actions': [buy, buy]}), requests['agent'], clock),
        'other_contract_asset': (compact(reply | {'condition_actions': [buy | {'asset_id': conditions[1].yes_asset_id}, abstain]}),
                                 requests['agent'], clock),
        'unsized_buy': (compact(reply | {'condition_actions': [buy | {'limit_price': None, 'requested_shares': None}, abstain]}),
                        requests['agent'], clock),
        'duplicate_response_key': (b'{"schema":1,"schema":2}', requests['agent'], clock),
        'missing_response_false_clock': (None, requests['agent'], clock),
        'response_missing_clock': (compact(reply), requests['agent'], None),
        'premature_local_clock': (compact(reply), requests['agent'], clock | {'request_utc': '1999-12-31T23:59:59+00:00'}),
    }
    for name, arguments in failures.items():
        try:
            check(*arguments)
        except ValueError:
            continue
        raise ValueError(f'Invalid artificial response accepted: {name}')
    changed = Event(event.event_group, event.event_date_et, event.cutoff_utc, event.market_clock, b'changed payload',
                    event.roster, event.input_receipt_sha256, event.crosswalk_receipt_sha256)
    try:
        ingest_response(changed, 'agent', manifests, pins, requests['agent'], compact(reply), clock)
    except ValueError as error:
        require(str(error) == 'Request differs from the expected event, method or payload', 'Unexpected binding refusal')
    else:
        raise ValueError('Request replayed on a different input packet')
    return [*failures, 'different_payload_request']


def snapshot(project, output, crosswalk_sha256):
    require(not output.exists(), 'Output already exists')
    checks = fixture_checks()
    events = list(load_events(project, crosswalk_sha256))
    rows = [row for event in events for row in status_rows(event)]
    require(len(rows) == 396 and Counter(row['status'] for row in rows) == {'not_run': 396}, 'Development status census differs')
    body = compact(rows)
    report = {'state': 'development_input_and_native_token_status_bound', 'recorded_at_utc': datetime.now(UTC).isoformat(),
              'development_event_groups': len(events), 'conditions': sum(len(event.roster) for event in events),
              'native_pairs_bound': sum(bool(instrument.assets()) for event in events for instrument in event.roster),
              'method_condition_status_rows': len(rows), 'status_counts': {'not_run': len(rows)},
              'input_receipt_sha256': INPUT_SHA, 'crosswalk_receipt_sha256': crosswalk_sha256,
              'artificial_rejections_verified': checks, 'real_method_requests_sent': 0, 'real_model_outputs_read': 0,
              'formal_actions_admitted': 0, 'strategy_scores_computed': 0, 'paid_api_calls': 0, 'brokerage_orders': 0,
              'files_sha256': {'paired_development_status.json': sha(body)},
              'source_code_sha256': {str(path): sha(path.read_bytes()) for path in (Path(__file__), INPUT_PATH, ACTION_PATH)}}
    with TemporaryDirectory(prefix='sw-paired-inputs-', dir=output.parent) as temporary:
        stage = Path(temporary) / output.name
        stage.mkdir()
        (stage / 'paired_development_status.json').write_bytes(body)
        (stage / 'completion.json').write_bytes(compact(report))
        require(not output.exists(), 'Output appeared while preparing event rows')
        stage.rename(output)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--crosswalk-receipt-sha256', required=True)
    args = parser.parse_args()
    project = args.project.resolve()
    output = (args.output or project / EVIDENCE / OUTPUT).resolve()
    report = snapshot(project, output, args.crosswalk_receipt_sha256)
    print(report['state'], report['conditions'], report['native_pairs_bound'], report['method_condition_status_rows'])


if __name__ == '__main__':
    main()
