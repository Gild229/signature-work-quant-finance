import argparse
from bisect import bisect_left
from collections import Counter
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection
import json
from math import log
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from time import monotonic_ns

import numpy as np


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
EVIDENCE = Path('evidence/restart_20261009')
EVENT = 'bitcoin-above-on-april-29'
INPUT_SHA = 'a40d971a122e126b583e82eea9641ec8e429f636d6af553678bc898025af7363'
CROSSWALK_SHA = '6bad39a7d6e913f9e4eade7c39278181008b4f1c0962bdd5d637007ba7b832ef'
KERNEL_SHA = '0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf'
PROTOCOL_SHA = '7910a165ac5fb60238e66ea88ce24cf1070b76b83a0032aef6326ea5359a0952'
FEATURES = ['intercept', 'centered_yes_trade_mark', 'last_second_signed_flow_ratio',
            'btc_15m_return_pct', 'log_btc_volume_last_15m_over_previous_15m']
PRICE_AGE_SECONDS = 900
ACTION_MARGIN_BP = 100
SYSTEM = ('You are estimating a binary market token price change in an offline engineering rehearsal. '
          'Use only the supplied anonymized feature rows and earlier examples. '
          'The target is YES price at the exit phase minus YES price at the entry phase, in absolute price basis points. '
          'Return one integer estimate from -10000 to 10000 per eligible slot. '
          'Return null for a slot with null current features or no earlier examples. '
          'Return exactly one JSON object with a change_bps array in the given slot order, without other fields.')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def read(path, expected):
    raw = path.read_bytes()
    require(digest(raw) == expected, f'Source checksum differs: {path.name}')
    return json.loads(raw)


def last_mark(observations, timestamps, at):
    position = bisect_left(timestamps, at) - 1
    if position < 0 or at - timestamps[position] > PRICE_AGE_SECONDS:
        return None
    return observations[position]


def asof_features(observations, timestamps, spot, closes, at):
    mark = last_mark(observations, timestamps, at)
    right = bisect_left(closes, at)
    bars = spot[max(0, right - 30):right]
    if mark is None or len(bars) != 30 or any(b[0] - a[0] != 60 for a, b in zip(bars, bars[1:])):
        return None
    earlier_volume = sum(float(row[5]) for row in bars[:15])
    recent_volume = sum(float(row[5]) for row in bars[15:])
    if not earlier_volume > 0 or not recent_volume > 0:
        return None
    _, _, amount, signed, price = mark
    require(amount > 0 and 0 <= price <= 1 and abs(signed) <= amount + 1e-9, 'Invalid retained trade feature')
    return [1.0, round(price - 0.5, 6), round(max(-1.0, min(1.0, signed / amount)), 6),
            round(100 * (float(bars[-1][4]) / float(bars[14][4]) - 1), 6),
            round(log(recent_volume / earlier_volume), 6)]


def feature_packet(market_spot, aliases, lead, entry_delay, hold):
    market, btc = (market_spot[key] for key in ('market', 'btc_spot'))
    require(market_spot['market_clock'] == 'per_case_onchain_second_aggregated'
            and market['schema'] == 'polymarket_v2_common_inputs_v1'
            and market['observation_columns'] == [
                'seconds_from_cutoff', 'trade_count', 'total_reported_notional', 'signed_reported_notional',
                'event_price_reported_notional_weighted'
            ] and [row['case_id'] for row in market['cases']] == list(aliases),
            'The one-event rehearsal requires the earlier clock family and exact input roster')
    require(btc['native_bar_interval_seconds'] == 60 and btc['column_order'] == [
        'open_seconds_from_nominal_cutoff', 'open_usdt', 'high_usdt', 'low_usdt', 'close_usdt',
        'base_volume_btc', 'quote_volume_usdt'
    ], 'The earlier common BTC bars have an unexpected schema')
    decision = -lead
    spot = [row for row in btc['rows'] if row[0] + 60 < decision]
    closes = [row[0] + 60 for row in spot]
    require(closes == sorted(set(closes)), 'BTC minute availability order changed')
    cases = []
    for slot, case in enumerate(market['cases']):
        observations = [row for row in case['observations'] if row[0] < decision]
        times = [row[0] for row in observations]
        require(times == sorted(set(times)), 'Trade timestamp order changed')
        examples = []
        start = int(case['window_start_seconds_from_cutoff']) + 1860
        for origin in range(start, decision - entry_delay - hold, hold):
            features = asof_features(observations, times, spot, closes, origin)
            opening = last_mark(observations, times, origin + entry_delay)
            exit_mark = last_mark(observations, times, origin + entry_delay + hold)
            if features is not None and opening is not None and exit_mark is not None and opening[0] < exit_mark[0]:
                examples.append([features, round((exit_mark[4] - opening[4]) * 10_000)])
        current = asof_features(observations, times, spot, closes, decision)
        cases.append({'slot': slot, 'current': current, 'past': examples})
    return compact({'schema': 'one_hour_shared_development_features_v1', 'feature_order': FEATURES,
                    'holding_seconds': hold, 'decision_to_entry_seconds': entry_delay,
                    'training_rows': '[features, observed YES trade-mark change in absolute price basis points]',
                    'slots': cases})


