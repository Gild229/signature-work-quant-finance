import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import sys
from tempfile import TemporaryDirectory


RECORDER = Path(__file__).with_name('121_record_polymarket_public_book_observations.py')
EVIDENCE = Path('/Users/lyc1z/Documents/ChatGPT/SW/evidence/restart_20261009')
RETAINED = EVIDENCE / 'polymarket_public_book_observer_remote_transport_check_20261126'
OUTPUT = EVIDENCE / 'polymarket_public_ws_execution_term_intake_20261126'
ASSET_ID = re.compile('[1-9][0-9]{0,77}')
VENUE_MS = re.compile('[1-9][0-9]{0,15}')
TICK = re.compile(r'0\.[0-9]{1,18}')


def digest(path):
    with path.open('rb') as source:
        return sha256(source.read()).hexdigest()


def unique_object(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError('Native frame has a duplicate field')
    return result


def tick_value(value):
    if not isinstance(value, str) or not TICK.fullmatch(value) or Decimal(value) == 0:
        raise ValueError('Expected positive exact native decimal tick text below one')
    return value


def venue_timestamp(value):
    if not isinstance(value, str) or not VENUE_MS.fullmatch(value):
        raise ValueError('Expected native positive venue epoch millisecond text')
    return int(value)


def source_key(record, ordinal, event):
    return {
        'venue_timestamp_ms_raw': event['timestamp'],
        'venue_timestamp_ms': venue_timestamp(event['timestamp']),
        'received_monotonic_ns': record['monotonic_ns'],
        'received_utc_epoch_ns': record['utc_epoch_ns'],
        'local_sequence': record['local_sequence'],
        'record_sha256': record['sha256'],
        'event_ordinal': ordinal,
        'event_type': event['event_type'],
    }


@dataclass
class TokenState:
    initial_book: dict | None = None
    venue_watermark_ms: int = 0
    tick: dict | None = None
    invalidated_by: str | None = None

    def invalidate(self, reason):
        self.initial_book = None
        self.tick = None
        self.invalidated_by = reason

    def ingest(self, event, source):
        venue_ms = source['venue_timestamp_ms']
        previous_watermark = self.venue_watermark_ms
        self.venue_watermark_ms = max(previous_watermark, venue_ms)
        if venue_ms < previous_watermark:
            self.invalidate('venue_clock_regression')
            return self.invalidated_by

        if event['event_type'] == 'book':
            return self.ingest_book(event, source, previous_watermark)
        if event['event_type'] == 'tick_size_change':
            return self.ingest_transition(event, source, previous_watermark)
        return 'native_market_update_without_execution_terms'

    def ingest_book(self, event, source, previous_watermark):
        if not isinstance(event.get('bids'), list) or not isinstance(event.get('asks'), list):
            self.invalidate('malformed_initial_or_refresh_book')
            return self.invalidated_by

        raw_tick = None
        if 'tick_size' in event:
            try:
                raw_tick = tick_value(event['tick_size'])
            except ValueError:
                self.invalidate('malformed_native_book_tick')
                return self.invalidated_by

        venue_ms = source['venue_timestamp_ms']
        if self.initial_book is None:
            if venue_ms <= previous_watermark:
                return 'unseeded_same_venue_clock_book_ignored'
            self.initial_book = source
            self.invalidated_by = None
        if raw_tick is None:
            return 'book_without_explicit_tick'

        if venue_ms == previous_watermark:
            if self.tick is not None and Decimal(raw_tick) == Decimal(self.tick['tick_size_raw']):
                return 'same_clock_unchanged_tick_did_not_refresh'
            self.invalidate('ambiguous_same_venue_clock_book_tick')
            return self.invalidated_by
        self.tick = {
            'kind': 'direct_native_book_tick',
            'tick_size_raw': raw_tick,
            'old_tick_size_raw': None,
            'previous_tick_source': None,
            'source': source,
        }
        return 'direct_native_book_tick'

    def ingest_transition(self, event, source, previous_watermark):
        if self.initial_book is None or self.tick is None:
            self.invalidate('tick_transition_without_explicit_initial_tick')
            return self.invalidated_by
        if source['venue_timestamp_ms'] <= previous_watermark:
            self.invalidate('tick_transition_without_newer_venue_clock')
            return self.invalidated_by
        try:
            old_tick = tick_value(event.get('old_tick_size'))
            new_tick = tick_value(event.get('new_tick_size'))
        except ValueError:
            self.invalidate('malformed_native_tick_transition')
            return self.invalidated_by
        if Decimal(old_tick) != Decimal(self.tick['tick_size_raw']) or Decimal(new_tick) == Decimal(old_tick):
            self.invalidate('tick_transition_prior_mismatch_or_no_change')
            return self.invalidated_by
        self.tick = {
            'kind': 'native_tick_size_change',
            'tick_size_raw': new_tick,
            'old_tick_size_raw': old_tick,
            'previous_tick_source': self.tick['source'],
            'source': source,
        }
        return 'native_tick_size_change'


def event_tokens(event, roster):
    kind = event['event_type']
    if kind in {'new_market', 'market_resolved'}:
        return ()
    if kind not in {'book', 'tick_size_change', 'price_change', 'last_trade_price', 'best_bid_ask'}:
        raise ValueError('Unsupported native message type')
    condition = event['market']
    if condition not in roster.values():
        raise ValueError('Native message does not match a subscribed condition')
    if kind == 'price_change':
        changes = event['price_changes']
        if not isinstance(changes, list) or not changes:
            raise ValueError('Expected a nonempty native price-change batch')
        tokens = tuple(dict.fromkeys(change['asset_id'] for change in changes))
    else:
        tokens = (event['asset_id'],)
    for token in tokens:
        if not isinstance(token, str) or not ASSET_ID.fullmatch(token) or roster.get(token, condition) != condition:
            raise ValueError('Native message has an invalid token or token/condition pair')
    return tuple(token for token in tokens if token in roster)


def project_frame(record, roster, states, diagnostics):
    if record['payload'] == 'PONG':
        diagnostics['application_pong'] += 1
        return
    decoded = json.loads(record['payload'], object_pairs_hook=unique_object)
    events = decoded if isinstance(decoded, list) else [decoded]
    for ordinal, event in enumerate(events):
        assets = event_tokens(event, roster)
        if not assets:
            diagnostics['no_bound_token_in_native_message'] += 1
            continue
        source = source_key(record, ordinal, event)
        for asset in assets:
            diagnostics[states[asset].ingest(event, source)] += 1


def execution_terms_at(journal_path, *, session_id, exclusive_monotonic_cutoff_ns):
    journal = runpy.run_path(str(RECORDER))
    records = list(journal['load_capture'](Path(journal_path)))
    if any(type(record['monotonic_ns']) is not int or type(record['utc_epoch_ns']) is not int for record in records):
        raise ValueError('Expected integer local clocks in journal')
    metadata = records[0]['payload']
    if not isinstance(session_id, str) or metadata['session_id'] != session_id:
        raise ValueError('Caller session ID must match this journal')
    if type(exclusive_monotonic_cutoff_ns) is not int or not (
            records[0]['monotonic_ns'] < exclusive_monotonic_cutoff_ns <= records[-1]['monotonic_ns']):
        raise ValueError('Exclusive cutoff must be an integer monotonic clock within this session')

    roster = metadata['roster']
    journal['validate_roster'](roster)
    states = {asset: TokenState() for asset in roster}
    diagnostics = Counter()
    phase = 'started'
    session_stop = None
    for record in records[1:]:
        if record['monotonic_ns'] >= exclusive_monotonic_cutoff_ns:
            break
        kind = record['kind']
        try:
            if kind == 'connected' and phase == 'started':
                phase = 'connected'
            elif kind == 'subscribed' and phase == 'connected':
                payload = json.loads(record['payload'], object_pairs_hook=unique_object)
                if payload != {'assets_ids': sorted(roster), 'type': 'market'}:
                    raise ValueError('Local subscription does not bind exactly the journal roster')
                phase = 'subscribed'
            elif kind == 'received_text' and phase == 'subscribed':
                project_frame(record, roster, states, diagnostics)
            elif kind == 'ping_sent' and phase == 'subscribed':
                diagnostics['application_ping'] += 1
            else:
                raise ValueError('Journal stop, unsupported frame or invalid session transition')
        except (ValueError, TypeError, KeyError, ArithmeticError, AttributeError):
            for state in states.values():
                state.invalidate('session_interrupted')
            session_stop = {key: record[key] for key in ('kind', 'monotonic_ns', 'utc_epoch_ns', 'local_sequence', 'sha256')}
            diagnostics['session_interruption'] += 1
            break

    observations = {}
    for asset, condition in roster.items():
        state = states[asset]
        observations[asset] = {
            'condition_id': condition,
            'asset_id': asset,
            'initial_book_source': state.initial_book,
            'local_tick_observation': state.tick,
            'invalidated_by': state.invalidated_by,
            'min_order_size': None,
            'fee_rate': None,
            'min_size_and_fee_status': 'no_dedicated_native_minimum_or_fee_schedule_bound',
            'tick_freshness_verified': False,
            'active_tick_at_cutoff_authenticated': False,
        }
    return {
        'session_id': session_id,
        'exclusive_monotonic_cutoff_ns': exclusive_monotonic_cutoff_ns,
        'status': 'local_metadata_observations_only',
        'observations_by_asset': observations,
        'diagnostics': dict(diagnostics),
        'session_interruption': session_stop,
        'continuous_native_market_stream_verified': False,
        'venue_timestamp_and_local_receipt_clock_reconciled': False,
        'stream_authenticated_execution_terms': False,
    }


def write_fixture(path, session_id, roster, frames):
    journal = runpy.run_path(str(RECORDER))
    rows = [('started', {'schema': journal['SCHEMA'], 'session_id': session_id, 'roster': roster}),
            ('connected', None), ('subscribed', journal['canonical']({'assets_ids': sorted(roster), 'type': 'market'}))]
    rows.extend(('received_text', json.dumps(frame)) if isinstance(frame, (list, dict)) else frame for frame in frames)
    rows.append(('terminated', {'reason': 'fixture_finished'}))
    parent = journal['HASH_ZERO']
    with path.open('w', encoding='utf-8') as target:
        for sequence, (kind, payload) in enumerate(rows):
            row = {'local_sequence': sequence, 'utc_epoch_ns': 10000 + 100 * sequence,
                   'monotonic_ns': 100 * (sequence + 1), 'kind': kind, 'payload': payload, 'previous_sha256': parent}
            parent = sha256(journal['canonical'](row).encode()).hexdigest()
            target.write(journal['canonical'](row | {'sha256': parent}) + '\n')
    return 100 * len(rows)


def self_check():
    if sys.flags.optimize:
        raise RuntimeError('Run fixture assertions without Python optimization')

    condition = '0x' + 'a' * 64
    second_condition = '0x' + 'b' * 64
    roster = {'1': condition, '2': second_condition}
    book = {'event_type': 'book', 'market': condition, 'asset_id': '1', 'timestamp': '100',
            'bids': [], 'asks': [], 'tick_size': '0.0100'}
    transition = {'event_type': 'tick_size_change', 'market': condition, 'asset_id': '1', 'timestamp': '110',
                  'old_tick_size': '0.01', 'new_tick_size': '0.001'}
    price_change = {'event_type': 'price_change', 'market': condition, 'timestamp': '120',
                    'price_changes': [{'asset_id': '1'}, {'asset_id': '4'}]}
    last_trade = {'event_type': 'last_trade_price', 'market': condition, 'asset_id': '1', 'timestamp': '130',
                  'fee_rate_bps': '0'}
    no_tick_book = {key: value for key, value in book.items() if key != 'tick_size'}

    with TemporaryDirectory(prefix='sw-native-tick-check-') as directory:
        path = Path(directory) / 'fixture.jsonl'

        def read(frames, cutoff=None, journal_session='fixture', caller_session='fixture'):
            terminal = write_fixture(path, journal_session, roster, frames)
            return execution_terms_at(path, session_id=caller_session,
                                      exclusive_monotonic_cutoff_ns=terminal if cutoff is None else cutoff)

        def observe(frames, cutoff=None):
            return read(frames, cutoff)['observations_by_asset']['1']

        direct = observe([[book], transition], 500)
        assert direct['local_tick_observation']['tick_size_raw'] == '0.0100'
        assert direct['local_tick_observation']['source']['event_ordinal'] == 0
        assert observe([book], 400)['local_tick_observation'] is None
        updated = observe([book, transition, price_change, last_trade])
        assert updated['local_tick_observation']['tick_size_raw'] == '0.001'
        assert updated['local_tick_observation']['source']['venue_timestamp_ms'] == 110
        assert updated['local_tick_observation']['previous_tick_source']['venue_timestamp_ms'] == 100
        assert updated['min_order_size'] is None and updated['fee_rate'] is None
        assert updated['tick_freshness_verified'] is False
        assert observe([book, transition | {'old_tick_size': '0.1'}])['invalidated_by'] == 'tick_transition_prior_mismatch_or_no_change'
        assert observe([book, price_change, transition])['invalidated_by'] == 'venue_clock_regression'
        assert observe([book, price_change, transition | {'timestamp': '120'}])['invalidated_by'] == 'tick_transition_without_newer_venue_clock'
        assert observe([book, price_change, book | {'timestamp': '119'}])['local_tick_observation'] is None
        assert observe([book, book])['local_tick_observation']['source']['local_sequence'] == 3
        assert observe([book, book | {'tick_size': '0.001'}])['invalidated_by'] == 'ambiguous_same_venue_clock_book_tick'
        assert observe([no_tick_book, transition])['invalidated_by'] == 'tick_transition_without_explicit_initial_tick'
        assert observe([book, transition | {'old_tick_size': '0.1'},
                        book | {'timestamp': '111'}])['local_tick_observation']['tick_size_raw'] == '0.0100'
        assert observe([book, ('transport_error', {'class': 'FixtureDropped'}), book])['invalidated_by'] == 'session_interrupted'
        assert observe([book, ('received_binary', 'c2FtcGxl')])['local_tick_observation'] is None
        duplicate_tick = ('received_text', json.dumps(book)[:-1] + ',"tick_size":"0.001"}')
        assert observe([book, duplicate_tick])['invalidated_by'] == 'session_interrupted'
        assert observe([book, duplicate_tick], 500)['local_tick_observation']['tick_size_raw'] == '0.0100'
        assert read([book])['observations_by_asset']['2']['local_tick_observation'] is None
        assert observe([book, price_change | {'price_changes': [{'asset_id': '2'}]}])['invalidated_by'] == 'session_interrupted'
        assert read([transition], journal_session='reconnected', caller_session='reconnected')['observations_by_asset']['1']['local_tick_observation'] is None
        fresh = read([book | {'tick_size': '0.001'}], journal_session='reconnected', caller_session='reconnected')
        assert fresh['observations_by_asset']['1']['local_tick_observation']['tick_size_raw'] == '0.001'
        try:
            read([book], journal_session='reconnected', caller_session='fixture')
        except ValueError:
            pass
        else:
            raise AssertionError('A foreign session was accepted')
        try:
            read([book], 501)
        except ValueError:
            pass
        else:
            raise AssertionError('A cutoff beyond the terminal receipt was accepted')
    return {'passed_assertions_and_exception_checks': 26, 'fixture_only': True}


def check_retained_example():
    manifest_file = RETAINED / 'completion.json'
    manifest = json.loads(manifest_file.read_text())
    journal_file = RETAINED / 'transport_journal.jsonl'
    sample_roster = RETAINED / 'sample_roster.json'
    bad_inputs = [path.name for path in (journal_file, sample_roster)
                  if digest(path) != manifest['files_sha256'][path.name]]
    if bad_inputs:
        raise ValueError(f'Retained nonresearch input did not match its manifest: {bad_inputs}')
    reader = runpy.run_path(str(RECORDER))
    records = list(reader['load_capture'](journal_file))
    if records[-1]['sha256'] != manifest['terminal_record_sha256'] or (
            records[0]['payload']['roster'] != json.loads(sample_roster.read_text())):
        raise ValueError('Retained nonresearch session does not bind the terminal digest and sample roster')

    result = execution_terms_at(journal_file, session_id=records[0]['payload']['session_id'],
                                exclusive_monotonic_cutoff_ns=records[-1]['monotonic_ns'])
    asset, observation = next(iter(result['observations_by_asset'].items()))
    tick = observation['local_tick_observation']
    if len(result['observations_by_asset']) != 1 or tick is None or tick['tick_size_raw'] != '0.001' or (
            tick['source']['local_sequence'] != 3 or result['diagnostics'] != {
                'direct_native_book_tick': 1, 'native_market_update_without_execution_terms': 3,
                'application_ping': 1, 'application_pong': 1}):
        raise ValueError('Retained nonresearch sample did not reproduce exactly one expected direct tick')
    if execution_terms_at(journal_file, session_id=records[0]['payload']['session_id'],
                          exclusive_monotonic_cutoff_ns=records[3]['monotonic_ns'])['observations_by_asset'][asset]['local_tick_observation'] is not None:
        raise ValueError('Native tick appeared at an exclusive cutoff equal to its receipt')

    software = self_check()
    OUTPUT.mkdir(exist_ok=False)
    sample_file = OUTPUT / 'nonresearch_sample_execution_term_observations.json'
    sample_file.write_text(json.dumps(result, indent=2) + '\n')
    receipt = {
        'status': 'offline_native_websocket_tick_metadata_intake_verified',
        'recorded_at_utc': datetime.now(UTC).isoformat(),
        'scope': 'Retained official documentation example token only and separate artificial journal tests',
        'retained_transport_official_source': manifest['official_source'],
        'runner': str(Path(__file__).resolve()), 'runner_sha256': digest(Path(__file__)),
        'input_sha256': {str(path): digest(path) for path in (manifest_file, journal_file, sample_roster, RECORDER)},
        'software_checks': software,
        'actual_sample_direct_observations': 1,
        'actual_sample_tick_size_raw': tick['tick_size_raw'],
        'actual_sample_tick_change_observations': 0,
        'actual_sample_min_order_size_observations': 0,
        'actual_sample_fee_schedule_observations': 0,
        'actual_sample_receipt_exclusive_cutoff_verified': True,
        'new_network_requests': 0,
        'target_research_conditions_observed': 0,
        'historical_execution_terms_established': False,
        'current_exchange_execution_terms_for_research_established': False,
        'market_scoring_performed': False,
        'sample_file': sample_file.name,
        'sample_file_sha256': digest(sample_file),
        'limits': [
            'The last explicit local observation is a point fact. A caller supplies the exclusive local monotonic cutoff and owns any freshness rule.',
            'A nominal venue timestamp is not comparable to local receipt without clock qualification. Neither native market continuity nor active grid at a prospective order arrival is validated.',
            'A retained native snapshot provides no authenticated minimum quantity or fee schedule. Traded size and fee-like trade fields are excluded.',
            'Whole-journal integrity is verified offline. No market frame at or after the caller cutoff contributes execution term observations.',
        ],
    }
    (OUTPUT / 'completion.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return receipt


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--journal', type=Path)
    group.add_argument('--self-check', action='store_true')
    group.add_argument('--verify-retained-example', action='store_true')
    parser.add_argument('--session-id')
    parser.add_argument('--exclusive-monotonic-cutoff-ns', type=int)
    args = parser.parse_args()
    if args.journal is not None:
        if args.session_id is None or args.exclusive_monotonic_cutoff_ns is None:
            parser.error('Journal projection requires a session ID and an exclusive monotonic cutoff')
        result = execution_terms_at(args.journal, session_id=args.session_id,
                                    exclusive_monotonic_cutoff_ns=args.exclusive_monotonic_cutoff_ns)
    elif args.self_check:
        result = self_check()
    else:
        result = check_retained_example()
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
