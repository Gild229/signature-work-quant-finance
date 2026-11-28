import argparse
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy


HERE = Path(__file__).resolve().parent
CANDIDATE = 'polymarket_prospective_net_return_candidate_v0_6.json'
PRIOR_RUNNER = HERE / '201_preflight_polymarket_prospective_net_return.py'
PRIOR_RUNNER_SHA256 = '2bba7a68ab0bb34c84173697bce895268873c74e33b22d9faeeea3ceb75c7b84'


def timing_checks(base, draft, prior, operational_close, phases):
    require, clocks = base['require'], base['clocks']
    hold = timedelta(seconds=draft['holding_period_revision']['student_selected_seconds'])
    old_phases = clocks(prior, operational_close)
    checks = {
        'hold_is_one_hour_from_modeled_entry': phases['exit'] - phases['entry'] == hold == timedelta(hours=1),
        'earlier_entry_preserves_exit_before_close': phases['entry'] < old_phases['entry']
        and phases['exit'] == old_phases['exit'] < phases['close'],
    }
    plan = draft['candidate_clock_seconds']
    too_short = prior['candidate_clock_seconds']['decision_before_authenticated_operational_close']
    exactly_at_close = sum(plan[key] for key in (
        'response_after_decision', 'arrival_after_response_deadline', 'exit_after_arrival'))
    for name, cutoff_lead in (('old_cutoff_rejected_for_one_hour_hold', too_short),
                             ('exit_at_market_close_rejected', exactly_at_close)):
        changed = deepcopy(draft)
        changed['candidate_clock_seconds']['decision_before_authenticated_operational_close'] = cutoff_lead
        try:
            clocks(changed, operational_close)
        except ValueError as exc:
            if str(exc) != 'All phases must be ordered before market close':
                raise
            checks[name] = True
    require(len(checks) == 4 and all(checks.values()), f'One-hour timing check failed: {checks}')
    return checks


def main():
    parser = argparse.ArgumentParser(description='Offline rehearsal for the one-hour prospective candidate.')
    parser.add_argument('--project', type=Path, default=HERE.parent)
    parser.add_argument('--example-close', default='2000-01-01T16:00:00Z')
    parser.add_argument('--rehearse', action='store_true')
    args = parser.parse_args()
    if sha256(PRIOR_RUNNER.read_bytes()).hexdigest() != PRIOR_RUNNER_SHA256:
        raise ValueError('The preserved v0.5 rehearsal runner changed')
    base = runpy.run_path(str(PRIOR_RUNNER))
    raw = (args.project / 'configs' / CANDIDATE).read_bytes()
    draft = json.loads(raw)
    seal = draft['supersedes_candidate']
    prior_raw = (args.project / seal['path']).read_bytes()
    base['require'](base['digest'](prior_raw) == seal['sha256'], 'The archived v0.5 candidate changed')
    prior = json.loads(prior_raw)
    phases = base['clocks'](draft, args.example_close)
    result = base['route_readiness'](draft, base['read_pinned_evidence'](args.project, draft))
    boundary = timing_checks(base, draft, prior, args.example_close, phases)
    rehearsal = base['rehearse'](draft, phases) if args.rehearse else {}
    result.update(protocol_id=draft['protocol_id'], protocol_sha256=base['digest'](raw),
                  holding_period_seconds=draft['holding_period_revision']['student_selected_seconds'],
                  exit_buffer_seconds=int((phases['close'] - phases['exit']).total_seconds()),
                  illustrative_clock={key: at.isoformat() for key, at in phases.items()},
                  timing_boundary_checks=boundary, synthetic_checks=rehearsal,
                  market_requests=0, model_calls=0, formal_scores=0, orders_sent=0)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
