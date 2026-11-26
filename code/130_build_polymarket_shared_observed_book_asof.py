import argparse
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import runpy
import sys


OBSERVER_SOURCE = Path(__file__).with_name('121_record_polymarket_public_book_observations.py')
OBSERVER = runpy.run_path(str(OBSERVER_SOURCE))
SCHEMA = 'polymarket_observer_book_view_asof_v1'


def require(predicate, reason):
    if not predicate:
        raise ValueError(reason)


def integer_ns(value):
    return type(value) is int and value > 0


def checked_inputs(metadata, session_id, assets, cutoff_ns, side_age_ns, silence_ns):
    require(isinstance(session_id, str) and session_id == metadata['session_id'],
            'Cutoff belongs to a different capture session')
    roster = metadata['roster']
    OBSERVER['validate_roster'](roster)
    require(isinstance(assets, list) and assets and len(set(assets)) == len(assets) and set(assets) <= set(roster),
            'Require unique native tokens declared in the capture session')
    require(all(integer_ns(value) for value in (cutoff_ns, side_age_ns, silence_ns)),
            'Require explicit positive integer monotonic time and age limits')
    return roster


def selected_prefix(records, cutoff, state):
    for record in records:
        state['terminal'] = record
        stamp = record['monotonic_ns']
        if stamp >= cutoff:
            continue
        state['last_prefix'] = record
        kind, payload = record['kind'], record['payload']
        if kind == 'subscribed':
            state['subscribed'] = True
        elif kind == 'ping_sent':
            require(state['pending_ping_ns'] is None, 'Multiple unresolved heartbeat requests')
            state['pending_ping_ns'] = stamp
        elif kind in ('received_text', 'received_binary'):
            require(state['subscribed'], 'Received market payload before a local subscription')
            state['last_inbound_ns'] = stamp
            if kind == 'received_text' and payload == 'PONG':
                state['pending_ping_ns'] = None
        elif kind in ('terminated', 'peer_closed', 'transport_error'):
            state['link_ended'] = True
        yield record


def connection_status(state, metadata, cutoff, max_silence):
    if state['link_ended']:
        return 'collector_connection_ended'
    if not state['subscribed']:
        return 'no_local_subscription_before_cutoff'
    pending = state['pending_ping_ns']
    heartbeat_ns = Decimal(str(metadata['heartbeat_seconds'])) * 10**9
    require(heartbeat_ns.is_finite() and heartbeat_ns > 0, 'Journal heartbeat cadence must be finite and positive')
    if pending is not None and pending + heartbeat_ns <= cutoff:
        return 'application_heartbeat_overdue'
    inbound = state['last_inbound_ns']
    if inbound is None:
        return 'no_inbound_frame_before_cutoff'
    if cutoff - inbound > max_silence:
        return 'collector_inbound_silence_exceeds_limit'
    return 'observed_link_within_limits'


def quote_view(row, cutoff, max_age, link_status):
    source = row['side_sources']
    ages = None if source is None else {key: cutoff - value['received_monotonic_ns'] for key, value in source.items()}
    status = link_status
    if status == 'observed_link_within_limits':
        status = row['status']
        if status == 'two_sided_local_view':
            require(ages.keys() == {'bids', 'asks'} and min(ages.values()) > 0,
                    'Side evidence crossed the exclusive local cutoff')
            status = 'qualified_displayed_observation' if max(ages.values()) <= max_age else 'last_side_update_exceeds_age_limit'
    admitted = status == 'qualified_displayed_observation'
    return {'condition_id': row['condition_id'], 'status': status,
            'latest_side_sources': source, 'latest_side_update_age_ns': ages,
            'bids': row['bids'] if admitted else None, 'asks': row['asks'] if admitted else None}


def build_context(path, *, session_id, assets, cutoff_monotonic_ns, max_side_age_ns, max_inbound_silence_ns):
    records = OBSERVER['load_capture'](path)
    start = next(records)
    metadata = start['payload']
    roster = checked_inputs(metadata, session_id, assets, cutoff_monotonic_ns, max_side_age_ns, max_inbound_silence_ns)
    state = {'terminal': start, 'last_prefix': start, 'subscribed': False, 'last_inbound_ns': None,
             'pending_ping_ns': None, 'link_ended': False}
    prefix = selected_prefix(records, cutoff_monotonic_ns, state)
    books, diagnostics, _ = OBSERVER['observe'](prefix, roster, sys.maxsize)
    terminal = state['terminal']
    require(start['monotonic_ns'] < cutoff_monotonic_ns < terminal['monotonic_ns'],
            'Cutoff must be inside the first and last recorded monotonic coordinates of its session')
    link = connection_status(state, metadata, cutoff_monotonic_ns, max_inbound_silence_ns)
    rows = {asset: quote_view(books[asset], cutoff_monotonic_ns, max_side_age_ns, link) for asset in assets}
    context = {'schema': SCHEMA, 'session_id': session_id, 'exclusive_cutoff_monotonic_ns': cutoff_monotonic_ns,
               'max_last_side_update_age_ns': max_side_age_ns, 'max_inbound_silence_ns': max_inbound_silence_ns,
               'last_inbound_monotonic_ns': state['last_inbound_ns'], 'link_status': link,
               'last_record_before_cutoff': {'local_sequence': state['last_prefix']['local_sequence'],
                                             'sha256': state['last_prefix']['sha256']},
               'required_native_tokens': sorted(assets), 'token_views': rows, 'prefix_diagnostics': diagnostics,
               'all_required_native_tokens_have_qualified_local_display': all(
                   row['status'] == 'qualified_displayed_observation' for row in rows.values()),
               'exchange_feed_complete': False, 'collector_venue_clock_offset_verified': False,
               'venue_order_arrival_authenticated': False,
               'strategy_returns_calculated': 0}
    return {'context': context, 'context_sha256': hashlib.sha256(OBSERVER['canonical'](context).encode()).hexdigest(),
            'verified_journal_terminal_sha256': terminal['sha256']}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('journal', type=Path)
    parser.add_argument('--session-id', required=True)
    parser.add_argument('--asset-id', action='append', required=True)
    parser.add_argument('--exclusive-cutoff-monotonic-ns', type=int, required=True)
    parser.add_argument('--max-side-age-ns', type=int, required=True)
    parser.add_argument('--max-inbound-silence-ns', type=int, required=True)
    args = parser.parse_args()
    packet = build_context(args.journal, session_id=args.session_id, assets=args.asset_id,
                           cutoff_monotonic_ns=args.exclusive_cutoff_monotonic_ns,
                           max_side_age_ns=args.max_side_age_ns, max_inbound_silence_ns=args.max_inbound_silence_ns)
    print(json.dumps(packet, sort_keys=True, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