def load_rehearsal(project):
    pair = runpy.run_path(str(HERE / '180_bind_polymarket_development_pair_requests.py'))
    directory = project / EVIDENCE / pair['INPUT']['OUTPUT']
    row, payload, restored, _ = pair['INPUT']['read_event'](directory, EVENT, INPUT_SHA)
    tokens_dir = project / EVIDENCE / pair['CROSSWALK']
    receipt = read(tokens_dir / 'completion.json', CROSSWALK_SHA)
    crosswalk = read(tokens_dir / 'token_crosswalk.json', receipt['files_sha256']['token_crosswalk.json'])
    selected = [item for item in crosswalk if item['event_group'] == EVENT]
    require(len(selected) == 1 and selected[0]['cutoff_utc'] == row['cutoff_utc'], 'Native tokens do not match this event')
    roster = selected[0]['conditions']
    require(len(roster) == row['condition_count'] == 11
            and [c['condition_id'] for c in roster] == [c['condition_id'] for c in row['conditions']]
            and all(isinstance(c[key], str) and c[key].isdigit()
                    for c in roster for key in ('yes_asset_id', 'no_asset_id'))
            and len({c[key] for c in roster for key in ('yes_asset_id', 'no_asset_id')}) == 22,
            'Native token mapping changed')
    draft_path = project / 'configs/polymarket_prospective_net_return_candidate_v0_6.json'
    draft = read(draft_path, PROTOCOL_SHA)
    schedule = draft['candidate_clock_seconds']
    lead = schedule['decision_before_authenticated_operational_close']
    delay = schedule['response_after_decision'] + schedule['arrival_after_response_deadline']
    hold = schedule['exit_after_arrival']
    require(hold == 3600 and delay + hold < lead, 'One-hour rehearsal clock changed')
    aliases = [item['case_id'] for item in row['conditions']]
    args = (aliases, lead, delay, hold)
    common = feature_packet(restored, *args)
    later_values_changed = deepcopy(restored)
    for case in later_values_changed['market']['cases']:
        for trade in case['observations']:
            if trade[0] >= -lead:
                trade[4] = 1 - trade[4]
    for bar in later_values_changed['btc_spot']['rows']:
        if bar[0] + 60 >= -lead:
            bar[4] = '1'
    require(feature_packet(later_values_changed, *args) == common, 'Post-cutoff values affected the common packet')
    anchor = datetime.fromisoformat(row['cutoff_utc'])
    times = {key: (anchor + timedelta(seconds=offset)).isoformat() for key, offset in (
        ('source_cutoff', 0), ('illustrative_decision', -lead), ('illustrative_entry', -lead + delay),
        ('illustrative_exit', -lead + delay + hold))}
    return common, roster, pair['ACTION'], digest(payload), times


def admissible(slot):
    return slot['current'] is not None and len(slot['past']) > 0


