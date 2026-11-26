import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PROJECT = Path.home() / 'Documents/ChatGPT/SW'
EVIDENCE = 'evidence/restart_20261009'
RUN = 'work/polymarket_observed_development_20261126/agent'
OUTPUT = 'polymarket_probability_threshold_order_20261126'
RULE = '613a7d9d98c613e2f86ee7bbe3d808c24121d00ea87889d8424874c5fc8ca81d'
PINS = {
    'metadata': ('polymarket_metadata_inventory_20261125', 'bd5fea426a021b2c1f4e49704872e7802756f123a56b1cf7461882dcba699951'),
    'common': ('polymarket_shared_benchmark_inputs_20261125', '9c40b5834fca23cecfb6744a3d3af2b74e75e6bde0494deba565f8bc55c1f41a'),
    'run': ('polymarket_observed_development_20261126', '645035d911e6995fb96c0c68a91c5d3c78f0b7073dcc8d578c38cdff5a1febff'),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def read(path, expected, used):
    raw = path.read_bytes()
    require(digest(raw) == expected, f'Archived source differs: {path}')
    used[str(path)] = expected
    return raw


def index(value, key):
    indexed = {row[key]: row for row in value}
    require(len(indexed) == len(value), f'Duplicate {key}')
    return indexed


def order_audit(rows):
    ordered = sorted(rows, key=lambda row: Decimal(row['strike_usdt']))
    strikes = [Decimal(row['strike_usdt']) for row in ordered]
    require(all(strike.is_finite() and strike > 0 for strike in strikes) and len(set(strikes)) == len(strikes),
            'Thresholds must be finite, positive, and distinct')
    available = [index for index, row in enumerate(ordered) if row['probability_bp'] is not None]
    require(all(type(ordered[i]['probability_bp']) is int and 0 <= ordered[i]['probability_bp'] <= 10000
                for i in available), 'Expected original integer probabilities in basis points')
    detail = []
    for low, high in combinations(available, 2):
        left, right = ordered[low], ordered[high]
        increase = right['probability_bp'] - left['probability_bp']
        if increase > 0:
            detail.append({'lower_strike_usdt': left['strike_usdt'], 'higher_strike_usdt': right['strike_usdt'],
                           'lower_contract_id': left['condition_id'], 'higher_contract_id': right['condition_id'],
                           'lower_strike_probability_bp': left['probability_bp'], 'higher_strike_probability_bp': right['probability_bp'],
                           'increase_bp': increase, 'adjacent_in_full_roster': high == low + 1})
    count = len(ordered)
    observed = len(available)
    adjacent = sum(right == left + 1 for left, right in zip(available, available[1:]))
    return {'contracts': count, 'available_probabilities': observed, 'abstained_contracts': count - observed,
            'scheduled_pairs': count * (count - 1) // 2, 'observed_pairs': observed * (observed - 1) // 2,
            'comparable_adjacent_pairs': adjacent, 'violating_pairs': len(detail),
            'violating_adjacent_pairs': sum(row['adjacent_in_full_roster'] for row in detail),
            'largest_increase_bp': max((row['increase_bp'] for row in detail), default=0),
            'violations': detail}


def fixtures():
    rows = [{'condition_id': f'fixture_{strike}', 'strike_usdt': str(strike), 'probability_bp': probability}
            for strike, probability in ((12, 3500), (10, 3500), (13, 4100), (11, None))]
    result = order_audit(rows)
    require(result['scheduled_pairs'] == 6 and result['observed_pairs'] == 3 and result['violating_pairs'] == 2
            and result['largest_increase_bp'] == 600 and result['violating_adjacent_pairs'] == 1
            and result['comparable_adjacent_pairs'] == 1, 'Tie, abstention, threshold order, or adjacent arithmetic differs')


def audit(project):
    fixtures()
    root = project / EVIDENCE
    used = {}
    receipts = {key: json.loads(read(root / folder / 'completion.json', pin, used))
                for key, (folder, pin) in PINS.items()}

    def shared_leaf(key, leaf):
        path = root / PINS[key][0] / leaf
        return read(path, receipts[key]['files_sha256'][leaf], used)

    def run_leaf(leaf):
        path = f'{RUN}/{leaf}'
        return json.loads(read(project / path, receipts['run']['files_sha256'][path], used))

    rule_text = json.loads(shared_leaf('metadata', 'v2-resolved/coverage.json'))['operative_rule_clause']
    require(digest(rule_text.encode()) == RULE and 'Binance 1 minute candle for BTC/USDT 12:00 in the ET timezone' in rule_text
            and 'final "Close" price higher than the price specified in the title' in rule_text, 'Official rule anchor differs')
    manifest = json.loads(shared_leaf('common', 'local_pairing_manifest.json'))
    targets = {event['event_group'] for event in manifest['events']}
    archive = [json.loads(line) for line in shared_leaf('metadata', 'v2-resolved/event_inventory.jsonl').splitlines()]
    market_index = index([row for row in archive if row['event_slug'] in targets], 'event_slug')
    method, agent, bundle = (run_leaf(name) for name in ('method_receipt.json', 'completion.json', 'arm_bundle.json'))
    agent_rows = index(bundle['events'], 'event_group')
    exact = index(agent['event_receipts'], 'event')
    require(len(exact) == len(market_index) == len(targets) == len(agent_rows) == len(manifest['events']) == 14
            and manifest['outcome_files_read'] is False and receipts['run']['scoring_performed'] is False
            and receipts['run']['formal_protocol_frozen'] is False and agent['bundle_sha256']
            == receipts['run']['files_sha256'][f'{RUN}/arm_bundle.json'], 'Expected unchanged unscored historical output')
    model_runner = HERE / '38_run_polymarket_agent_development.py'
    read(model_runner, method['runner_sha256'], used)
    producer = runpy.run_path(str(model_runner))
    event_results = []
    coverage = Counter()
    for entry in manifest['events']:
        group = entry['event_group']
        catalogue, recorded, event_output = market_index[group], exact[entry['file']], agent_rows[group]
        cutoff = datetime.fromisoformat(entry['decision_time_utc'])
        reference = datetime.fromisoformat(catalogue['expected_reference_open_utc'])
        require(catalogue['metadata_ready'] and catalogue['event_date_et'] == entry['event_date_et']
                and catalogue['candidate_cutoff_utc'] == entry['decision_time_utc']
                and reference - cutoff == timedelta(hours=6), 'One event has a different reference clock or market identity')
        contracts = index(catalogue['contracts'], 'condition_id')
        require(len(contracts) == 11 and set(contracts) == set(entry['case_to_condition'].values())
                and all(contracts[c]['operative_clause_sha256'] == RULE and not contracts[c]['metadata_issues']
                        and contracts[c]['planned_end_metadata_utc'] == catalogue['expected_reference_open_utc'] for c in contracts),
                'Contract roster, operative clause, or scheduled reference differs')
        raw_packet = shared_leaf('common', f"inputs/{entry['file']}")
        require(digest(raw_packet) == recorded['input_sha256'] == entry['file_sha256'] == event_output['input_sha256']
                and method['method_version'] == recorded['method_version']
                and recorded['attempt'] == f"events/{Path(entry['file']).stem}/attempts/001"
                and recorded['error'] is None, 'Agent response does not bind to the exact case packet')
        attempt = project / RUN / recorded['attempt']
        raw_reply = read(attempt / 'raw_response.json', recorded['raw_response_sha256'], used)
        reply = producer['strict_json'](raw_reply)
        require(reply['id'] == recorded['server_response_id'] and reply['model'] == producer['MODEL_ALIAS'],
                'Agent reply identity does not match the archived model')
        cases = json.loads(raw_packet)['cases']
        values = producer['parse_answer'](reply, recorded['prompt_tokens'], cases)
        prior = index(event_output['rows'], 'condition_id')
        require(prior.keys() == contracts.keys() and {case['case_id'] for case in cases} == set(entry['case_to_condition']),
                'Archived output omitted or inserted a case')
        tested = []
        for case in cases:
            condition = entry['case_to_condition'][case['case_id']]
            value, saved = values[case['case_id']], prior[condition]
            require(Decimal(case['strike_usdt']) == Decimal(contracts[condition]['strike_usdt'])
                    and float(case['reference_open_seconds_from_cutoff']) == (reference - cutoff).total_seconds()
                    and saved['method_version'] == method['method_version'] and saved['action'] is None
                    and saved['event_group'] == group and saved['decision_time_utc'] == entry['decision_time_utc'],
                    'Case strike, reference, method, or unscored scope differs')
            require(saved['status'] == ('abstained' if value is None else 'valid')
                    and saved['probability'] == (None if value is None else value / 10000), 'Raw and normalized outputs disagree')
            tested.append({'strike_usdt': case['strike_usdt'], 'condition_id': condition, 'probability_bp': value})
        event = order_audit(tested)
        coverage.update({key: count for key, count in event.items() if key not in ('largest_increase_bp', 'violations')})
        event_results.append({'event_group': group, 'event_date_et': entry['event_date_et'], **event})
    coverage.update(assessed_events=len(event_results), events_with_any_violation=sum(row['violating_pairs'] > 0 for row in event_results))
    coverage['largest_increase_bp'] = max(row['largest_increase_bp'] for row in event_results)
    return event_results, dict(coverage), used


def run(project, output, verify):
    rows, coverage, used = audit(project)
    name = 'threshold_order_by_event.json'
    body = encode(rows)
    receipt = {'state': 'archived_agent_probability_threshold_order_checked', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'coverage': coverage, 'operative_clause_sha256': RULE, 'source_files_sha256': used,
               'runner_sha256': digest(Path(__file__).read_bytes()), 'files_sha256': {name: digest(body)},
               'new_inference_calls': 0, 'settlement_labels_opened': 0, 'formal_scores': 0, 'strategy_runs': 0,
               'adjusted_forecasts_produced': 0, 'new_market_requests': 0,
               'limits': ['Conditional on one common reference price and the retained operative first paragraph; contract exceptions were not verified.',
                          'Pair counts are dependent within events and report structural consistency only.',
                          'Kalman predicts a trade-price proxy at a condition-specific observation horizon and is excluded from the probability-order check.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require((output / name).read_bytes() == body
                and all(saved[key] == value for key, value in receipt.items() if key != 'recorded_at_utc'),
                'Archived threshold-order audit did not reproduce')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-threshold-order-', dir=output.parent) as scratch:
        stage = Path(scratch) / output.name
        stage.mkdir()
        (stage / name).write_bytes(body)
        (stage / 'completion.json').write_bytes(encode(receipt))
        require(not output.exists(), 'Output appeared during the order audit')
        stage.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    project = args.project.resolve()
    output = (args.output or project / EVIDENCE / OUTPUT).resolve()
    print(json.dumps(run(project, output, args.verify)['coverage'], sort_keys=True))


if __name__ == '__main__':
    main()