def kalman_answers(common, project):
    replay = runpy.run_path(str(HERE / '28_replay_matched_kalman.py'))
    kernel = replay['load_kernel'](project / 'src/user_kalman_kernel.py', KERNEL_SHA)
    online, fixed, updates = [], [], []
    for slot in json.loads(common)['slots']:
        if not admissible(slot):
            online.append(None)
            fixed.append(None)
            updates.append(0)
            continue
        design = np.array(slot['current'])
        initial = np.zeros(len(design))
        beta, covariance = initial.copy(), np.eye(len(design)) * 0.04
        for features, change_bp in slot['past']:
            prior, uncertainty = kernel.kalman_predict_state(beta, covariance, 0.0001)
            beta, covariance = kernel.kalman_measurement_update(
                prior, uncertainty, np.array([features]), np.array([change_bp / 10000]), 0.01,
                robust_update=True, robust_z_threshold=2.75, min_robust_weight=0.20,
            )
        price_change = float(design @ beta)
        require(np.isfinite(price_change), 'The pinned kernel returned a nonfinite estimate')
        online.append(max(-10000, min(10000, round(price_change * 10000))))
        fixed.append(round(float(design @ initial) * 10000))
        updates.append(len(slot['past']))
    return online, fixed, updates


def request_agent(common, project, output):
    api = runpy.run_path(str(HERE / '186_check_polymarket_indexed_action_api.py'))
    slots = json.loads(common)['slots']
    empty = {'type': 'null'}
    optional = {'anyOf': [{'type': 'integer', 'minimum': -10000, 'maximum': 10000}, empty]}
    changes = {'type': 'array', 'prefixItems': [optional if admissible(slot) else empty for slot in slots],
               'minItems': len(slots), 'maxItems': len(slots)}
    request = {'model': api['ALIAS'], 'temperature': 0, 'seed': 17, 'max_tokens': 384, 'cache_prompt': False,
               'chat_template_kwargs': {'enable_thinking': False},
               'response_format': {'type': 'json_schema', 'schema': {
                   'type': 'object', 'properties': {'change_bps': changes},
                   'additionalProperties': False, 'required': ['change_bps']}},
               'messages': [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': common.decode()}]}
    wire = compact(request)
    (output / 'agent_request.json').write_bytes(wire + b'\n')
    with TemporaryDirectory(prefix='sw-one-hour-local-agent-') as folder:
        with api['runtime'](project, Path(folder), {}) as (port, key, identity):
            origin = f'http://127.0.0.1:{port}'
            native = api['API']['native']['api']
            rendered = native(origin, key, '/apply-template', request)['prompt']
            require(common.decode() in rendered, 'Agent template altered the shared input')
            tokens = native(origin, key, '/tokenize', {'content': rendered, 'add_special': True, 'parse_special': True})['tokens']
            require(len(tokens) + request['max_tokens'] < api['CONTEXT'], 'Common packet exceeds the local model context')
            with closing(HTTPConnection('127.0.0.1', port, timeout=180)) as connection:
                started = monotonic_ns()
                connection.request('POST', '/v1/chat/completions', body=wire,
                                   headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
                response = connection.getresponse()
                raw = response.read(65537)
            elapsed = monotonic_ns() - started
    (output / 'agent_response.json').write_bytes(raw)
    require(response.status == 200 and 0 < len(raw) <= 65536, f'Local Agent returned HTTP {response.status}')
    envelope = json.loads(raw)
    choice, = envelope['choices']
    require(choice['finish_reason'] == 'stop', 'Local Agent output was not complete')
    answer = json.loads(choice['message']['content'])
    values = answer['change_bps']
    require(set(answer) == {'change_bps'} and len(values) == len(slots)
            and all(value is None or (type(value) is int and -10000 <= value <= 10000) for value in values)
            and all(admissible(slot) or value is None for slot, value in zip(slots, values, strict=True)),
            'Local Agent forecasts violate the shared output schema')
    evidence = {key: value for key, value in identity.items() if key != 'scope'}
    evidence.update(request_sha256=digest(wire), response_sha256=digest(raw), prompt_tokens=len(tokens),
                    generation_ns=elapsed, usage=envelope.get('usage'))
    return values, evidence


def checked_action(condition, yes, no, forecast_bp, *, agent_not_run=False, native_quotes=None):
    result = {'condition_id': condition, 'asset_id': None, 'requested_shares': None, 'limit_price': None, 'reason_code': None}
    if forecast_bp is None:
        return result | {'status': 'not_run' if agent_not_run else 'abstained',
                         'reason_code': 'local_agent_not_requested' if agent_not_run else 'no_valid_one_hour_forecast'}
    if abs(forecast_bp) < ACTION_MARGIN_BP:
        return result | {'status': 'intentional_flat'}
    asset = yes if forecast_bp > 0 else no
    quote = (native_quotes or {}).get(asset)
    if quote is None:
        return result | {'status': 'abstained', 'reason_code': 'missing_verified_native_ask'}
    size, limit = quote
    return result | {'status': 'buy_intent', 'asset_id': asset, 'requested_shares': size, 'limit_price': limit}


def write(path, value):
    with path.open('xb') as file:
        file.write(json.dumps(value, indent=2, sort_keys=True, allow_nan=False).encode() + b'\n')


def main():
    parser = argparse.ArgumentParser(description='One stored development event and a shared one-hour action schema.')
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--run-agent', action='store_true')
    args = parser.parse_args()
    common, roster, action, source_sha, times = load_rehearsal(args.project)
    online, fixed, updates = kalman_answers(common, args.project)
    require(any(updates), 'The single archived event has no admissible earlier one-hour mark pairs')
    args.output.mkdir()
    (args.output / 'shared_input.json').write_bytes(common)
    if args.run_agent:
        agent, runtime = request_agent(common, args.project, args.output)
    else:
        agent, runtime = [None] * len(roster), None
    forecasts = {'agent': agent, 'kalman_online': online, 'kalman_fixed': fixed}
    rows = {}
    for name, values in forecasts.items():
        rows[name] = []
        for instrument, change in zip(roster, values, strict=True):
            condition, yes, no = (instrument[key] for key in ('condition_id', 'yes_asset_id', 'no_asset_id'))
            intent = checked_action(condition, yes, no, change, agent_not_run=name == 'agent' and runtime is None)
            action['verify_action'](intent, {condition: {yes, no}})
            rows[name].append(intent)
    seed = roster[0]
    condition, yes, no = (seed[key] for key in ('condition_id', 'yes_asset_id', 'no_asset_id'))
    for sign, expected in ((1, yes), (-1, no)):
        example = checked_action(condition, yes, no, sign * ACTION_MARGIN_BP, native_quotes={expected: ('10', '0.42')})
        checked = action['verify_action'](example, {condition: {yes, no}})
        require(checked['explicit_size_and_limit_present'] and checked['asset_id'] == expected, 'Artificial native action mismatch')
    payload_sha = digest(common)
    report = {'event_group': EVENT, 'shared_input_sha256': payload_sha, 'source_archive_input_sha256': source_sha,
              'forecast_target': 'one_hour_absolute_yes_price_change_from_entry_to_exit',
              'development_measurement': 'strict_asof_yes_equivalent_trade_marks', 'max_proxy_mark_age_seconds': PRICE_AGE_SECONDS,
              'forecast_bps': forecasts, 'earlier_mature_proxy_updates_per_slot': updates, 'condition_actions': rows,
              'action_schema': action['ACTION_CONTRACT'], 'minimum_directional_change_bps_for_rehearsal': ACTION_MARGIN_BP}
    write(args.output / 'forecasts_and_actions.json', report)
    summary = {'state': 'one_exposed_real_input_rehearsal', 'event_group': EVENT, 'conditions': len(roster),
               'recorded_at_utc': datetime.now(UTC).isoformat(), 'protocol_sha256': PROTOCOL_SHA,
               'runner_sha256': digest(Path(__file__).read_bytes()), 'kernel_sha256': KERNEL_SHA,
               'shared_input_sha256': payload_sha, 'source_archive_input_sha256': source_sha,
               'illustrative_clock': times, 'earlier_mature_proxy_updates': sum(updates),
               'forecast_counts': {name: sum(value is not None for value in values) for name, values in forecasts.items()},
               'action_counts': {name: dict(Counter(row['status'] for row in arms)) for name, arms in rows.items()},
               'native_buy_format_artificial_checks': 2, 'post_cutoff_mutation_check': True,
               'agent_runtime': runtime, 'new_local_llm_calls': int(runtime is not None),
               'after_cost_profit_computed': False, 'formal_evaluation': False, 'market_data_requests': 0, 'orders_sent': 0}
    write(args.output / 'completion.json', summary)
    print(json.dumps(summary, sort_keys=True))


if __name__ == '__main__':
    main()
